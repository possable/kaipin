"""状态变更时通知上一级负责人的核心逻辑。

层级关系：Task -> ProductStage.assignee（阶段负责人）
          ProductStage -> Product.assignee（品总负责人）
          Product -> 所有 is_admin=True 的用户

失败静默：找不到上级负责人、上级未绑定企微、发送异常，都不影响调用方的主流程。
"""
import logging

from django.conf import settings
from django.contrib.auth.models import User
from django.utils import timezone

from activity_log.utils import log_action
from .weekend import is_silenced
from .wechat import send_message_to_user

logger = logging.getLogger(__name__)

_EVENT_LABEL = {'completed': '完成', 'overdue': '超期'}

# activity_log 里对各实体统一使用的 target_type 取值（见 products/views.py 里的 log_action 调用）
_TARGET_TYPE_MAP = {'Task': 'task', 'ProductStage': 'stage', 'Product': 'product'}


def _entity_product(entity):
    """拿到实体所属的 Product（Task → 阶段 → 品）"""
    from products.models import Task, ProductStage, Product

    if isinstance(entity, Task):
        return entity.product_stage.product
    if isinstance(entity, ProductStage):
        return entity.product
    if isinstance(entity, Product):
        return entity
    return None


def _resolve_recipients_and_context(entity):
    """返回 (收件人列表, 品名, 阶段名或None, 任务名或None)"""
    from products.models import Task, ProductStage, Product

    if isinstance(entity, Task):
        stage = entity.product_stage
        product = stage.product
        recipients = [stage.assignee] if stage.assignee else []
        return recipients, product.name, stage.name, entity.name

    if isinstance(entity, ProductStage):
        product = entity.product
        recipients = [product.assignee] if product.assignee else []
        return recipients, product.name, entity.name, None

    if isinstance(entity, Product):
        # 项目完成是给全项目相关人看的：管理员 + 项目负责人/创建人 +
        # 各阶段负责人 + 各子任务执行人，按账号去重。
        recipients = {}
        for user in User.objects.select_related('profile'):
            if user.profile.is_admin:
                recipients[user.id] = user

        candidates = [entity.assignee, entity.creator]
        for stage in entity.stages.select_related('assignee').prefetch_related(
            'tasks__assignee',
        ):
            candidates.append(stage.assignee)
            candidates.extend(task.assignee for task in stage.tasks.all())
        for user in candidates:
            if user is not None:
                recipients.setdefault(user.id, user)

        return list(recipients.values()), entity.name, None, None

    return [], '', None, None


def notify_upward(entity, event_type, actor=None):
    """entity: Task / ProductStage / Product 实例。
    event_type: 'completed' 或 'overdue'。
    actor: 触发本次状态变更的操作人（User 或 None）；若上级负责人恰好是 actor 本人则跳过通知。

    周六、周日整体静默：任何人完成/超期都不发企微通知。
    """
    if is_silenced():
        return
    try:
        product = _entity_product(entity)
        # 暂停的项目不发任何通知：阶段/任务照常能改，但不再打扰任何人
        if product is not None and product.status == 'paused':
            return
        recipients, product_name, stage_name, task_name = _resolve_recipients_and_context(entity)
    except Exception:
        logger.exception('notify_upward 解析收件人失败: entity=%r', entity)
        return

    if not recipients:
        return

    from products.models import Product
    is_product_completion = event_type == 'completed' and isinstance(entity, Product)

    event_label = _EVENT_LABEL.get(event_type, event_type)

    for recipient in recipients:
        if recipient is None:
            continue
        # 项目完成通知发给所有相关人，操作人本人也要收到；
        # 其他向上通知仍跳过操作人，避免自己通知自己。
        if (actor is not None and recipient.id == actor.id
                and not is_product_completion):
            continue

        if not getattr(getattr(recipient, 'profile', None), 'wechat_userid', ''):
            continue

        recipient_name = recipient.first_name or recipient.username

        if is_product_completion:
            situation = (
                f'恭喜{product_name}项目已顺利完成，'
                f'用时{_project_duration_days(product)}天。'
                '如需了解详情，可在“项目归档”页面查看。'
            )
        elif task_name:
            situation = f'您负责的“{product_name}”项目，“{stage_name}”阶段的“{task_name}”已{event_label}，请关注。'
        elif stage_name:
            situation = f'您负责的“{product_name}”项目，“{stage_name}”阶段已{event_label}，请关注。'
        else:
            situation = f'您负责的“{product_name}”项目已{event_label}，请关注。'

        if event_type == 'overdue' or is_product_completion:
            greeting = '您好，'
        else:
            greeting = f'{recipient_name}你好，'
        content = (
            f'{greeting}我是项目管理智能机器人。\n'
            f'{situation}\n'
            f'点击查看：{settings.SITE_URL}'
        )

        try:
            success = send_message_to_user(recipient, content)
        except Exception:
            logger.exception('notify_upward 发送企微消息异常: recipient=%s', recipient.username)
            continue

        if not success:
            continue

        try:
            entity_class_name = entity.__class__.__name__
            target_type = _TARGET_TYPE_MAP.get(entity_class_name, entity_class_name.lower())
            log_action(
                recipient, f'系统通知（{event_label}）',
                target_type, entity.pk,
                product_name, situation,
            )
        except Exception:
            logger.exception('notify_upward 写操作日志失败')


def notify_dependent_started(task, predecessor):
    """前置任务完成后，通知依赖任务的执行人、阶段负责人和项目负责人。

    三个角色按账号去重；没绑企微的人由 send_message_to_user 返回 False 跳过。
    暂停的项目不发通知（与 notify_upward 保持一致），但任务时间仍由调用方自动填好。
    """
    stage = task.product_stage
    product = stage.product
    if product.status == 'paused':
        return

    recipients = []
    seen = set()
    for user in (task.assignee, stage.assignee, product.assignee):
        if user is None or user.id in seen:
            continue
        seen.add(user.id)
        recipients.append(user)
    if not recipients:
        return

    start_text = (
        timezone.localtime(task.started_at).strftime('%Y-%m-%d')
        if task.started_at else '待填写'
    )
    end_text = (
        task.expected_end_date.strftime('%Y-%m-%d')
        if task.expected_end_date else '待填写'
    )
    predecessor_names = [
        p.name for p in task.depends_on.all()
    ] or [predecessor.name]
    # 阶段名本身就是「产品研发」这类，引号外统一补一个「阶段」
    stage_suffix = '' if stage.name.endswith('阶段') else '阶段'
    situation = (
        f'“{product.name}”·“{stage.name}”{stage_suffix}子任务'
        f'“{task.name}”的前置任务'
        f'“{"、".join(predecessor_names)}”已完成。\n'
        f'“{task.name}”已自动开始：开始时间 {start_text}，预计结束 {end_text}。\n'
        f'请您合理安排工作，把控进度，保证项目顺利完成。'
    )

    for recipient in recipients:
        send_notice(
            recipient, situation, 'task', task.pk, task.name, '前置完成',
        )


# ---------------------------------------------------------------------------
# 聚合通知
#
# 扫描器原先对每个超期实体各调一次 notify_upward()，于是「6 个品超期 + 7 个阶段
# 超期」会让一个管理员一天收到 13 条几乎一样的消息，而且每天重复到超期被处理为止。
# 下面这组函数把同一天新超期的实体按收件人聚合成**一条**消息。
#
# 注意：只用于 scheduler 的每日扫描。products/models.py 里状态变更时的同步通知
# 仍走 notify_upward()，那是单实体事件，不需要聚合。
# ---------------------------------------------------------------------------


def _overdue_task_names_by_stage(stage_ids):
    """{阶段 id: [超期任务名, ...]}，按阶段顺序、任务顺序排列。

    聚合消息除了「几个超期任务」，还要让收件人直接看到是哪几件事，
    不然还得点进系统逐个阶段找。
    """
    from products.models import Task

    stage_ids = list(stage_ids)
    if not stage_ids:
        return {}

    rows = Task.objects.filter(
        product_stage_id__in=stage_ids, status='overdue',
    ).order_by('product_stage__order', 'order').values_list(
        'product_stage_id', 'name',
    )

    result = {}
    for stage_id, task_name in rows:
        result.setdefault(stage_id, []).append(task_name)
    return result


def _project_duration_days(product):
    """项目从开始到完成用了多少天；当天完成也记 1 天。"""
    end_dt = product.actual_end_date or timezone.now()
    start_dt = product.started_at or product.created_at
    if not start_dt:
        return 1
    start_date = timezone.localtime(start_dt).date()
    end_date = timezone.localtime(end_dt).date()
    return max(1, (end_date - start_date).days)


def _person_name(user):
    """消息里显示的人名；没指定负责人时写「未指定」。"""
    return (user.first_name or user.username) if user else '未指定'


def _overdue_tasks_by_stage(stage_ids):
    """按阶段分组的超期任务对象：{stage_id: [task, ...]}，都已带 assignee。"""
    from products.models import Task

    result = {}
    rows = Task.objects.filter(
        product_stage_id__in=list(stage_ids), status='overdue',
    ).select_related('assignee').order_by(
        'product_stage__order', 'order', 'id',
    )
    for task in rows:
        result.setdefault(task.product_stage_id, []).append(task)
    return result


def _overdue_task_summary(product):
    """该品下「未完成阶段」里的超期情况。

    返回 (超期任务总数, [阶段明细, ...])，阶段明细按阶段顺序排列，每项是
    {'name': 阶段名, 'owner': 负责人姓名（没设则为「未指定」）, 'count': 该阶段超期任务数,
     'tasks': [{'name': 超期任务名, 'assignee': 执行人姓名（没设则为「未指定」）}, ...]}。
    管理员聚合消息要能看出「哪些阶段超期了、该找谁、具体是哪几件事、各自归谁做」。
    """
    from products.models import Task

    tasks = Task.objects.filter(
        product_stage__in=product.stages.exclude(status='completed'),
        status='overdue',
    ).select_related('product_stage__assignee', 'assignee').order_by(
        'product_stage__order', 'order', 'id',
    )

    stage_rows = []
    row_by_stage_id = {}
    for task in tasks:
        stage = task.product_stage
        row = row_by_stage_id.get(stage.id)
        if row is None:
            owner = stage.assignee
            row = {
                'name': stage.name,
                'owner': (owner.first_name or owner.username) if owner else '未指定',
                'count': 0,
                'tasks': [],
            }
            row_by_stage_id[stage.id] = row
            stage_rows.append(row)
        row['count'] += 1
        assignee = task.assignee
        row['tasks'].append({
            'name': task.name,
            'assignee': (assignee.first_name or assignee.username) if assignee else '未指定',
        })

    return sum(row['count'] for row in stage_rows), stage_rows


def _admin_recipients():
    """所有管理员，按账号去重。

    按账号去重而不是按姓名：姓名不是可靠的去重键 —— 现网那组同名账号
    （曾丽萍，两个账号绑的是同一个 userid）本来就是同一个人被建重了，
    但姓名相同也确实可能是两个不同的人，两个方向都会错。
    同一个人的多企业身份由 WeComIdentity 承载（一个账号挂多条身份），
    账号 id 本身就是去重键，不需要姓名启发式。
    """
    seen = set()
    result = []
    for user in User.objects.select_related('profile'):
        if user.id in seen or not user.profile.is_admin:
            continue
        seen.add(user.id)
        result.append(user)
    return result


def _group_by_recipient(items, recipient_of):
    """按收件人分组，保持首次出现的顺序。recipient_of(item) -> User 或 None。"""
    groups = {}
    for item in items:
        recipient = recipient_of(item)
        if recipient is None:
            continue
        groups.setdefault(recipient.id, (recipient, []))[1].append(item)
    return list(groups.values())


def send_notice(recipient, situation, target_type, target_id, target_name,
                event_label='超期', generic_greeting=False):
    """给单个收件人发一条系统通知，成功返回 True。

    generic_greeting=True 时用「您好，」开头、不带姓名（超期提醒用）；
    默认保留「某某你好，」的开头（临近、信息待补全等其他通知）。
    发不出去（没绑企微 / 企微报错 / 网络异常）都只影响这一个人，不向外抛。
    是否绑定企微交给 send_message_to_user 按主身份判断，这里不再看 profile
    字段 —— 多企业用户的主身份可能在 WeComIdentity 里。
    """
    recipient_name = recipient.first_name or recipient.username
    greeting = '您好，' if generic_greeting else f'{recipient_name}你好，'
    content = (
        f'{greeting}我是项目管理智能机器人。\n'
        f'{situation}\n'
        f'点击查看：{settings.SITE_URL}'
    )

    try:
        success = send_message_to_user(recipient, content)
    except Exception:
        logger.exception('系统通知发送异常: recipient=%s', recipient.username)
        return False
    if not success:
        return False

    try:
        log_action(
            recipient, f'系统通知（{event_label}）',
            target_type, target_id, target_name, situation,
        )
    except Exception:
        logger.exception('系统通知写操作日志失败')
    return True


def notify_products_overdue_upward(products):
    """多个品同时超期时，聚合成**一条**消息发给每个管理员。

    返回成功发送的收件人数。
    """
    products = list(products)
    if not products:
        return 0

    try:
        recipients = _admin_recipients()
    except Exception:
        logger.exception('notify_products_overdue_upward 解析管理员失败')
        return 0

    lines = []
    for idx, product in enumerate(products, 1):
        try:
            _count, stage_rows = _overdue_task_summary(product)
        except Exception:
            logger.exception('统计超期任务数失败: product=%s', product.pk)
            stage_rows = []
        lines.append(f'{idx}. {product.name}')
        if stage_rows:
            # 每个超期阶段带负责人，缩进一行列出，管理员不用再点进去查
            stage_text = '、'.join(
                f'{row["name"]}（{row["owner"]}）' for row in stage_rows
            )
            lines.append(f'   超期阶段：{stage_text}')
            task_text = '、'.join(
                task['name'] for row in stage_rows for task in row['tasks']
            )
            if task_text:
                lines.append(f'   超期任务：{task_text}')

    situation = (
        f'您有 {len(products)} 个项目存在超期任务，请关注：\n'
        + '\n'.join(lines)
    )
    summary = f'{len(products)} 个项目超期'

    sent = 0
    for recipient in recipients:
        if send_notice(
            recipient, situation, 'product', products[0].pk, summary,
            generic_greeting=True,
        ):
            sent += 1
    return sent


def notify_stages_overdue_upward(stages):
    """多个阶段超期时，按品负责人聚合成**一条**消息。

    收件人是各阶段的品总负责人（ProductStage 的上级），一个人可能同时负责
    好几个品、每个品又有好几个阶段超期 —— 这正是要聚合的场景。

    返回成功发送的收件人数。
    """
    stages = list(stages)
    if not stages:
        return 0

    groups = _group_by_recipient(stages, lambda s: s.product.assignee)
    tasks_by_stage = _overdue_tasks_by_stage(
        stage.pk for _, own_stages in groups for stage in own_stages
    )

    sent = 0
    for recipient, own_stages in groups:
        # 按品分组，消息结构与管理员收到的品超期汇总保持一致：
        #   1. “品名”
        #      超期阶段：阶段名（阶段负责人）、...
        #      超期任务：“任务名”执行人、“任务名”执行人
        per_product = {}
        for stage in own_stages:
            per_product.setdefault(
                stage.product_id, (stage.product, []),
            )[1].append(stage)

        lines = []
        for idx, (product, stage_list) in enumerate(per_product.values(), 1):
            stage_list.sort(key=lambda s: (s.order, s.id))
            lines.append(f'{idx}. {product.name}')
            stage_text = '、'.join(
                f'{stage.name}（{_person_name(stage.assignee)}）'
                for stage in stage_list
            )
            lines.append(f'   超期阶段：{stage_text}')
            task_text = '、'.join(
                task.name
                for stage in stage_list
                for task in tasks_by_stage.get(stage.pk, [])
            )
            if task_text:
                lines.append(f'   超期任务：{task_text}')

        situation = (
            f'您负责的 {len(per_product)} 个项目存在超期任务，请关注：\n'
            + '\n'.join(lines)
        )
        summary = f'{len(per_product)} 个项目存在超期任务'

        if send_notice(
            recipient, situation, 'stage', own_stages[0].pk, summary,
            generic_greeting=True,
        ):
            sent += 1
    return sent


def notify_stage_owners_overdue_upward(stages):
    """阶段负责人：自己负责的阶段有超期任务时，每天一条聚合提醒。

    收件人是 ProductStage.assignee（阶段负责人）。原先阶段超期只通知品总负责人，
    只负责某个阶段的人收不到任何提醒。同一个人既负责整个品又负责该阶段时，
    品级消息已经列出了这些阶段，这里跳过，避免一天收到两条重复消息。

    返回成功发送的收件人数。
    """
    stages = list(stages)
    if not stages:
        return 0

    eligible = [
        stage for stage in stages
        if stage.assignee_id and stage.assignee_id != stage.product.assignee_id
    ]
    groups = _group_by_recipient(eligible, lambda s: s.assignee)
    tasks_by_stage = _overdue_task_names_by_stage(
        stage.pk for _, own_stages in groups for stage in own_stages
    )

    sent = 0
    for recipient, own_stages in groups:
        # 与品负责人/管理员收到的超期汇总保持同一套版式
        per_product = {}
        for stage in own_stages:
            per_product.setdefault(
                stage.product_id, (stage.product, []),
            )[1].append(stage)

        lines = []
        for idx, (product, stage_list) in enumerate(per_product.values(), 1):
            stage_list.sort(key=lambda s: (s.order, s.id))
            lines.append(f'{idx}. {product.name}')
            stage_text = '、'.join(
                f'{stage.name}（{_person_name(stage.assignee)}）'
                for stage in stage_list
            )
            lines.append(f'   超期阶段：{stage_text}')
            task_text = '、'.join(
                task_name
                for stage in stage_list
                for task_name in tasks_by_stage.get(stage.pk, [])
            )
            if task_text:
                lines.append(f'   超期任务：{task_text}')

        situation = (
            f'您负责的 {len(own_stages)} 个阶段存在超期任务，请关注：\n'
            + '\n'.join(lines)
        )
        summary = f'{len(own_stages)} 个阶段存在超期任务'

        if send_notice(
            recipient, situation, 'stage', own_stages[0].pk, summary,
            generic_greeting=True,
        ):
            sent += 1
    return sent


def _dedupe_recipients(candidates):
    """[(user, role)] 按账号去重保序；同一人有多重身份时取先出现的角色。"""
    seen = set()
    result = []
    for user, role in candidates:
        if user is None or user.id in seen:
            continue
        seen.add(user.id)
        result.append((user, role))
    return result


def _upcoming_item(recipient, line, days_left, target_type, target_id, target_name):
    return {
        'recipient': recipient,
        'line': line,
        'days_left': days_left,
        'target_type': target_type,
        'target_id': target_id,
        'target_name': target_name,
    }


def collect_stage_due_items(stages, today):
    """收集阶段到期前提醒（只发阶段负责人 + 品负责人），不发送。

    不再抄送管理员：提前预警只发给真正要对进度负责的人，
    领导层不需要每天收全公司的临近提醒。
    """
    stages = list(stages)
    if not stages:
        return []

    items = []
    for stage in stages:
        if not stage.expected_end_date:
            continue
        days_left = (stage.expected_end_date - today).days
        end_date = stage.expected_end_date.strftime('%Y-%m-%d')
        # 阶段名本身就是「产品生产」「产品策划」这类，后面统一补一个「阶段」
        stage_label = (
            stage.name if stage.name.endswith('阶段') else f'{stage.name}阶段'
        )
        line = (
            f'{stage.product.name}：{stage_label}预计 {end_date} 结束，'
            f'距离截止还有 {days_left} 天。'
        )
        recipients = _dedupe_recipients(
            [(stage.assignee, 'stage'), (stage.product.assignee, 'product')]
        )
        for recipient, _role in recipients:
            items.append(_upcoming_item(
                recipient, line, days_left, 'stage', stage.pk, stage.name,
            ))
    return items


def collect_product_due_items(products, today):
    """收集项目到期前提醒（只发品负责人），不发送。"""
    products = list(products)
    if not products:
        return []

    items = []
    for product in products:
        if not product.expected_end_date:
            continue
        days_left = (product.expected_end_date - today).days
        end_date = product.expected_end_date.strftime('%Y-%m-%d')
        line = (
            f'“{product.name}”项目：预计 {end_date} 结束，'
            f'距离截止还有 {days_left} 天。'
        )
        recipients = _dedupe_recipients(
            [(product.assignee, 'product')]
        )
        for recipient, _role in recipients:
            items.append(_upcoming_item(
                recipient, line, days_left, 'product', product.pk, product.name,
            ))
    return items


def send_upcoming_aggregate(items):
    """把同一个人的多条「即将到期」提醒合并成一条消息。

    返回成功收到消息的账号 id 集合；调用方据此写任务级去重日志。
    """
    groups = {}
    for item in items:
        recipient = item['recipient']
        if recipient is None:
            continue
        groups.setdefault(recipient.id, (recipient, []))[1].append(item)

    sent_recipient_ids = set()
    for recipient_id, (recipient, rows) in groups.items():
        # 越紧迫的排在前面；同一天的保持收集顺序（任务 → 阶段 → 项目）
        rows.sort(key=lambda row: row['days_left'])
        lines = [
            f'{idx}. {row["line"]}'
            for idx, row in enumerate(rows, 1)
        ]
        situation = (
            f'以下 {len(rows)} 项即将到期，请及时处理：\n'
            + '\n'.join(lines)
        )
        first = rows[0]
        if send_notice(
            recipient, situation,
            first['target_type'], first['target_id'], first['target_name'],
            '临近',
        ):
            sent_recipient_ids.add(recipient_id)
    return sent_recipient_ids


def notify_incomplete_tasks_upward(stage_tasks):
    """子任务必填信息缺失：每天提醒阶段负责人，直到执行人/开始/结束时间补齐。

    stage_tasks: [(stage, [task, ...]), ...]，只包含当天还没提醒过的阶段。
    同一阶段负责人负责多个阶段时聚合成一条，避免一天收好几条。
    返回成功发送的收件人数。
    """
    groups = {}
    for stage, tasks in stage_tasks:
        owner = stage.assignee
        if owner is None:
            continue
        groups.setdefault(owner.id, (owner, []))[1].append((stage, tasks))

    sent = 0
    for owner, items in groups.values():
        lines = []
        for stage, tasks in items:
            for task in tasks:
                # 前置任务未完成时，开始时间本来就不该填，不算信息缺失
                if task.is_blocked:
                    continue
                missing = []
                if not task.assignee_id:
                    missing.append('执行人')
                if not task.started_at:
                    missing.append('开始时间')
                if not task.expected_end_date:
                    missing.append('结束时间')
                if not missing:
                    continue
                lines.append(
                    f'{len(lines) + 1}. “{stage.product.name}”·“{stage.name}”'
                    f'·“{task.name}”：缺{"、".join(missing)}'
                )

        if not lines:
            continue

        situation = (
            f'您负责的阶段有 {len(lines)} 个子任务必填信息未填写，请补全：\n'
            + '\n'.join(lines)
        )
        first_stage = items[0][0]
        if send_notice(
            owner, situation, 'stage', first_stage.pk,
            f'{first_stage.product.name} · {first_stage.name}', '信息待补全',
        ):
            sent += 1
    return sent
