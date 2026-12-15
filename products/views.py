import logging
from urllib.parse import quote

from django.db import models
from django.contrib.auth.models import User
from django.shortcuts import render, redirect, get_object_or_404
from django.urls import reverse
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.exceptions import PermissionDenied
from django.http import JsonResponse, FileResponse, Http404, HttpResponse
from django.views.decorators.http import require_POST
from django.utils import timezone
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from accounts.decorators import admin_required, can_create_product
from .models import (
    Product, ProductStage, Task, TaskAttachment, TaskChecklistItem,
    TaskChecklistLog, is_visible_to, compute_task_color, compute_task_status,
)
from templates_app.models import StageTemplate
from activity_log.utils import log_action
from reminders.weekend import is_silenced
from reminders.wechat import send_message_to_user
from django.conf import settings

from .progress_export import render_product_progress_png

logger = logging.getLogger(__name__)


def _month_start(value):
    return value.replace(day=1)


def _next_month(value):
    if value.month == 12:
        return date(value.year + 1, 1, 1)
    return date(value.year, value.month + 1, 1)


def _milestone_label_width(name):
    """估算单行里程碑胶囊宽度，兼顾中文、英文和图标留白。"""
    visual_units = sum(1 if ord(char) > 127 else .62 for char in str(name or ''))
    return max(78, min(236, round(visual_units * 13 + 42)))


def _compute_progress_stage_status(stage, tasks, effective_statuses, today):
    """根据任务真实进度推导总览中的阶段状态，不修改数据库状态。"""
    if not tasks:
        if stage.status in ('completed', 'in_progress'):
            return stage.status
        return 'pending'

    if all(status == 'completed' for status in effective_statuses):
        return 'completed'
    if any(status == 'overdue' for status in effective_statuses):
        return 'overdue'
    if any(status == 'in_progress' for status in effective_statuses):
        return 'in_progress'
    if stage.status == 'in_progress':
        return 'in_progress'
    if any(status == 'completed' for status in effective_statuses):
        return 'in_progress'
    if any(
        task.started_at and task.started_at.date() <= today
        for task in tasks
    ):
        return 'in_progress'
    return 'pending'


def _build_progress_timeline(product, stage_items, today):
    """根据项目、阶段和里程碑真实日期构建生命周期路线图定位数据。"""
    project_start = (
        product.started_at.date()
        if product.started_at else product.created_at.date()
    )
    project_end = product.expected_end_date or (project_start + timedelta(days=150))

    date_points = [project_start, project_end]
    for stage in stage_items:
        date_points.extend(
            value for value in (
                stage.get('started_date'),
                stage.get('expected_end_date'),
                stage.get('completed_date'),
            ) if value
        )
        for task in stage['tasks']:
            date_points.extend(
                value for value in (
                    task.get('started_date'),
                    task.get('expected_end_date'),
                    task.get('actual_end_date'),
                ) if value
            )

    timeline_start = _month_start(min(date_points))
    timeline_last_month = _month_start(max(date_points))

    # 参考图使用约 6 个月的观察窗口；短周期项目向右补足，避免时间轴过空。
    month_count = 1
    probe_month = timeline_start
    while probe_month < timeline_last_month:
        probe_month = _next_month(probe_month)
        month_count += 1
    while month_count < 6:
        timeline_last_month = _next_month(timeline_last_month)
        month_count += 1

    timeline_end = _next_month(timeline_last_month)
    total_days = max(1, (timeline_end - timeline_start).days)

    def position(value):
        days = (value - timeline_start).days
        return round(max(0, min(100, days / total_days * 100)), 3)

    months = []
    month_cursor = timeline_start
    while month_cursor < timeline_end:
        next_cursor = _next_month(month_cursor)
        months.append({
            'label': f'{month_cursor.month:02d}月',
            'start_pct': position(month_cursor),
            'width_pct': round((next_cursor - month_cursor).days / total_days * 100, 3),
        })
        month_cursor = next_cursor

    project_span = max(1, (project_end - project_start).days)
    stage_count = max(1, len(stage_items))
    for index, stage in enumerate(stage_items):
        milestone_starts = [task['started_date'] for task in stage['tasks'] if task.get('started_date')]
        milestone_ends = [
            task.get('actual_end_date') or task.get('expected_end_date')
            for task in stage['tasks']
            if task.get('actual_end_date') or task.get('expected_end_date')
        ]
        start_candidates = milestone_starts + ([stage['started_date']] if stage.get('started_date') else [])
        end_candidates = milestone_ends + [
            value for value in (
                stage.get('completed_date'),
                stage.get('expected_end_date'),
            ) if value
        ]

        fallback_start = project_start + timedelta(days=round(project_span * index / stage_count))
        fallback_end = project_start + timedelta(days=round(project_span * (index + 1) / stage_count))
        stage_start = min(start_candidates) if start_candidates else fallback_start
        stage_end = max(end_candidates) if end_candidates else fallback_end
        if stage_end <= stage_start:
            stage_end = stage_start + timedelta(days=max(7, round(project_span / stage_count)))

        left_pct = position(stage_start)
        right_pct = position(stage_end + timedelta(days=1))
        stage['timeline_start_date'] = stage_start
        stage['timeline_end_date'] = stage_end
        stage['timeline_left_pct'] = left_pct
        stage_width_pct = round(max(4, right_pct - left_pct), 3)
        stage['timeline_width_pct'] = stage_width_pct

        milestone_widths = [task['display_width_px'] for task in stage['tasks']]
        stage['timeline_min_width_px'] = (
            sum(milestone_widths) + max(0, len(milestone_widths) - 1) * 6 + 16
            if milestone_widths else 88
        )
        estimated_min_width_pct = stage['timeline_min_width_px'] / 13.2
        reserved_right_pct = 7 if stage['status_key'] == 'overdue' else 1
        display_width_pct = max(stage_width_pct, estimated_min_width_pct)
        stage['timeline_align_right'] = (
            right_pct > 100 - reserved_right_pct
            or left_pct + display_width_pct > 100 - reserved_right_pct
        )
        stage['timeline_right_pct'] = max(
            reserved_right_pct,
            round(100 - right_pct, 3),
        )

    return {
        'months': months,
        'month_count': len(months),
        'start_date': timeline_start,
        'end_date': timeline_end - timedelta(days=1),
        'today_visible': timeline_start <= today < timeline_end,
        'today_pct': position(today),
    }


def _notify_new_assignee(entity, old_assignee, new_assignee, changed_by, context):
    """assignee 变更时向新负责人发送企微通知。
    不管谁改的（管理员/品负责人/阶段负责人），只要设定了新负责人且不是本人操作，就发。

    周六、周日静默：负责人设置照常保存，只是不推送企微消息。
    """
    if is_silenced():
        return
    if not new_assignee:
        return          # 设为空，不发
    if old_assignee == new_assignee:
        return          # 没变，不发
    if new_assignee == changed_by:
        return          # 自己设自己，不发

    if not getattr(getattr(new_assignee, 'profile', None), 'wechat_userid', ''):
        return

    recipient_name = new_assignee.first_name or new_assignee.username
    changer_name = changed_by.first_name or changed_by.username
    content = (
        f'{recipient_name}你好，我是项目管理智能机器人。\n'
        f'{changer_name} 已将你设为 {context} 的负责人，请及时关注。\n'
    )
    # 项目组分工时把起止时间一并带上，避免新负责人只收到一句“请关注”
    start = getattr(entity, 'started_at', None)
    if start and timezone.is_aware(start):
        start = timezone.localtime(start).date()
    end = getattr(entity, 'expected_end_date', None)
    if start or end:
        content += (
            f'开始时间：{_fmt_notify_date(start)}　'
            f'预计结束：{_fmt_notify_date(end)}\n'
        )
    content += f'点击查看：{settings.SITE_URL}'

    try:
        # 按收件人所在企业发送，避免用错企业的应用导致消息静默丢失
        send_message_to_user(new_assignee, content)
        log_action(changed_by, f'通知新负责人（{context}）', 'user', new_assignee.id,
                   new_assignee.first_name or new_assignee.username, '已发送企微通知')
    except Exception:
        pass  # 通知是非关键路径，失败不影响主流程


def _fmt_notify_date(value):
    return value.strftime('%Y-%m-%d') if value else '待填写'


def _notify_project_kickoff(product, actor):
    """项目立项后通知项目负责人和各阶段负责人。

    收件人按主身份企业发送（见 reminders.wechat.send_message_to_user），
    没绑企微的人由它返回 False，这里静默跳过。任何异常都只记日志，
    绝不影响「项目已创建成功」这条主流程。

    周六、周日静默：项目照常创建，只是不发企微通知。
    """
    if is_silenced():
        return
    stages = list(
        product.stages.select_related('assignee').order_by('order')
    )
    product_start = _fmt_notify_date(
        timezone.localtime(product.started_at).date() if product.started_at else None
    )
    product_end = _fmt_notify_date(product.expected_end_date)
    first_stage = stages[0] if stages else None

    def send(recipient, content):
        recipient_name = recipient.first_name or recipient.username
        try:
            success = send_message_to_user(recipient, content)
        except Exception:
            logger.exception(
                '立项通知发送异常，已跳过: product=%s recipient=%s',
                product.pk, recipient.username,
            )
            return
        if not success:
            return
        try:
            log_action(
                actor, '发送立项通知', 'user', recipient.pk, recipient_name,
                f'项目「{product.name}」已发送企微通知',
            )
        except Exception:
            logger.exception('立项通知写操作日志失败: product=%s', product.pk)

    # 1. 项目负责人
    if product.assignee_id:
        owner = product.assignee
        owner_name = owner.first_name or owner.username
        lines = [
            f'{owner_name}你好，我是项目管理智能机器人。',
            f'你负责的项目“{product.name}”已立项。',
            f'开始时间：{product_start}　预计结束：{product_end}',
        ]
        if first_stage:
            lines.append(
                f'共 {len(stages)} 个阶段，首个阶段“{first_stage.name}”已开始。'
            )
        else:
            lines.append(f'共 {len(stages)} 个阶段。')
        lines.append(f'点击查看：{settings.SITE_URL}')
        send(owner, '\n'.join(lines))

    # 2. 阶段负责人：同一个人负责多个阶段只发一条；项目负责人本人不再重复收
    grouped = {}
    for stage in stages:
        if not stage.assignee_id:
            continue
        if stage.assignee_id == product.assignee_id:
            continue
        grouped.setdefault(stage.assignee_id, []).append(stage)

    for owned_stages in grouped.values():
        recipient = owned_stages[0].assignee
        recipient_name = recipient.first_name or recipient.username
        if len(owned_stages) == 1:
            stage = owned_stages[0]
            lines = [
                f'{recipient_name}你好，我是项目管理智能机器人。',
                f'你被安排为“{product.name}”项目“{stage.name}”阶段的负责人。',
                f'项目开始：{product_start}　项目预计结束：{product_end}',
                f'阶段预计结束：{_fmt_notify_date(stage.expected_end_date)}',
            ]
        else:
            stage_names = '”“'.join(stage.name for stage in owned_stages)
            stage_ends = '；'.join(
                f'“{stage.name}”{_fmt_notify_date(stage.expected_end_date)}'
                for stage in owned_stages
            )
            lines = [
                f'{recipient_name}你好，我是项目管理智能机器人。',
                f'你被安排为“{product.name}”项目“{stage_names}”阶段的负责人。',
                f'项目开始：{product_start}　项目预计结束：{product_end}',
                f'阶段预计结束：{stage_ends}',
            ]
        lines.append(f'点击查看：{settings.SITE_URL}')
        send(recipient, '\n'.join(lines))


def _parse_dt(value):
    """兼容 date 输入（'Y-m-d'）和 datetime-local 输入（'Y-m-dTH:M'）。
    项目 USE_TZ=True，返回带当前时区的 aware datetime。"""
    if not value:
        return None
    if 'T' in value:
        naive = datetime.strptime(value, '%Y-%m-%dT%H:%M')
    else:
        naive = datetime.strptime(value, '%Y-%m-%d')
    return timezone.make_aware(naive)


# 产品资料字段（选填，创建时可留空，创建后由负责人逐步补充）
PRODUCT_PROFILE_TEXT_FIELDS = [
    'product_name', 'brand', 'platforms', 'category', 'positioning',
    'dosage_form', 'specification', 'main_ingredients', 'efficacy',
    'target_audience', 'usage_scenario', 'selling_points',
    'material_advantage', 'project_rationale',
]
PRODUCT_PROFILE_DATE_FIELDS = []
PRODUCT_PROFILE_DECIMAL_FIELDS = [
    'suggested_retail_price', 'suggested_cost_price', 'expected_gross_margin',
]


# 必填的资料字段（第二个元素是报错文案里用的中文名）
REQUIRED_PROFILE_FIELDS = [
    ('brand', '项目分类'),
    ('category', '项目类型'),
]


def _validate_required_profile_fields(post_data, product=None):
    """项目分类/项目类型必填。返回错误文案，通过则返回 None。

    老数据豁免：product 原本该字段就是空的，允许继续留空，不强制补填，
    避免历史数据被卡住；原本有值的不允许清空。product=None 表示新建。

    必须在 _apply_product_profile_fields() 之前调用，否则实例上的值已被
    POST 覆盖，读不到数据库里的原值。
    """
    for field, label in REQUIRED_PROFILE_FIELDS:
        if post_data.get(field, '').strip():
            continue
        if product is None:
            return f'「{label}」不能为空。'
        if getattr(product, field):
            return f'「{label}」不能清空。'
    return None


def _apply_product_profile_fields(product, post_data):
    """从 POST 数据里读取产品资料字段并赋值到 product 实例上（不保存）"""
    for field in PRODUCT_PROFILE_TEXT_FIELDS:
        setattr(product, field, post_data.get(field, '').strip())
    for field in PRODUCT_PROFILE_DATE_FIELDS:
        value = post_data.get(field, '').strip()
        if not value:
            setattr(product, field, None)
            continue
        try:
            setattr(product, field, datetime.strptime(value, '%Y-%m-%d').date())
        except ValueError:
            setattr(product, field, None)
    for field in PRODUCT_PROFILE_DECIMAL_FIELDS:
        value = post_data.get(field, '').strip()
        if not value:
            setattr(product, field, None)
            continue
        try:
            setattr(product, field, Decimal(value))
        except InvalidOperation:
            setattr(product, field, None)


def _stage_setup_rows(templates, all_users, post_data=None):
    """创建页第二步：把阶段模板整理成「负责人 + 起止时间」的行。

    带 post_data 时回填用户填过的值（校验失败重渲染用），否则用模板默认负责人。
    """
    names_by_id = {
        str(u.pk): (u.first_name or u.username) for u in all_users
    }
    rows = []
    for tmpl in templates:
        row = {
            'template': tmpl,
            'assignee_id': str(tmpl.default_assignee_id or ''),
            'assignee_name': (
                tmpl.default_assignee.first_name or tmpl.default_assignee.username
            ) if tmpl.default_assignee else '',
            'started_at': '',
            'expected_end_date': '',
        }
        if post_data is not None:
            row['assignee_id'] = post_data.get(f'stage_assignee_{tmpl.pk}', '').strip()
            row['assignee_name'] = names_by_id.get(row['assignee_id'], '')
            row['started_at'] = post_data.get(f'stage_started_at_{tmpl.pk}', '').strip()
            row['expected_end_date'] = post_data.get(
                f'stage_expected_end_date_{tmpl.pk}', ''
            ).strip()
        rows.append(row)
    return rows


def _parse_stage_plan(label, raw_assignee, raw_start, raw_end, project_start, project_end):
    """校验单个阶段的负责人和起止时间。返回 (assignee, start, end, error)。

    新建项目第二步和建完后的「设置项目流程」共用同一套规则。
    负责人必填；起止时间可空，但填了就必须落在项目周期内且开始不晚于结束。
    """
    if not raw_assignee:
        return None, None, None, f'「{label}」的负责人不能为空'
    try:
        assignee = User.objects.get(pk=int(raw_assignee), is_active=True)
    except (User.DoesNotExist, ValueError):
        return None, None, None, f'「{label}」的负责人无效'

    start = None
    if raw_start:
        try:
            start = _parse_dt(raw_start)
        except ValueError:
            return None, None, None, f'「{label}」的开始时间格式不正确'

    end = None
    if raw_end:
        try:
            end = datetime.strptime(raw_end, '%Y-%m-%d').date()
        except ValueError:
            return None, None, None, f'「{label}」的结束时间格式不正确'

    # 按自然日比较：项目 started_at 可能带时分，直接比 datetime 会把「今天」误判成
    # 早于项目开始。
    if start and end and start.date() > end:
        return None, None, None, f'「{label}」的开始时间不能晚于结束时间'
    if start and project_start and start.date() < project_start:
        return None, None, None, f'「{label}」的开始时间不能早于项目开始时间'
    if start and project_end and start.date() > project_end:
        return None, None, None, f'「{label}」的开始时间不能晚于项目预计结束'
    if end and project_end and end > project_end:
        return None, None, None, f'「{label}」的结束时间不能晚于项目预计结束'
    if end and project_start and end < project_start:
        return None, None, None, f'「{label}」的结束时间不能早于项目开始时间'

    return assignee, start, end, None


def _render_create_form(request, has_templates, all_users, name='', assignee_id='',
                        started_at_raw='', expected_end_raw='', stage_rows=None,
                        form_step=1):
    """重渲染创建表单：回填标量字段，并用 POST 造一个未落库的草稿回填产品资料。

    不加这一步的话，校验失败时用户填的资料会全部丢失（partial 读的是 product.*）。
    profile_required=True 让项目分类/项目类型在新建页始终带红星和浏览器拦截。
    form_step=2 表示校验失败发生在第二步（各阶段分工），重新打开时直接停在第二步。
    """
    draft = Product()
    _apply_product_profile_fields(draft, request.POST)
    names_by_id = {
        str(u.pk): (u.first_name or u.username) for u in all_users
    }
    return render(request, 'products/product_create.html', {
        'has_templates': has_templates,
        'all_users': all_users,
        'profile_required': True,
        'product': draft,
        'form_name': name,
        'form_assignee_id': assignee_id,
        'form_assignee_name': names_by_id.get(str(assignee_id), ''),
        'form_started_at': started_at_raw,
        'form_expected_end_date': expected_end_raw,
        'stage_rows': stage_rows or [],
        'form_step': form_step,
    })


@login_required
def product_create(request):
    if not can_create_product(request.user):
        # 入口对所有人在页面上可见，点了才提示无权限（不暴露 403 页面）
        messages.error(
            request,
            '你没有新建项目的权限（仅管理员或产品部成员可以新建项目）',
        )
        return redirect('kanban')
    templates = list(
        StageTemplate.objects.select_related('department', 'default_assignee').order_by('order')
    )
    has_templates = bool(templates)

    all_users = list(
        User.objects.filter(is_active=True).select_related('profile').order_by(
            'first_name', 'username'
        )
    )

    if request.method == 'POST':
        name = request.POST.get('name', '').strip()
        assignee_id = request.POST.get('assignee', '').strip()
        started_at_raw = request.POST.get('started_at', '').strip()
        expected_end_raw = request.POST.get('expected_end_date', '').strip()
        stage_rows = _stage_setup_rows(templates, all_users, request.POST)

        error_msg = None
        if not name:
            error_msg = '品名不能为空。'
        elif not assignee_id:
            error_msg = '总负责人不能为空。'
        elif not started_at_raw:
            error_msg = '项目开始时间不能为空。'
        elif not expected_end_raw:
            error_msg = '项目预计结束时间不能为空。'
        if not error_msg:
            error_msg = _validate_required_profile_fields(request.POST)

        started_at = None
        expected_end = None
        if not error_msg:
            try:
                started_at = _parse_dt(started_at_raw)
            except ValueError:
                error_msg = '项目开始时间格式不正确。'
        if not error_msg:
            try:
                expected_end = datetime.strptime(expected_end_raw, '%Y-%m-%d').date()
            except ValueError:
                error_msg = '项目预计结束时间格式不正确。'
        if not error_msg and started_at.date() > expected_end:
            error_msg = '项目开始时间不能大于预计结束时间。'

        if error_msg:
            messages.error(request, error_msg)
            return _render_create_form(
                request, has_templates, all_users, name, assignee_id,
                started_at_raw, expected_end_raw, stage_rows, form_step=1,
            )
        if not has_templates:
            messages.error(request, '尚未配置阶段模板，请先配置。')
            return redirect('stage_template_list')

        assignee = None
        try:
            assignee = User.objects.get(pk=int(assignee_id))
        except (User.DoesNotExist, ValueError):
            messages.error(request, '总负责人无效。')
            return _render_create_form(
                request, has_templates, all_users, name, assignee_id,
                started_at_raw, expected_end_raw, stage_rows, form_step=1,
            )

        # 第二步：各阶段负责人必填，起止时间可留空（之后在详情页补）
        stage_setup = {}
        stage_errors = []
        for tmpl in templates:
            stage_assignee, stage_start, stage_end, stage_error = _parse_stage_plan(
                tmpl.name,
                request.POST.get(f'stage_assignee_{tmpl.pk}', '').strip(),
                request.POST.get(f'stage_started_at_{tmpl.pk}', '').strip(),
                request.POST.get(f'stage_expected_end_date_{tmpl.pk}', '').strip(),
                started_at.date(), expected_end,
            )
            if stage_error:
                stage_errors.append(stage_error)
                continue
            stage_setup[tmpl.pk] = {
                'assignee': stage_assignee,
                'started_at': stage_start,
                'expected_end_date': stage_end,
            }
        if stage_errors:
            messages.error(request, '；'.join(stage_errors) + '。')
            return _render_create_form(
                request, has_templates, all_users, name, assignee_id,
                started_at_raw, expected_end_raw, stage_rows, form_step=2,
            )

        # 防重复提交：网络慢时用户容易连续点「创建并发布」，同一份表单
        # 在一分钟内重复到达时不再新建，提示已创建并回到看板。
        recent = Product.objects.filter(
            creator=request.user,
            name=name,
            assignee=assignee,
            started_at=started_at,
            expected_end_date=expected_end,
            created_at__gte=timezone.now() - timedelta(seconds=60),
        ).order_by('-id').first()
        if recent is not None:
            messages.info(request, f'项目「{name}」刚刚已创建，无需重复提交。')
            return redirect('kanban')

        product = Product(
            name=name, creator=request.user, assignee=assignee, status='draft',
            started_at=started_at, expected_end_date=expected_end,
        )
        _apply_product_profile_fields(product, request.POST)
        product.save()
        product.create_stages_from_templates(stage_setup)
        # 新建即发布：创建完直接正式开始，不再多一道「草稿 → 发布」的手续。
        # 先建草稿再 publish()，是为了复用发布时激活第一个阶段的逻辑。
        product.publish()
        product.sync_auto_todo()
        for stage in product.stages.all():
            stage.sync_auto_todo()
        first_stage = product.stages.order_by('order').first()
        stage_note = f'，首阶段「{first_stage.name}」已开始' if first_stage else ''
        log_action(request.user, '创建新品', 'product', product.id, product.name,
                   f'已发布，共 {product.stages.count()} 个阶段{stage_note}')
        # 各阶段负责人已在第二步填好，给项目负责人和阶段负责人发立项通知
        _notify_project_kickoff(product, request.user)
        messages.success(request, f'新品 "{name}" 已创建并发布，项目正式开始。')
        # 创建成功后直接回看板，新项目马上出现在列表里
        return redirect('kanban')

    stage_rows = _stage_setup_rows(templates, all_users)
    return _render_create_form(request, has_templates, all_users, stage_rows=stage_rows)


@login_required
@require_POST
def product_setup_stages(request, pk):
    """新建项目后的「设置项目流程」：一次性保存各阶段的负责人和起止时间。

    权限比单字段编辑宽一档：创建人也算 —— 产品部同事建完项目、总负责人
    填的是别人时，仍然需要由创建人来分工。
    """
    product = get_object_or_404(Product, pk=pk)
    can_setup = (
        not request.user.profile.is_viewer
        and (
            request.user.profile.is_admin
            or product.assignee == request.user
            or product.creator == request.user
        )
    )
    if not can_setup:
        raise PermissionDenied

    stages = list(product.stages.order_by('order'))
    project_start = (
        timezone.localtime(product.started_at).date() if product.started_at else None
    )
    project_end = product.expected_end_date

    parsed = []
    errors = []
    for stage in stages:
        assignee, start, end, error = _parse_stage_plan(
            stage.name,
            request.POST.get(f'assignee_{stage.pk}', '').strip(),
            request.POST.get(f'started_at_{stage.pk}', '').strip(),
            request.POST.get(f'expected_end_date_{stage.pk}', '').strip(),
            project_start, project_end,
        )
        if error:
            errors.append(error)
            continue
        parsed.append((stage, assignee, start, end))

    if errors:
        messages.error(request, '；'.join(errors) + '。')
        return redirect(f"{reverse('product_detail', args=[product.pk])}?setup=1")

    for stage, assignee, start, end in parsed:
        old_assignee = stage.assignee
        stage.assignee = assignee
        stage.started_at = start
        stage.expected_end_date = end
        stage.save()
        stage.sync_auto_todo()
        if old_assignee != assignee:
            _notify_new_assignee(
                stage, old_assignee, assignee, request.user,
                f'“{product.name} · {stage.name}”阶段',
            )

    log_action(request.user, '设置项目流程', 'product', product.pk, product.name,
               f'已设置 {len(parsed)} 个阶段的负责人和起止时间')
    messages.success(request, '项目流程已设置。')
    return redirect('product_detail', pk=product.pk)


def _annotate_stage_permissions(product, stages, user):
    """给阶段/任务标注当前用户的编辑权限，并刷新任务状态。返回 (is_admin, can_manage)"""
    user_dept = user.profile.department
    is_admin = user.profile.is_admin
    is_viewer = user.profile.is_viewer
    is_product_owner = (product.assignee == user)
    is_draft = (product.status == 'draft')

    # 前置任务可以跨阶段选择，所以候选范围是整个项目，而不只是当前渲染的阶段。
    # 一次性查出来并按阶段分组，后面判断环时纯内存遍历，避免 N+1 查询。
    all_product_tasks = list(
        Task.objects.filter(product_stage__product=product)
        .select_related('product_stage')
        .prefetch_related('depends_on')
        .order_by('product_stage__order', 'order', 'id')
    )
    dependency_map = {
        t.pk: [p.pk for p in t.depends_on.all()] for t in all_product_tasks
    }
    tasks_by_stage = {}
    for candidate in all_product_tasks:
        tasks_by_stage.setdefault(candidate.product_stage_id, []).append(candidate)
    predecessor_groups = [
        {
            'stage': candidates[0].product_stage,
            'tasks': candidates,
        }
        for candidates in tasks_by_stage.values()
    ]

    def _would_cycle(task, candidate):
        seen = set()
        stack = [candidate.pk]
        while stack:
            node = stack.pop()
            if node == task.pk:
                return True
            if node in seen:
                continue
            seen.add(node)
            stack.extend(dependency_map.get(node, []))
        return False

    for stage in stages:
        # 查看角色只读：任何阶段/任务都不给编辑入口
        if is_viewer:
            stage.can_edit = False
        # 草稿状态：品负责人和管理员可以编辑所有阶段
        elif is_draft and (is_admin or is_product_owner):
            stage.can_edit = True
        else:
            stage.can_edit = (
                is_admin
                or is_product_owner
                or stage.assignee == user  # 阶段负责人：不受阶段状态限制
                or (
                    stage.status == 'in_progress'
                    and stage.department == user_dept  # 部门成员：仅进行中的阶段
                )
            )
        # 每个子任务：任务负责人可操作完成/附件；管理员/品负责/阶段负责可编辑时间
        for task in stage.tasks.all():
            task.can_edit = (not is_viewer) and (
                task.assignee == user
                or stage.can_edit
            )
            task.can_manage_time = (not is_viewer) and (
                is_admin or is_product_owner
                or stage.assignee == user
            )
            # 执行人本人不能改任务负责人（避免自己转派/摘掉自己）
            task.can_manage_assignee = task.can_manage_time
            # 前置任务可以来自任意阶段、可以选多个；排除自身和会形成环的候选
            task.predecessor_ids = {
                p.pk for p in task.depends_on.all()
            }
            task.predecessor_groups = [
                {
                    'stage': group['stage'],
                    'tasks': [
                        candidate for candidate in group['tasks']
                        if candidate.pk != task.pk and not _would_cycle(task, candidate)
                    ],
                }
                for group in predecessor_groups
            ]
            task.predecessor_groups = [
                group for group in task.predecessor_groups if group['tasks']
            ]
            items = list(task.checklist_items.all())
            task.checklist_total = len(items)
            task.checklist_done = sum(1 for i in items if i.is_done)
            task.update_status()
            task.color = compute_task_color(task)

    return is_admin, ((not is_viewer) and (is_admin or is_product_owner))


@login_required
def product_detail(request, pk):
    """品详情页：展示所有阶段和子任务"""
    product = get_object_or_404(Product, pk=pk)
    if not is_visible_to(product, request.user):
        raise Http404('项目不存在或无查看权限')
    stages = product.stages.all().prefetch_related(
        'tasks__attachments',
        'tasks__checklist_items__logs__user',
        'tasks__depends_on__product_stage',
    )

    is_admin, can_manage = _annotate_stage_permissions(product, stages, request.user)

    # 所有用户列表（供负责人选择）
    all_users = User.objects.filter(is_active=True).select_related('profile').order_by(
        'first_name', 'username'
    )

    # ?setup=1：新建项目后的「设置项目流程」窗口。创建人也要能设置，
    # 否则产品部同事建完项目、负责人填的是别人时，自己进不去这个窗口。
    can_setup = (
        not request.user.profile.is_viewer
        and (
            request.user.profile.is_admin
            or product.assignee == request.user
            or product.creator == request.user
        )
    )
    setup_mode = request.GET.get('setup') == '1' and can_setup

    return render(request, 'dashboard/product_detail.html', {
        'product': product,
        'stages': stages,
        'is_admin': is_admin,
        'can_manage': can_manage,
        'can_setup': can_setup,
        'setup_mode': setup_mode,
        'all_users': all_users,
    })


def _build_product_progress_overview(product, stages):
    """构建项目名称弹窗使用的整体进度总览数据，不修改任务数据库状态。"""
    stage_items = []
    overdue_milestones = []
    total_tasks = 0
    completed_tasks = 0
    overdue_tasks = 0
    today = timezone.localdate()

    status_meta = {
        'completed': ('已完成', 'bi-check-lg'),
        'in_progress': ('进行中', 'bi-play-fill'),
        'overdue': ('有超期', 'bi-exclamation-lg'),
        'pending': ('待开始', 'bi-clock'),
    }
    task_status_meta = {
        **status_meta,
        'overdue': ('已超期', 'bi-exclamation-lg'),
    }

    for stage in stages:
        tasks = list(stage.tasks.all())
        effective_statuses = [compute_task_status(task) for task in tasks]
        task_total = len(tasks)
        task_completed = sum(status == 'completed' for status in effective_statuses)
        task_overdue = sum(status == 'overdue' for status in effective_statuses)
        task_items = []
        for task, effective_status in zip(tasks, effective_statuses):
            if not task.is_milestone:
                continue
            task_status_label, task_status_icon = task_status_meta[effective_status]
            task_items.append({
                'id': task.pk,
                'name': task.name,
                'order': task.order,
                'status_key': effective_status,
                'status_label': task_status_label,
                'status_icon': task_status_icon,
                'started_date': task.started_at.date() if task.started_at else None,
                'expected_end_date': task.expected_end_date,
                'actual_end_date': task.actual_end_date.date() if task.actual_end_date else None,
                'display_width_px': _milestone_label_width(task.name),
            })
            if effective_status == 'overdue':
                risk_assignee = task.assignee or stage.assignee
                overdue_milestones.append({
                    'id': task.pk,
                    'name': task.name,
                    'stage_name': stage.name,
                    'stage_order': stage.order,
                    'task_order': task.order,
                    'department_name': stage.department.name if stage.department else '未分配部门',
                    'assignee_name': (
                        risk_assignee.first_name or risk_assignee.username
                        if risk_assignee else '未指定'
                    ),
                    'expected_end_date': task.expected_end_date,
                    'overdue_days': (today - task.expected_end_date).days,
                })

        total_tasks += task_total
        completed_tasks += task_completed
        overdue_tasks += task_overdue

        status_key = _compute_progress_stage_status(
            stage,
            tasks,
            effective_statuses,
            today,
        )

        status_label, status_icon = status_meta[status_key]
        stage_items.append({
            'id': stage.pk,
            'name': stage.name,
            'order': stage.order,
            'department_name': stage.department.name if stage.department else '未分配部门',
            'assignee_name': (
                stage.assignee.first_name or stage.assignee.username
                if stage.assignee else '未指定'
            ),
            'status_key': status_key,
            'status_label': status_label,
            'status_icon': status_icon,
            'started_date': stage.started_at.date() if stage.started_at else None,
            'expected_end_date': stage.expected_end_date,
            'completed_date': stage.completed_at.date() if stage.completed_at else None,
            'tasks': task_items,
        })

    total_stages = len(stage_items)
    completed_stages = sum(
        stage['status_key'] == 'completed' for stage in stage_items
    )
    active_stage_names = [
        stage['name'] for stage in stage_items
        if stage['status_key'] in ('in_progress', 'overdue')
    ]
    progress_pct = int(completed_tasks / total_tasks * 100) if total_tasks else (
        100 if product.status == 'completed' else 0
    )

    overdue_milestones.sort(
        key=lambda item: (-item['overdue_days'], item['stage_order'], item['task_order'])
    )
    project_overdue = bool(
        product.status == 'active'
        and product.expected_end_date
        and product.expected_end_date < today
    )
    if product.status == 'completed':
        status_key, status_label = 'completed', '项目已完成'
    elif product.status == 'cancelled':
        status_key, status_label = 'cancelled', '项目已取消'
    elif product.status == 'draft':
        status_key, status_label = 'draft', '项目待发布'
    elif overdue_tasks or project_overdue:
        status_key, status_label = 'overdue', '项目有超期'
    elif active_stage_names:
        status_key, status_label = 'in_progress', '项目进行中'
    else:
        status_key, status_label = 'waiting', '待启动阶段'

    if product.status == 'completed':
        remaining_text = '已完成'
    elif product.status == 'cancelled':
        remaining_text = '已取消'
    elif not product.expected_end_date:
        remaining_text = '未设置截止日期'
    else:
        remaining_days = (product.expected_end_date - today).days
        remaining_text = (
            f'剩余 {remaining_days} 天'
            if remaining_days >= 0 else f'已超期 {-remaining_days} 天'
        )

    timeline = _build_progress_timeline(product, stage_items, today)

    return {
        'stages': stage_items,
        'stage_count': total_stages,
        'completed_stages': completed_stages,
        'total_tasks': total_tasks,
        'completed_tasks': completed_tasks,
        'overdue_tasks': overdue_tasks,
        'overdue_milestones': overdue_milestones,
        'overdue_milestone_count': len(overdue_milestones),
        'progress_pct': progress_pct,
        'status_key': status_key,
        'status_label': status_label,
        'active_stage_text': '、'.join(active_stage_names) if active_stage_names else '暂无进行中阶段',
        'remaining_text': remaining_text,
        'timeline': timeline,
    }


@login_required
def product_progress_modal(request, pk):
    """返回按月份展开、仅展示里程碑节点的项目进度总览。"""
    product = get_object_or_404(Product.objects.select_related('assignee'), pk=pk)
    if not is_visible_to(product, request.user):
        raise Http404('项目不存在或无查看权限')
    stages = list(
        product.stages.select_related('department', 'assignee').prefetch_related(
            models.Prefetch(
                'tasks',
                queryset=Task.objects.select_related('assignee').order_by('order'),
            )
        ).order_by('order')
    )

    return render(request, 'dashboard/_product_progress_overview.html', {
        'product': product,
        'progress_overview': _build_product_progress_overview(product, stages),
    })


@login_required
def product_progress_export_png(request, pk):
    """在服务端生成项目进度总览 PNG，避免浏览器 Canvas 跨域污染。"""
    product = get_object_or_404(Product.objects.select_related('assignee'), pk=pk)
    if not is_visible_to(product, request.user):
        raise Http404('项目不存在或无查看权限')

    stages = list(
        product.stages.select_related('department', 'assignee').prefetch_related(
            models.Prefetch(
                'tasks',
                queryset=Task.objects.select_related('assignee').order_by('order'),
            )
        ).order_by('order')
    )
    overview = _build_product_progress_overview(product, stages)
    png_data = render_product_progress_png(product, overview)

    filename = f'{product.name}_项目进度总览_{timezone.localdate()}.png'
    response = HttpResponse(png_data, content_type='image/png')
    response['Content-Disposition'] = (
        f"attachment; filename*=UTF-8''{quote(filename, safe='')}"
    )
    response['Cache-Control'] = 'no-store'
    return response


@login_required
def product_info_modal(request, pk):
    """返回独立的项目基本信息和产品资料弹窗。"""
    product = get_object_or_404(Product, pk=pk)
    if not is_visible_to(product, request.user):
        raise Http404('项目不存在或无查看权限')

    return render(request, 'dashboard/_product_info.html', {
        'product': product,
        'can_manage': product.can_be_managed_by(request.user),
        'hide_datalist': True,
        'datalist_id': 'modal-users-datalist',
    })


@login_required
def stage_detail_modal(request, stage_id):
    """返回单个阶段的详情片段（供看板弹窗使用）"""
    stage = get_object_or_404(ProductStage, pk=stage_id)
    product = stage.product
    if not is_visible_to(product, request.user):
        raise Http404('项目不存在或无查看权限')
    stages = product.stages.filter(pk=stage.pk).prefetch_related(
        'tasks__attachments',
        'tasks__checklist_items__logs__user',
        'tasks__depends_on__product_stage',
    )

    is_admin, can_manage = _annotate_stage_permissions(product, stages, request.user)
    stage = stages.first()

    all_users = User.objects.filter(is_active=True).select_related('profile').order_by(
        'first_name', 'username'
    )

    return render(request, 'dashboard/_stage_detail.html', {
        'stage': stage,
        'product': product,
        'is_admin': is_admin,
        'can_manage': can_manage,
        'all_users': all_users,
        # 弹窗里的负责人候选用 modal 列表（仅在职），不要退到看板筛选列表（含离职）
        'datalist_id': 'modal-users-datalist',
    })


def _check_task_permission(user, task):
    """检查用户是否对某个 Task 有编辑权限"""
    if user.profile.is_viewer:
        return False
    stage = task.product_stage
    product = stage.product
    # 任务负责人始终可编辑自己的任务
    if task.assignee == user:
        return True
    # 草稿状态：品负责人和管理员可编辑
    if product.status == 'draft' and (user.profile.is_admin or product.assignee == user):
        return True
    # 管理员/品负责人：始终可编辑
    # 阶段负责人：始终可编辑（不受阶段状态限制，方便前期设置执行人）
    # 阶段所属部门成员：仅进行中的阶段可编辑
    return (
        user.profile.is_admin
        or product.assignee == user
        or stage.assignee == user
        or (
            stage.status == 'in_progress'
            and stage.department == user.profile.department
        )
    )


@login_required
@require_POST
def task_complete(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    if task.status == 'completed':
        # 撤销完成：回到待开始，清除完成时间和实际结束时间
        task.status = 'pending'
        task.completed_at = None
        task.actual_end_date = None
        task.save()
        task.update_status()  # 根据时间字段重算
        task.sync_auto_todo()
        log_action(request.user, '撤销任务完成', 'task', task.id,
                   f'{task.product_stage.product.name} / {task.name}',
                   f'任务状态: 已完成 → {task.get_status_display()}')
        return JsonResponse({'success': True, 'status': task.status, 'reverted': True})
    if task.is_blocked:
        return JsonResponse({
            'error': f'前置任务「{task.blocking_predecessor_name}」未完成，任务尚不能开始',
        }, status=400)
    old_status = task.get_status_display()
    task.mark_completed()
    task.sync_auto_todo()
    log_action(request.user, '标记任务完成', 'task', task.id,
               f'{task.product_stage.product.name} / {task.name}',
               f'任务状态: {old_status} → 已完成')
    return JsonResponse({'success': True, 'status': 'completed', 'reverted': False})


@login_required
@require_POST
def task_update_deadline(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    try:
        date_str = request.POST['deadline']
        new_deadline = datetime.strptime(date_str, '%Y-%m-%d').date()
        old_deadline = task.deadline.strftime('%Y-%m-%d') if task.deadline else '无'
        task.deadline = new_deadline
        task.save(update_fields=['deadline'])
        log_action(request.user, '修改任务', 'task', task.id,
                   f'{task.product_stage.product.name} / {task.name}',
                   f'截止日期: {old_deadline} → {date_str}')
        return JsonResponse({'success': True, 'deadline': date_str})
    except (KeyError, ValueError):
        return JsonResponse({'error': '日期格式错误，需要 YYYY-MM-DD'}, status=400)


@login_required
@require_POST
def task_upload_attachment(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    uploaded = request.FILES.get('file')
    if not uploaded:
        return JsonResponse({'error': '请选择文件'}, status=400)

    # 校验扩展名
    ext = uploaded.name.rsplit('.', 1)[-1].lower() if '.' in uploaded.name else ''
    if ext not in TaskAttachment.ALLOWED_EXTENSIONS:
        return JsonResponse({'error': f'不支持的文件类型: .{ext}'}, status=400)

    # 校验大小
    max_bytes = TaskAttachment.MAX_SIZE_MB * 1024 * 1024
    if uploaded.size > max_bytes:
        return JsonResponse({
            'error': f'文件超过 {TaskAttachment.MAX_SIZE_MB}MB 限制'
        }, status=400)

    attachment = TaskAttachment.objects.create(
        task=task, file=uploaded, uploaded_by=request.user
    )
    log_action(request.user, '上传附件', 'attachment', attachment.id,
               uploaded.name,
               f'任务: {task.product_stage.product.name} / {task.name}')
    return JsonResponse({
        'success': True,
        'id': attachment.id,
        'filename': uploaded.name,
        'url': attachment.get_download_url(),
    })


@login_required
def attachment_download(request, attachment_id):
    """附件下载：需登录才能访问，不再直接暴露 media 静态目录"""
    attachment = get_object_or_404(TaskAttachment, pk=attachment_id)
    if not attachment.file:
        raise Http404
    return FileResponse(
        attachment.file.open('rb'),
        as_attachment=True,
        filename=attachment.file.name.rsplit('/', 1)[-1],
    )


@login_required
@require_POST
def checklist_item_add(request, task_id):
    """在任务下新增一条最小事项"""
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    name = request.POST.get('name', '').strip()
    if not name:
        return JsonResponse({'error': '事项名称不能为空'}, status=400)
    max_order = task.checklist_items.aggregate(m=models.Max('order'))['m'] or 0
    item = TaskChecklistItem.objects.create(task=task, name=name, order=max_order + 1)
    log_action(request.user, '添加清单事项', 'checklist_item', item.id,
               f'{task.product_stage.product.name} / {task.name} / {item.name}')
    return JsonResponse({'success': True, 'id': item.id, 'name': item.name})


@login_required
@require_POST
def checklist_item_toggle(request, item_id):
    """勾选/取消勾选一条最小事项"""
    item = get_object_or_404(TaskChecklistItem, pk=item_id)
    if not _check_task_permission(request.user, item.task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    item.mark_done(not item.is_done)
    return JsonResponse({
        'success': True,
        'is_done': item.is_done,
        'completed_at': item.completed_at.strftime('%Y-%m-%d %H:%M') if item.completed_at else None,
    })


@login_required
def task_checklist_modal(request, task_id):
    """返回单个任务的清单弹窗片段"""
    task = get_object_or_404(Task, pk=task_id)
    if not is_visible_to(task.product_stage.product, request.user):
        raise Http404('任务不存在或无查看权限')
    task.can_edit = _check_task_permission(request.user, task)
    return render(request, 'products/_task_checklist_modal.html', {
        'task': task,
    })


@login_required
@require_POST
def checklist_item_delete(request, item_id):
    """删除一条最小事项"""
    item = get_object_or_404(TaskChecklistItem, pk=item_id)
    if not _check_task_permission(request.user, item.task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    task = item.task
    item_name = item.name
    item.delete()
    log_action(request.user, '删除清单事项', 'checklist_item', item_id,
               f'{task.product_stage.product.name} / {task.name} / {item_name}')
    return JsonResponse({'success': True})


@login_required
@require_POST
def checklist_log_add(request, item_id):
    """在最小事项下追加一条文字日志"""
    item = get_object_or_404(TaskChecklistItem, pk=item_id)
    if not _check_task_permission(request.user, item.task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    content = request.POST.get('content', '').strip()
    if not content:
        return JsonResponse({'error': '日志内容不能为空'}, status=400)
    log = TaskChecklistLog.objects.create(item=item, user=request.user, content=content)
    log_action(request.user, '记录清单事项', 'checklist_item', item.id,
               f'{item.task.product_stage.product.name} / {item.task.name} / {item.name}',
               content[:100])
    return JsonResponse({
        'success': True,
        'id': log.id,
        'content': log.content,
        'user_name': request.user.first_name or request.user.username,
        'created_at': log.created_at.strftime('%Y-%m-%d %H:%M'),
    })


@login_required
@require_POST
def checklist_item_save_notes(request, item_id):
    """直接保存最小事项的填写内容（不追加日志，直接覆盖）"""
    item = get_object_or_404(TaskChecklistItem, pk=item_id)
    if not _check_task_permission(request.user, item.task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    item.notes = request.POST.get('notes', '').strip()
    item.is_done = bool(item.notes)
    item.save(update_fields=['notes', 'is_done'])
    log_action(request.user, '修改清单事项', 'checklist_item', item.id,
               f'{item.task.product_stage.product.name} / {item.task.name} / {item.name}',
               f'备注: {item.notes[:60]}')
    return JsonResponse({'success': True})


@login_required
@require_POST
def task_save_all_notes(request, task_id):
    """一次保存任务下所有最小事项的填写内容"""
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)
    updated_count = 0
    for item in task.checklist_items.all():
        key = f'notes_{item.pk}'
        if key in request.POST:
            item.notes = request.POST.get(key, '').strip()
            item.is_done = bool(item.notes)
            item.save(update_fields=['notes', 'is_done'])
            updated_count += 1
    if updated_count > 0:
        log_action(request.user, '修改清单事项', 'task', task.id,
                   f'{task.product_stage.product.name} / {task.name}',
                   f'批量保存 {updated_count} 条清单备注')
    return JsonResponse({'success': True})


@login_required
@require_POST
def stage_add_task(request, stage_id):
    """管理员/品负责人在阶段下新增临时任务"""
    stage = get_object_or_404(ProductStage, pk=stage_id)
    product = stage.product
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    name = request.POST.get('name', '').strip()
    if not name:
        return JsonResponse({'error': '任务名不能为空'}, status=400)
    # 计算排序号
    max_order = stage.tasks.aggregate(m=models.Max('order'))['m'] or 0
    # 立项阶段（第一阶段）新增子任务默认归阶段负责人，后续阶段不预设
    first_stage = product.stages.order_by('order').first()
    default_assignee = stage.assignee if first_stage and first_stage.pk == stage.pk else None
    task = Task.objects.create(
        product_stage=stage, name=name, order=max_order + 1,
        status='pending', assignee=default_assignee,
    )
    log_action(request.user, '添加任务', 'task', task.id,
               f'{stage.product.name} / {task.name}',
               f'在「{stage.name}」阶段新增子任务')
    task.sync_auto_todo()
    return JsonResponse({'success': True, 'task_id': task.id, 'name': task.name})


@login_required
@require_POST
def task_move(request, task_id, direction):
    """上下移动任务调整排序"""
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)

    stage = task.product_stage
    tasks = list(stage.tasks.order_by('order'))

    idx = next((i for i, t in enumerate(tasks) if t.pk == task_id), None)
    if idx is None:
        return JsonResponse({'error': '任务不存在'}, status=400)

    if direction == 'up' and idx > 0:
        task.order, tasks[idx - 1].order = tasks[idx - 1].order, task.order
        task.save(update_fields=['order'])
        tasks[idx - 1].save(update_fields=['order'])
    elif direction == 'down' and idx < len(tasks) - 1:
        task.order, tasks[idx + 1].order = tasks[idx + 1].order, task.order
        task.save(update_fields=['order'])
        tasks[idx + 1].save(update_fields=['order'])
    else:
        return JsonResponse({'success': True})  # 边界情况，不做移动

    log_action(request.user, '调整任务顺序', 'task', task.id,
               f'{stage.product.name} / {task.name}',
               f'顺序: {direction}')

    return JsonResponse({'success': True})


@login_required
@require_POST
def task_delete(request, task_id):
    task = get_object_or_404(Task, pk=task_id)
    product = task.product_stage.product
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    task_name = f'{task.product_stage.product.name} / {task.name}'
    task.delete()
    log_action(request.user, '删除任务', 'task', task_id, task_name,
               f'已删除子任务: {task_name}')
    return JsonResponse({'success': True})


@login_required
@require_POST
def stage_complete(request, stage_id):
    """部门负责人标记阶段完成，需校验所有Task已完成"""
    stage = get_object_or_404(ProductStage, pk=stage_id)
    product = stage.product
    # 权限校验：管理员、品负责人、或阶段所属部门成员
    can_operate = (
        request.user.profile.is_admin
        or product.assignee == request.user
        or stage.department == request.user.profile.department
    )
    if not can_operate:
        return JsonResponse({'error': '无权限操作此阶段'}, status=403)
    if not request.user.profile.is_admin and product.assignee != request.user:
        if stage.status != 'in_progress':
            return JsonResponse({'error': '只有进行中的阶段可以标记完成'}, status=400)
    if not stage.all_tasks_completed():
        return JsonResponse({'error': '该阶段还有未完成的任务'}, status=400)
    stage.complete()
    stage.sync_auto_todo()
    # stage.complete() 可能激活下一阶段（in_progress）或完结整个项目
    stage.product.refresh_from_db()
    for s in stage.product.stages.all():
        s.sync_auto_todo()
    stage.product.sync_auto_todo()
    log_action(request.user, '完成阶段', 'stage', stage.id,
               f'{stage.product.name} - {stage.name}',
               f'「{stage.name}」阶段所有任务已完成，标记为完成')
    return JsonResponse({'success': True, 'product_completed': stage.product.status == 'completed'})


@login_required
@require_POST
def stage_start(request, stage_id):
    """手动开始一个并行阶段"""
    stage = get_object_or_404(ProductStage, pk=stage_id)
    if not stage.allow_parallel:
        return JsonResponse({'error': '该阶段不支持手动开始'}, status=400)
    if stage.status != 'pending':
        return JsonResponse({'error': '该阶段不是待开始状态'}, status=400)
    if not stage.can_start():
        return JsonResponse({'error': '前置阶段尚未完成'}, status=400)

    # 权限校验：管理员、品负责人、或阶段所属部门成员
    product = stage.product
    can_operate = (
        request.user.profile.is_admin
        or product.assignee == request.user
        or stage.department == request.user.profile.department
    )
    if not can_operate:
        return JsonResponse({'error': '无权限操作此阶段'}, status=403)

    stage.status = 'in_progress'
    stage.started_at = timezone.now()
    stage.save()
    log_action(request.user, '开始阶段', 'stage', stage.id,
               f'{stage.product.name} - {stage.name}',
               f'手动开始并行阶段「{stage.name}」')
    return JsonResponse({'success': True})


@login_required
@require_POST
def stage_update_field(request, stage_id):
    """更新阶段字段（负责人、开始时间、预计结束）"""
    stage = get_object_or_404(ProductStage, pk=stage_id)
    product = stage.product
    # 管理员 / 品负责人 / 阶段负责人 都可编辑阶段字段
    if not (
        request.user.profile.is_admin
        or product.assignee == request.user
        or stage.assignee == request.user
    ):
        return JsonResponse({'error': '无权限操作'}, status=403)

    field = request.POST.get('field', '')
    value = request.POST.get('value', '')

    field_label_map = {
        'assignee': '负责人',
        'started_at': '开始时间',
        'expected_end_date': '预计结束日期',
    }
    old_val = None
    new_val = None
    old_assignee = stage.assignee  # 通知用

    if field == 'assignee':
        old_val = stage.assignee.username if stage.assignee else '无'
        if not value:
            return JsonResponse({'error': '阶段负责人不能为空'}, status=400)
        try:
            stage.assignee = User.objects.get(pk=int(value), is_active=True)
        except (User.DoesNotExist, ValueError):
            return JsonResponse({'error': '阶段负责人无效'}, status=400)
        new_val = stage.assignee.username if stage.assignee else '无'
    elif field == 'started_at':
        old_val = stage.started_at.strftime('%Y-%m-%d') if stage.started_at else '无'
        new_started = _parse_dt(value)
        if new_started and stage.expected_end_date and new_started.date() > stage.expected_end_date:
            return JsonResponse({'error': '开始时间不能大于预计结束日期'}, status=400)
        # 校验：阶段开始时间必须在项目时间范围内
        if new_started and product.started_at and new_started < product.started_at:
            return JsonResponse({'error': '阶段开始时间不能早于项目开始时间'}, status=400)
        if new_started and product.expected_end_date and new_started.date() > product.expected_end_date:
            return JsonResponse({'error': '阶段开始时间不能晚于项目预计结束'}, status=400)
        stage.started_at = new_started
        new_val = stage.started_at.strftime('%Y-%m-%d') if stage.started_at else '无'
    elif field == 'expected_end_date':
        old_val = stage.expected_end_date.strftime('%Y-%m-%d') if stage.expected_end_date else '无'
        new_end = datetime.strptime(value, '%Y-%m-%d').date() if value else None
        if new_end and stage.started_at and new_end < stage.started_at.date():
            return JsonResponse({'error': '预计结束日期不能小于开始时间'}, status=400)
        # 校验：阶段结束不能超出项目时间范围
        if new_end and product.expected_end_date and new_end > product.expected_end_date:
            return JsonResponse({'error': '阶段预计结束不能晚于项目预计结束'}, status=400)
        if new_end and product.started_at and new_end < product.started_at.date():
            return JsonResponse({'error': '阶段预计结束不能早于项目开始时间'}, status=400)
        stage.expected_end_date = new_end
        new_val = stage.expected_end_date.strftime('%Y-%m-%d') if stage.expected_end_date else '无'
    else:
        return JsonResponse({'error': f'不支持的字段: {field}'}, status=400)

    stage.save()
    if field == 'assignee':
        _notify_new_assignee(stage, old_assignee, stage.assignee, request.user,
                             f'“{product.name} · {stage.name}”阶段')
    stage.sync_auto_todo()
    field_label = field_label_map.get(field, field)
    log_action(request.user, '修改阶段', 'stage', stage.id,
               f'{product.name} / {stage.name}',
               f'{field_label}: {old_val} → {new_val}')
    return JsonResponse({'success': True})


@login_required
@require_POST
def product_publish(request, pk):
    """负责人发布草稿，项目正式开始"""
    product = get_object_or_404(Product, pk=pk)
    if product.status != 'draft':
        return JsonResponse({'error': '只有草稿状态可以发布'}, status=400)
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    product.publish()
    product.sync_auto_todo()
    for stage in product.stages.all():
        stage.sync_auto_todo()
    log_action(request.user, '发布新品', 'product', product.id, product.name,
               '从草稿发布，项目正式开始')
    return JsonResponse({'success': True})


@login_required
@require_POST
def product_pause(request, pk):
    """暂停项目：暂停期间不再发送任何自动通知"""
    product = get_object_or_404(Product, pk=pk)
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    if not product.pause():
        return JsonResponse({'error': '只有进行中的项目可以暂停'}, status=400)
    log_action(request.user, '暂停项目', 'product', product.id, product.name,
               '项目暂停，暂停期间不再发送通知')
    return JsonResponse({'success': True})


@login_required
@require_POST
def product_resume(request, pk):
    """恢复被暂停的项目"""
    product = get_object_or_404(Product, pk=pk)
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    if not product.resume():
        return JsonResponse({'error': '只有暂停中的项目可以恢复'}, status=400)
    log_action(request.user, '恢复项目', 'product', product.id, product.name,
               '项目恢复，重新开始通知')
    return JsonResponse({'success': True})


@login_required
@require_POST
def product_cancel(request, pk):
    """管理员/品负责人取消一个品"""
    product = get_object_or_404(Product, pk=pk)
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    if product.status not in ('active', 'paused'):
        return JsonResponse({'error': '只能取消进行中或暂停中的品'}, status=400)
    product.status = 'cancelled'
    # 归档页用 actual_end_date 当「取消时间」排序和筛选，取消时补写；
    # 只在为空时写，避免覆盖掉已有数据
    if not product.actual_end_date:
        product.actual_end_date = timezone.now()
    product.save()
    product.sync_all_auto_todos()
    log_action(request.user, '取消品', 'product', product.id, product.name,
               f'状态: {product.get_status_display()} → 已取消')
    messages.success(request, f'"{product.name}" 已取消。')
    return redirect('kanban')


@login_required
@require_POST
def task_update_field(request, task_id):
    """更新任务字段（开始时间、预计结束日期、负责人、截止日期）"""
    task = get_object_or_404(Task, pk=task_id)
    if not _check_task_permission(request.user, task):
        return JsonResponse({'error': '无权限操作此任务'}, status=403)

    # 时间字段、前置任务和执行人只有管理员/品负责人/阶段负责人能改。
    # 执行人本人虽然能操作自己的任务（完成任务、传附件），但不能改「负责人」——
    # 否则可以自己把任务转派给别人或把自己摘掉。
    managed_fields = {'started_at', 'expected_end_date', 'deadline',
                      'predecessor', 'assignee'}
    field = request.POST.get('field', '')
    if field in managed_fields:
        product = task.product_stage.product
        stage = task.product_stage
        can_manage_fields = (
            request.user.profile.is_admin
            or product.assignee == request.user
            or stage.assignee == request.user
        )
        if not can_manage_fields:
            if field == 'assignee':
                return JsonResponse(
                    {'error': '只有管理员、品负责人或阶段负责人可以修改执行人'},
                    status=403,
                )
            return JsonResponse({'error': '无权限修改时间字段'}, status=403)

    field = request.POST.get('field', '')
    value = request.POST.get('value', '')

    field_label_map = {
        'started_at': '开始时间',
        'expected_end_date': '预计结束日期',
        'deadline': '截止日期',
        'assignee': '负责人',
        'predecessor': '前置任务',
    }

    # 记录修改前的值
    old_val = None
    old_assignee = task.assignee  # 通知用
    stage = task.product_stage
    if field == 'started_at':
        old_val = task.started_at.strftime('%Y-%m-%d') if task.started_at else '无'
        new_started = _parse_dt(value)
        if new_started and task.is_blocked:
            return JsonResponse({
                'error': f'前置任务「{task.blocking_predecessor_name}」未完成，暂不能设置开始时间',
            }, status=400)
        if new_started and task.expected_end_date and new_started.date() > task.expected_end_date:
            return JsonResponse({'error': '开始时间不能大于预计结束日期'}, status=400)
        # 校验：任务开始时间必须在阶段时间范围内
        if new_started and stage.started_at and new_started < stage.started_at:
            return JsonResponse({'error': '任务开始时间不能早于阶段开始时间'}, status=400)
        if new_started and stage.expected_end_date and new_started.date() > stage.expected_end_date:
            return JsonResponse({'error': '任务开始时间不能晚于阶段预计结束'}, status=400)
        task.started_at = new_started
        new_val = task.started_at.strftime('%Y-%m-%d') if task.started_at else '无'
    elif field == 'expected_end_date':
        old_val = task.expected_end_date.strftime('%Y-%m-%d') if task.expected_end_date else '无'
        new_end = datetime.strptime(value, '%Y-%m-%d').date() if value else None
        if new_end and task.started_at and new_end < task.started_at.date():
            return JsonResponse({'error': '预计结束日期不能小于开始时间'}, status=400)
        # 校验：任务结束不能超出阶段时间范围
        if new_end and stage.expected_end_date and new_end > stage.expected_end_date:
            return JsonResponse({'error': '任务预计结束不能晚于阶段预计结束'}, status=400)
        if new_end and stage.started_at and new_end < stage.started_at.date():
            return JsonResponse({'error': '任务预计结束不能早于阶段开始时间'}, status=400)
        task.expected_end_date = new_end
        new_val = task.expected_end_date.strftime('%Y-%m-%d') if task.expected_end_date else '无'
    elif field == 'deadline':
        old_val = task.deadline.strftime('%Y-%m-%d') if task.deadline else '无'
        task.deadline = datetime.strptime(value, '%Y-%m-%d').date() if value else None
        new_val = task.deadline.strftime('%Y-%m-%d') if task.deadline else '无'
    elif field == 'assignee':
        old_val = task.assignee.username if task.assignee else '无'
        if value:
            try:
                task.assignee = User.objects.get(pk=int(value))
            except (User.DoesNotExist, ValueError):
                task.assignee = None
        else:
            task.assignee = None
        new_val = task.assignee.username if task.assignee else '无'
    elif field == 'predecessor':
        old_names = [p.name for p in task.depends_on.all()]
        old_val = '、'.join(old_names) if old_names else '无'
        # 多选：value 是逗号分隔的任务 id（单选时也兼容）
        raw_ids = [part for part in value.split(',') if part.strip()]
        predecessors = []
        seen_ids = set()
        for raw_id in raw_ids:
            try:
                predecessor = Task.objects.prefetch_related('depends_on').get(
                    pk=int(raw_id), product_stage__product=stage.product,
                )
            except (Task.DoesNotExist, ValueError):
                return JsonResponse({
                    'error': '前置任务不存在，或不属于当前项目',
                }, status=400)
            if predecessor.pk == task.pk:
                return JsonResponse({'error': '前置任务不能是任务自身'}, status=400)
            if predecessor.pk in seen_ids:
                continue
            if task.creates_dependency_cycle([predecessor]):
                return JsonResponse({
                    'error': f'「{predecessor.name}」已直接或间接依赖此任务，不能设为前置任务',
                }, status=400)
            if task.status == 'completed' and predecessor.status != 'completed':
                return JsonResponse({
                    'error': '已完成的任务不能设置未完成的前置任务',
                }, status=400)
            seen_ids.add(predecessor.pk)
            predecessors.append(predecessor)

        task.depends_on.set(predecessors)
        # 前置任务未全部完成时，任务不能开始：清掉已有的开始时间，状态回到待开始。
        # 等最后一个前置任务完成时再自动补开始/结束时间。
        if task.is_blocked:
            task.started_at = None
        new_val = '、'.join(p.name for p in predecessors) if predecessors else '无'
    else:
        return JsonResponse({'error': f'不支持的字段: {field}'}, status=400)

    field_label = field_label_map.get(field, field)
    detail = f'{field_label}: {old_val} → {new_val}'

    task.save()
    if field == 'assignee':
        product = task.product_stage.product
        stage = task.product_stage
        _notify_new_assignee(task, old_assignee, task.assignee, request.user,
                             f'“{product.name} · {stage.name} · {task.name}”任务')
    # 时间字段变更后，状态可能随之改变（如设了已过期的预计结束日期），立即重算并一并返回
    task.update_status()
    task.sync_auto_todo()
    log_action(request.user, '修改任务', 'task', task.id,
               f'{task.product_stage.product.name} / {task.name}', detail)
    return JsonResponse({
        'success': True,
        'status': task.status,
        'status_display': task.get_status_display(),
    })


@login_required
@require_POST
def product_update_field(request, pk):
    """更新品字段（负责人、开始时间、预计结束日期）"""
    product = get_object_or_404(Product, pk=pk)
    if not (request.user.profile.is_admin or product.assignee == request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    field = request.POST.get('field', '')
    value = request.POST.get('value', '')

    field_label_map = {
        'assignee': '负责人',
        'started_at': '开始时间',
        'expected_end_date': '预计结束日期',
    }

    old_val = None
    old_assignee = product.assignee  # 通知用
    if field == 'assignee':
        old_val = product.assignee.username if product.assignee else '无'
        if value:
            try:
                product.assignee = User.objects.get(pk=int(value))
            except (User.DoesNotExist, ValueError):
                product.assignee = None
        else:
            product.assignee = None
        new_val = product.assignee.username if product.assignee else '无'
    elif field == 'started_at':
        old_val = product.started_at.strftime('%Y-%m-%d') if product.started_at else '无'
        new_started = _parse_dt(value)
        if new_started and product.expected_end_date and new_started.date() > product.expected_end_date:
            return JsonResponse({'error': '开始时间不能大于预计结束日期'}, status=400)
        # 反向校验：项目开始时间收紧后，不能晚于任何一个阶段的开始时间
        if new_started:
            for st in product.stages.all():
                if st.started_at and st.started_at < new_started:
                    return JsonResponse({'error': f'项目开始时间不能晚于「{st.name}」阶段的开始时间'}, status=400)
        product.started_at = new_started
        new_val = product.started_at.strftime('%Y-%m-%d') if product.started_at else '无'
    elif field == 'expected_end_date':
        old_val = product.expected_end_date.strftime('%Y-%m-%d') if product.expected_end_date else '无'
        new_end = datetime.strptime(value, '%Y-%m-%d').date() if value else None
        if new_end and product.started_at and new_end < product.started_at.date():
            return JsonResponse({'error': '预计结束日期不能小于开始时间'}, status=400)
        # 反向校验：项目预计结束提前，不能早于任何一个阶段的预计结束时间
        if new_end:
            for st in product.stages.all():
                if st.expected_end_date and st.expected_end_date > new_end:
                    return JsonResponse({'error': f'项目预计结束不能早于「{st.name}」阶段的预计结束'}, status=400)
        product.expected_end_date = new_end
        new_val = product.expected_end_date.strftime('%Y-%m-%d') if product.expected_end_date else '无'
    else:
        return JsonResponse({'error': f'不支持的字段: {field}'}, status=400)

    field_label = field_label_map.get(field, field)
    detail = f'{field_label}: {old_val} → {new_val}'

    product.save()
    if field == 'assignee':
        _notify_new_assignee(product, old_assignee, product.assignee, request.user,
                             f'“{product.name}”项目总负责人')
    product.sync_auto_todo()
    log_action(request.user, '修改品', 'product', product.id, product.name, detail)
    return JsonResponse({'success': True})


@login_required
@require_POST
def product_update_profile(request, pk):
    """批量保存产品资料字段（管理员或品负责人）"""
    product = get_object_or_404(Product, pk=pk)
    if not product.can_be_managed_by(request.user):
        return JsonResponse({'error': '无权限操作'}, status=403)
    # 必须先于 _apply_product_profile_fields：后者会把 POST 值写进实例，
    # 之后就读不到数据库里的原值，老数据豁免的判据就失效了。
    error = _validate_required_profile_fields(request.POST, product=product)
    if error:
        return JsonResponse({'error': error}, status=400)
    _apply_product_profile_fields(product, request.POST)
    product.save()
    log_action(request.user, '修改品', 'product', product.id, product.name, '更新产品资料')
    return JsonResponse({'success': True})
