from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from django.contrib.auth.models import User
from django.urls import reverse
from datetime import date, timedelta
from unittest.mock import patch, MagicMock
from accounts.models import Department
from templates_app.models import StageTemplate, TaskTemplate
from products.models import Product, ProductStage, Task
from .models import ReminderLog, UpwardNotifyLog
from .scheduler import scan_and_remind
from .weekend import is_silenced, is_weekend
from .upward_notify import notify_upward


def send_message_url(entity_type, entity_id):
    return reverse('send_wechat_message_view', args=[entity_type, entity_id])


class ReminderTest(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='策划部')
        self.user = User.objects.create_user(username='tester', password='pass')
        self.user.profile.department = self.dept
        self.user.profile.wechat_userid = 'test_wechat_id'
        self.user.profile.save()

        st = StageTemplate.objects.create(name='阶段1', order=1, department=self.dept)
        TaskTemplate.objects.create(stage_template=st, name='任务A', order=1)

        self.product = Product.objects.create(name='测试品', creator=self.user)
        self.product.create_stages_from_templates()
        self.task = self.product.stages.first().tasks.first()
        self.task.assignee = self.user
        self.task.deadline = date.today() - timedelta(days=1)  # 昨天 → 超期
        self.task.save()

    @patch('reminders.wechat.send_wechat_message')
    def test_overdue_reminder_sent(self, mock_send):
        mock_send.return_value = True
        scan_and_remind()

        # 检查提醒记录
        self.assertTrue(ReminderLog.objects.filter(
            task=self.task, reminder_type='overdue'
        ).exists())
        self.task.refresh_from_db()
        self.assertEqual(self.task.status, 'overdue')

    @patch('reminders.wechat.send_wechat_message')
    def test_reminder_not_sent_twice_same_day(self, mock_send):
        mock_send.return_value = True
        scan_and_remind()
        scan_and_remind()  # 第二次不应发送

        # 按收件人过滤而不是数总调用数：聚合通知路径共用同一个 patch 点，
        # 数总数会在别的路径发消息时假绿。
        to_tester = [c for c in mock_send.call_args_list if c[0][0] == 'test_wechat_id']
        self.assertEqual(len(to_tester), 1)
        self.assertEqual(ReminderLog.objects.filter(task=self.task).count(), 1)

    @patch('reminders.wechat.send_wechat_message')
    def test_upcoming_reminder(self, mock_send):
        mock_send.return_value = True
        self.task.deadline = date.today() + timedelta(days=2)  # 2天后 → 临近
        self.task.status = 'pending'
        self.task.save()

        scan_and_remind()
        self.assertTrue(ReminderLog.objects.filter(
            task=self.task, reminder_type='upcoming'
        ).exists())

    @patch('reminders.wechat.send_wechat_message')
    def test_no_reminder_for_future_task(self, mock_send):
        mock_send.return_value = True
        self.task.deadline = date.today() + timedelta(days=10)
        self.task.status = 'pending'
        self.task.save()

        scan_and_remind()
        mock_send.assert_not_called()


class SendMessageViewTest(TestCase):
    """发消息权限与编辑权限同步：谁能编辑某个人负责的品/阶段/任务，谁就能给这个人发消息"""

    def setUp(self):
        self.dept_a = Department.objects.create(name='策划部')
        self.dept_b = Department.objects.create(name='设计部')

        self.admin = User.objects.create_user(username='admin', password='pass')
        self.admin.profile.department = self.dept_a
        self.admin.profile.role = 'admin'
        self.admin.profile.save()

        # 品负责人，也绑定了企业微信
        self.product_owner = User.objects.create_user(username='owner', password='pass')
        self.product_owner.profile.department = self.dept_a
        self.product_owner.profile.wechat_userid = 'wx_owner'
        self.product_owner.profile.save()

        # 阶段（设计部）负责人
        self.stage_assignee = User.objects.create_user(username='stage_lead', password='pass')
        self.stage_assignee.profile.department = self.dept_b
        self.stage_assignee.profile.wechat_userid = 'wx_stage_lead'
        self.stage_assignee.profile.save()

        # 设计部普通成员（阶段进行中时可编辑该阶段）
        self.dept_b_member = User.objects.create_user(username='designer', password='pass')
        self.dept_b_member.profile.department = self.dept_b
        self.dept_b_member.profile.save()

        # 与本品无关的部门成员
        self.outsider = User.objects.create_user(username='outsider', password='pass')
        self.outsider.profile.department = self.dept_a
        self.outsider.profile.save()

        # 任务负责人（无企业微信绑定，用于测试未绑定场景）
        self.task_assignee_no_wechat = User.objects.create_user(username='task_guy', password='pass')
        self.task_assignee_no_wechat.profile.department = self.dept_b
        self.task_assignee_no_wechat.profile.save()

        st1 = StageTemplate.objects.create(name='阶段1', order=1, department=self.dept_a)
        TaskTemplate.objects.create(stage_template=st1, name='任务A', order=1)
        st2 = StageTemplate.objects.create(name='阶段2', order=2, department=self.dept_b)
        TaskTemplate.objects.create(stage_template=st2, name='任务B', order=1)

        self.product = Product.objects.create(
            name='测试品', creator=self.admin, assignee=self.product_owner,
        )
        self.product.create_stages_from_templates()
        self.stage1 = self.product.stages.get(order=1)
        self.stage2 = self.product.stages.get(order=2)
        self.stage2.assignee = self.stage_assignee
        self.stage2.status = 'in_progress'
        self.stage2.save()

        self.task_in_stage2 = self.stage2.tasks.first()
        self.task_in_stage2.assignee = self.task_assignee_no_wechat
        self.task_in_stage2.save()

    @patch('reminders.wechat.send_wechat_message')
    def test_admin_can_message_product_owner(self, mock_send):
        mock_send.return_value = True
        self.client.login(username='admin', password='pass')
        resp = self.client.post(send_message_url('product', self.product.pk), {'content': '进度如何？'})
        self.assertEqual(resp.status_code, 200)
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'wx_owner')

    @patch('reminders.wechat.send_wechat_message')
    def test_dept_member_can_message_stage_assignee_when_in_progress(self, mock_send):
        """阶段进行中时，所属部门成员可以给阶段负责人发消息（权限与编辑该阶段一致）"""
        mock_send.return_value = True
        self.client.login(username='designer', password='pass')
        resp = self.client.post(send_message_url('stage', self.stage2.pk), {'content': '设计稿进展？'})
        self.assertEqual(resp.status_code, 200)
        mock_send.assert_called_once()
        self.assertEqual(mock_send.call_args[0][0], 'wx_stage_lead')

    @patch('reminders.wechat.send_wechat_message')
    def test_outsider_cannot_message_stage_assignee(self, mock_send):
        """与该阶段无关的用户不能发消息"""
        self.client.login(username='outsider', password='pass')
        resp = self.client.post(send_message_url('stage', self.stage2.pk), {'content': '你好'})
        self.assertEqual(resp.status_code, 403)
        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message')
    def test_dept_member_can_message_task_assignee_when_stage_in_progress(self, mock_send):
        """阶段进行中时，所属部门成员对该阶段下任务有编辑权限，因此也能给任务负责人发消息"""
        mock_send.return_value = False  # 该任务负责人没绑定企业微信，不会走到这一步
        self.client.login(username='designer', password='pass')
        resp = self.client.post(send_message_url('task', self.task_in_stage2.pk), {'content': '你好'})
        self.assertEqual(resp.status_code, 400)  # 权限通过，但未绑定企业微信
        self.assertIn('企业微信', resp.json()['error'])

    def test_cannot_send_to_entity_without_assignee(self):
        self.client.login(username='admin', password='pass')
        resp = self.client.post(send_message_url('stage', self.stage1.pk), {'content': '你好'})
        self.assertEqual(resp.status_code, 400)

    @patch('reminders.wechat.send_wechat_message')
    def test_empty_content_rejected(self, mock_send):
        self.client.login(username='admin', password='pass')
        resp = self.client.post(send_message_url('product', self.product.pk), {'content': '  '})
        self.assertEqual(resp.status_code, 400)
        mock_send.assert_not_called()

    def test_invalid_entity_type_rejected(self):
        self.client.login(username='admin', password='pass')
        resp = self.client.post(send_message_url('user', 1), {'content': '你好'})
        self.assertEqual(resp.status_code, 400)

    def test_requires_login(self):
        resp = self.client.post(send_message_url('product', self.product.pk), {'content': '你好'})
        self.assertEqual(resp.status_code, 302)  # 重定向到登录页


class StageProductOverdueScanTest(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='扫描测试部门')
        self.stage_owner = User.objects.create(username='scan_so', first_name='扫描阶段负责人')
        self.product_owner = User.objects.create(username='scan_po', first_name='扫描品负责人')
        self.product_owner.profile.wechat_userid = 'wx_scan_po'
        self.product_owner.profile.save()
        self.task_assignee = User.objects.create(username='scan_ta', first_name='扫描任务人')

        self.product = Product.objects.create(
            name='扫描测试品', creator=self.task_assignee, assignee=self.product_owner,
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='扫描测试阶段', department=self.dept,
            assignee=self.stage_owner, order=1,
        )
        self.task = Task.objects.create(
            product_stage=self.stage, name='扫描测试任务', assignee=self.task_assignee,
            order=1, status='overdue', deadline=date.today() - timedelta(days=2),
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_scan_notifies_product_owner_for_overdue_stage(self, mock_send):
        from reminders.scheduler import scan_and_remind
        scan_and_remind()
        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_scan_po']
        self.assertEqual(len(calls), 1)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_scan_does_not_duplicate_same_day(self, mock_send):
        from reminders.scheduler import scan_and_remind
        scan_and_remind()
        scan_and_remind()
        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_scan_po']
        self.assertEqual(len(calls), 1)

    def test_scan_creates_upward_notify_log(self):
        from reminders.scheduler import scan_and_remind
        with patch('reminders.wechat.send_wechat_message', return_value=True):
            scan_and_remind()
        self.assertTrue(
            UpwardNotifyLog.objects.filter(
                content_type_label='stage', object_id=self.stage.pk,
                event_type='overdue', sent_date=date.today(),
            ).exists()
        )


class StageOverdueAggregationTest(TestCase):
    """品总负责人同时管多个品、每个品多个阶段超期时，只应收到一条消息。"""

    def setUp(self):
        self.dept = Department.objects.create(name='阶段聚合部门')
        self.creator = User.objects.create(username='sagg_creator', first_name='阶段聚合创建人')

        self.owner = User.objects.create(username='sagg_owner', first_name='阶段聚合负责人')
        self.owner.profile.wechat_userid = 'wx_sagg_owner'
        self.owner.profile.save()

        # 三个品都归同一个人负责，每个品下两个超期阶段
        for p_idx in (1, 2, 3):
            product = Product.objects.create(
                name=f'阶段聚合品{p_idx}', creator=self.creator, assignee=self.owner,
            )
            for s_idx in (1, 2):
                stage = ProductStage.objects.create(
                    product=product, name=f'阶段{p_idx}-{s_idx}',
                    department=self.dept, order=s_idx,
                )
                Task.objects.create(
                    product_stage=stage, name=f'任务{p_idx}-{s_idx}',
                    order=1, status='overdue',
                    deadline=date.today() - timedelta(days=1),
                )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_many_overdue_stages_send_one_message(self, mock_send):
        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_sagg_owner']
        self.assertEqual(len(calls), 1, '6 个超期阶段应收敛成 1 条消息')

        content = calls[0][0][1]
        self.assertIn('您负责的 3 个项目存在超期任务', content)
        for p_idx in (1, 2, 3):
            self.assertIn(f'{p_idx}. 阶段聚合品{p_idx}', content)
            # 同一个品下的两个阶段合并到同一行，并带阶段负责人
            self.assertIn(
                f'超期阶段：阶段{p_idx}-1（未指定）、阶段{p_idx}-2（未指定）',
                content,
            )
            # 精准到超期任务名，格式与管理员汇总一致
            self.assertIn(
                f'超期任务：任务{p_idx}-1、任务{p_idx}-2', content,
            )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_log_written_per_stage(self, mock_send):
        scan_and_remind()
        self.assertEqual(
            UpwardNotifyLog.objects.filter(
                content_type_label='stage', event_type='overdue', sent_date=date.today(),
            ).count(),
            6,
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_ownerless_product_skipped(self, mock_send):
        for product in Product.objects.filter(name__startswith='阶段聚合品'):
            product.assignee = None
            product.save()
        scan_and_remind()
        self.assertEqual(
            [c for c in mock_send.call_args_list if c[0][0] == 'wx_sagg_owner'], [],
        )


class ProductOverdueAggregationTest(TestCase):
    """多个品同时超期时，每个管理员每天只应收到 **一条** 聚合消息。"""

    def setUp(self):
        self.dept = Department.objects.create(name='聚合测试部门')
        self.creator = User.objects.create(username='agg_creator', first_name='聚合创建人')

        self.admin1 = User.objects.create(username='agg_admin1', first_name='管理员甲')
        self.admin1.profile.role = 'admin'
        self.admin1.profile.wechat_userid = 'wx_admin1'
        self.admin1.profile.save()

        self.admin2 = User.objects.create(username='agg_admin2', first_name='管理员乙')
        self.admin2.profile.role = 'admin'
        self.admin2.profile.wechat_userid = 'wx_admin2'
        self.admin2.profile.save()

        # 管理员丙没绑企微 —— 应被跳过，且不影响其他人
        self.admin3 = User.objects.create(username='agg_admin3', first_name='管理员丙')
        self.admin3.profile.role = 'admin'
        self.admin3.profile.save()

        self.products = []
        for idx in (1, 2):
            product = Product.objects.create(
                name=f'聚合超期品{idx}', creator=self.creator,
            )
            stage = ProductStage.objects.create(
                product=product, name=f'聚合阶段{idx}', department=self.dept, order=1,
            )
            Task.objects.create(
                product_stage=stage, name=f'聚合任务{idx}',
                order=1, status='overdue', deadline=date.today() - timedelta(days=1),
            )
            self.products.append(product)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_two_overdue_products_send_one_message_per_admin(self, mock_send):
        scan_and_remind()

        for userid in ('wx_admin1', 'wx_admin2'):
            calls = [c for c in mock_send.call_args_list if c[0][0] == userid]
            self.assertEqual(len(calls), 1, f'{userid} 应只收到 1 条聚合消息')
            # 一条消息里要同时列出两个品
            content = calls[0][0][1]
            self.assertIn('聚合超期品1', content)
            self.assertIn('聚合超期品2', content)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_admin_message_lists_overdue_stages_and_assignees(self, mock_send):
        """管理员聚合消息要列出每个品具体哪些阶段超期、各自由谁负责、任务归谁做。"""
        owner_a = User.objects.create(username='agg_owner_a', first_name='阶段负责人甲')
        owner_b = User.objects.create(username='agg_owner_b', first_name='阶段负责人乙')

        # 品1：两个超期阶段，都是甲负责；任务执行人也填上
        first_stage = self.products[0].stages.first()
        first_stage.assignee = owner_a
        first_stage.save()
        first_task = first_stage.tasks.first()
        first_task.assignee = owner_a
        first_task.save()
        second_stage = ProductStage.objects.create(
            product=self.products[0], name='聚合阶段1-2',
            department=self.dept, order=2, assignee=owner_a,
        )
        Task.objects.create(
            product_stage=second_stage, name='聚合任务1-2', order=1,
            status='overdue', deadline=date.today() - timedelta(days=1),
            assignee=owner_a,
        )
        # 同一阶段两个超期任务 → 该阶段数量应为 2
        Task.objects.create(
            product_stage=second_stage, name='聚合任务1-3', order=2,
            status='overdue', deadline=date.today() - timedelta(days=1),
            assignee=owner_a,
        )

        # 品2：乙负责
        other_stage = self.products[1].stages.first()
        other_stage.assignee = owner_b
        other_stage.save()
        other_task = other_stage.tasks.first()
        other_task.assignee = owner_b
        other_task.save()

        scan_and_remind()

        content = [c for c in mock_send.call_args_list if c[0][0] == 'wx_admin1'][0][0][1]
        # 品名一行，不带引号和数量后缀
        self.assertIn('聚合超期品1', content)
        self.assertNotIn('“聚合超期品1”（', content)
        # 阶段只列名称和负责人，任务行只列任务名
        self.assertIn(
            '超期阶段：聚合阶段1（阶段负责人甲）、聚合阶段1-2（阶段负责人甲）',
            content,
        )
        self.assertIn('超期阶段：聚合阶段2（阶段负责人乙）', content)
        self.assertIn(
            '超期任务：聚合任务1、聚合任务1-2、聚合任务1-3', content,
        )
        self.assertIn('超期任务：聚合任务2', content)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_unassigned_stage_shows_placeholder(self, mock_send):
        """超期阶段没设负责人时写明「未指定」，而不是直接省略。"""
        scan_and_remind()

        content = [c for c in mock_send.call_args_list if c[0][0] == 'wx_admin1'][0][0][1]
        self.assertIn('超期阶段：聚合阶段1（未指定）', content)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_unbound_admin_skipped(self, mock_send):
        scan_and_remind()
        called_userids = [c[0][0] for c in mock_send.call_args_list]
        self.assertEqual(set(called_userids), {'wx_admin1', 'wx_admin2'})

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_non_admin_product_owner_not_aggregated(self, mock_send):
        """品负责人不是管理员时，只收阶段超期那条（单品），不收品级聚合。"""
        owner = User.objects.create(username='agg_owner', first_name='聚合品负责人')
        owner.profile.wechat_userid = 'wx_owner'
        owner.profile.save()
        self.products[0].assignee = owner
        self.products[0].save()

        scan_and_remind()

        stage_calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_owner']
        self.assertEqual(len(stage_calls), 1)
        self.assertNotIn('聚合超期品2', stage_calls[0][0][1])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_dedup_log_written_per_product(self, mock_send):
        """聚合发送了，但 UpwardNotifyLog 仍逐品记录，保证明天不会重复计入。"""
        scan_and_remind()
        for product in self.products:
            self.assertTrue(
                UpwardNotifyLog.objects.filter(
                    content_type_label='product', object_id=product.pk,
                    event_type='overdue', sent_date=date.today(),
                ).exists(),
                f'品 {product.pk} 应有超期通知日志',
            )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_second_scan_same_day_sends_nothing_new(self, mock_send):
        scan_and_remind()
        first = len(mock_send.call_args_list)
        scan_and_remind()
        self.assertEqual(len(mock_send.call_args_list), first)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_only_newly_overdue_product_listed(self, mock_send):
        """昨天已通知过品1，今天只有品2超期 → 消息里只有品2。"""
        UpwardNotifyLog.objects.create(
            content_type_label='product', object_id=self.products[0].pk,
            event_type='overdue', sent_date=date.today(),
        )
        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_admin1']
        self.assertEqual(len(calls), 1)
        content = calls[0][0][1]
        self.assertIn('聚合超期品2', content)
        self.assertNotIn('聚合超期品1', content)


class ReminderScanModeTest(TestCase):
    """提前预警与超期提醒分两个时间点执行，互不串场。"""

    def setUp(self):
        self.dept = Department.objects.create(name='分时提醒部门')
        self.creator = User.objects.create(username='mode_creator', first_name='创建人')

        self.admin = User.objects.create(username='mode_admin', first_name='管理员')
        self.admin.profile.role = 'admin'
        self.admin.profile.wechat_userid = 'wx_mode_admin'
        self.admin.profile.save()

        self.owner = User.objects.create(username='mode_owner', first_name='品负责人')
        self.owner.profile.wechat_userid = 'wx_mode_owner'
        self.owner.profile.save()

        self.executor = User.objects.create(username='mode_exec', first_name='执行人')
        self.executor.profile.wechat_userid = 'wx_mode_exec'
        self.executor.profile.save()

        self.product = Product.objects.create(
            name='分时提醒品', creator=self.creator, assignee=self.owner,
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='分时阶段', department=self.dept, order=1,
            status='in_progress',
            started_at=timezone.now() - timedelta(days=1),
        )
        # 2 天后到期 → 提前预警
        Task.objects.create(
            product_stage=self.stage, name='临近任务', assignee=self.executor,
            order=1, expected_end_date=date.today() + timedelta(days=2),
            deadline=date.today() + timedelta(days=2),
        )
        # 已超期 → 超期提醒
        Task.objects.create(
            product_stage=self.stage, name='超期任务', assignee=self.executor,
            order=2, status='overdue',
            expected_end_date=date.today() - timedelta(days=1),
            deadline=date.today() - timedelta(days=1),
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_advance_mode_sends_only_upcoming(self, mock_send):
        scan_and_remind(mode='advance')
        joined = '\n'.join(c[0][1] for c in mock_send.call_args_list)
        self.assertIn('距离截止还有 2 天', joined)
        self.assertNotIn('已超期', joined)
        self.assertNotIn('个项目存在超期任务', joined)
        # 到期前提醒仍保留原来的「姓名 + 你好」开头
        self.assertIn('执行人你好，我是项目管理智能机器人。', joined)
        # 管理员不收到期前提醒
        self.assertEqual(
            [c for c in mock_send.call_args_list if c[0][0] == 'wx_mode_admin'], []
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_other_mode_skips_upcoming(self, mock_send):
        scan_and_remind(mode='other')
        joined = '\n'.join(c[0][1] for c in mock_send.call_args_list)
        self.assertIn('已超期', joined)
        self.assertNotIn('距离截止还有', joined)
        # 超期提醒统一用「您好，」开头，不再带姓名和「你好」
        for content in (c[0][1] for c in mock_send.call_args_list):
            self.assertTrue(content.startswith('您好，我是项目管理智能机器人。'), content)
            self.assertNotIn('你好', content)
        # 管理员照常收品级超期汇总
        self.assertTrue(
            [c for c in mock_send.call_args_list if c[0][0] == 'wx_mode_admin']
        )


class UpwardNotifyLogTest(TestCase):
    def test_unique_constraint_prevents_duplicate_same_day(self):
        from datetime import date
        UpwardNotifyLog.objects.create(
            content_type_label='stage', object_id=1,
            event_type='overdue', sent_date=date(2026, 7, 21),
        )
        with self.assertRaises(Exception):
            UpwardNotifyLog.objects.create(
                content_type_label='stage', object_id=1,
                event_type='overdue', sent_date=date(2026, 7, 21),
            )


class NotifyUpwardTest(TestCase):
    def setUp(self):
        self.dept = Department.objects.create(name='测试部门')
        self.stage_owner = User.objects.create(username='stage_owner', first_name='阶段负责人')
        self.stage_owner.profile.department = self.dept
        self.stage_owner.profile.wechat_userid = 'wx_stage_owner'
        self.stage_owner.profile.save()

        self.product_owner = User.objects.create(username='product_owner', first_name='品负责人')
        self.product_owner.profile.wechat_userid = 'wx_product_owner'
        self.product_owner.profile.save()

        self.task_assignee = User.objects.create(username='task_worker', first_name='任务执行人')

        self.product = Product.objects.create(
            name='测试品', creator=self.task_assignee, assignee=self.product_owner,
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='测试阶段', department=self.dept,
            assignee=self.stage_owner, order=1,
        )
        self.task = Task.objects.create(
            product_stage=self.stage, name='测试任务', assignee=self.task_assignee, order=1,
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_task_completed_notifies_stage_owner(self, mock_send):
        notify_upward(self.task, 'completed', actor=self.task_assignee)
        mock_send.assert_called_once()
        called_userid, called_content = mock_send.call_args[0]
        self.assertEqual(called_userid, 'wx_stage_owner')
        self.assertIn('阶段负责人', called_content)
        self.assertIn('测试任务', called_content)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    @patch('reminders.upward_notify.is_silenced', return_value=True)
    def test_weekend_silence_skips_notifications(self, mock_silenced, mock_send):
        """周六、周日不发任何状态变更通知。"""
        notify_upward(self.task, 'completed', actor=self.task_assignee)

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_completed_notifies_product_owner(self, mock_send):
        notify_upward(self.stage, 'completed', actor=self.stage_owner)
        mock_send.assert_called_once()
        called_userid, called_content = mock_send.call_args[0]
        self.assertEqual(called_userid, 'wx_product_owner')

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_skips_when_actor_is_upward_owner(self, mock_send):
        # 阶段负责人自己完成了任务，且阶段负责人和上级(品负责人)不是同一人时应正常通知；
        # 但若操作人恰好就是阶段负责人本人（= 上级），应跳过
        notify_upward(self.task, 'completed', actor=self.stage_owner)
        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_skips_when_no_upward_owner(self, mock_send):
        self.stage.assignee = None
        self.stage.save()
        notify_upward(self.task, 'completed', actor=self.task_assignee)
        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_skips_when_owner_has_no_wechat_userid(self, mock_send):
        self.stage_owner.profile.wechat_userid = ''
        self.stage_owner.profile.save()
        notify_upward(self.task, 'completed', actor=self.task_assignee)
        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', side_effect=Exception('网络错误'))
    def test_does_not_raise_when_send_fails(self, mock_send):
        try:
            notify_upward(self.task, 'completed', actor=self.task_assignee)
        except Exception:
            self.fail('notify_upward 不应向外抛出异常')

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_product_completed_notifies_all_related_users(self, mock_send):
        """项目完成通知发给管理员、项目/阶段/任务负责人和创建人，操作人本人也收。"""
        admin1 = User.objects.create(username='admin1', first_name='管理员一')
        admin1.profile.wechat_userid = 'wx_admin1'
        # UserProfile.is_admin 是基于 role 字段的只读 property（role == 'admin'）
        admin1.profile.role = 'admin'
        admin1.profile.save()

        self.task_assignee.profile.wechat_userid = 'wx_task_worker'
        self.task_assignee.profile.save()

        self.product.started_at = timezone.now() - timedelta(days=5)
        self.product.actual_end_date = timezone.now()
        self.product.save(update_fields=['started_at', 'actual_end_date'])

        notify_upward(self.product, 'completed', actor=self.product_owner)

        called = [c[0][0] for c in mock_send.call_args_list]
        self.assertEqual(
            set(called),
            {'wx_admin1', 'wx_product_owner', 'wx_stage_owner', 'wx_task_worker'},
        )
        contents = [c[0][1] for c in mock_send.call_args_list]
        for content in contents:
            self.assertTrue(content.startswith('您好，我是项目管理智能机器人。'))
            self.assertIn('恭喜测试品项目已顺利完成，用时5天。', content)
            self.assertIn('如需了解详情，可在“项目归档”页面查看。', content)

    def test_one_recipient_failure_does_not_block_others(self):
        """多个收件人场景下，其中一个发送失败（抛异常）不应影响其他收件人正常收到通知，
        也不应让 notify_upward 向外抛出异常。

        ⚠️ side_effect 必须接收 **kwargs：send_message_to_user 现在会带 corp= 调用，
        签名不匹配会抛 TypeError —— 那样**两个**收件人都「失败」，
        而本用例只断言两人都被调用过，就会在什么都没验证的情况下变绿。
        所以下面额外断言另一个收件人**真的发成功了**。
        """
        admin1 = User.objects.create(username='admin1', first_name='管理员一')
        admin1.profile.wechat_userid = 'wx_admin1'
        admin1.profile.role = 'admin'
        admin1.profile.save()

        admin2 = User.objects.create(username='admin2', first_name='管理员二')
        admin2.profile.wechat_userid = 'wx_admin2'
        admin2.profile.role = 'admin'
        admin2.profile.save()

        delivered = []

        def side_effect(userid, content, **kwargs):
            if userid == 'wx_admin1':
                raise Exception('网络错误')
            delivered.append(userid)
            return True

        with patch('reminders.wechat.send_wechat_message', side_effect=side_effect) as mock_send:
            try:
                notify_upward(self.product, 'completed', actor=self.product_owner)
            except Exception:
                self.fail('notify_upward 不应向外抛出异常')

            called_userids = [call.args[0] for call in mock_send.call_args_list]
            self.assertIn('wx_admin1', called_userids)
            self.assertIn('wx_admin2', called_userids)
            # 关键断言：失败的那个之外，其他人必须真的发出去了
            self.assertIn('wx_admin2', delivered)
            self.assertIn('wx_product_owner', delivered)
            self.assertIn('wx_stage_owner', delivered)
            self.assertNotIn('wx_admin1', delivered)


class StageOwnerOverdueAggregationTest(TestCase):
    """阶段负责人应收到自己负责阶段的超期提醒，且每人每天一条聚合消息。"""

    def setUp(self):
        self.dept = Department.objects.create(name='阶段负责人部门')
        self.creator = User.objects.create(username='sowner_creator', first_name='创建人')

        self.owner1 = User.objects.create(username='stage_owner1', first_name='阶段负责人甲')
        self.owner1.profile.wechat_userid = 'wx_stage_owner1'
        self.owner1.profile.save()

        self.owner2 = User.objects.create(username='stage_owner2', first_name='阶段负责人乙')
        self.owner2.profile.wechat_userid = 'wx_stage_owner2'
        self.owner2.profile.save()

        # 任务执行人不绑企微：本测试只关心阶段负责人汇总，不想混入任务级提醒
        self.executor = User.objects.create(username='sowner_executor', first_name='执行人')

        self.product = Product.objects.create(name='阶段负责人测试品', creator=self.creator)
        # 甲负责两个阶段，乙负责一个阶段
        self.stage_a = self._make_stage('包装设计', 1, self.owner1, task_count=2)
        self.stage_b = self._make_stage('营销策划', 2, self.owner1, task_count=1)
        self.stage_c = self._make_stage('产品生产', 3, self.owner2, task_count=3)

    def _make_stage(self, name, order, assignee, task_count):
        stage = ProductStage.objects.create(
            product=self.product, name=name, order=order,
            department=self.dept, assignee=assignee, status='in_progress',
        )
        for i in range(task_count):
            Task.objects.create(
                product_stage=stage, name=f'{name}任务{i + 1}', order=i + 1,
                assignee=self.executor,
                status='in_progress',
                started_at=timezone.now() - timedelta(days=5),
                expected_end_date=date.today() - timedelta(days=1),
                deadline=date.today() - timedelta(days=1),
            )
        return stage

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_each_stage_owner_gets_one_aggregate_message(self, mock_send):
        scan_and_remind()

        calls1 = [c for c in mock_send.call_args_list if c[0][0] == 'wx_stage_owner1']
        self.assertEqual(len(calls1), 1, '一个人负责多个阶段也只发一条')
        content1 = calls1[0][0][1]
        self.assertIn('您负责的 2 个阶段存在超期任务', content1)
        self.assertIn('1. 阶段负责人测试品', content1)
        self.assertIn(
            '超期阶段：包装设计（阶段负责人甲）、营销策划（阶段负责人甲）',
            content1,
        )
        # 具体到超期任务名
        self.assertIn('超期任务：包装设计任务1、包装设计任务2、营销策划任务1', content1)

        calls2 = [c for c in mock_send.call_args_list if c[0][0] == 'wx_stage_owner2']
        self.assertEqual(len(calls2), 1)
        content2 = calls2[0][0][1]
        self.assertIn('1. 阶段负责人测试品', content2)
        self.assertIn('超期阶段：产品生产（阶段负责人乙）', content2)
        self.assertIn(
            '超期任务：产品生产任务1、产品生产任务2、产品生产任务3', content2,
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_owner_without_wechat_is_skipped(self, mock_send):
        self.owner2.profile.wechat_userid = ''
        self.owner2.profile.save()

        scan_and_remind()

        called = [c[0][0] for c in mock_send.call_args_list]
        self.assertNotIn('wx_stage_owner2', called)
        self.assertIn('wx_stage_owner1', called)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_dual_role_owner_does_not_get_duplicate_messages(self, mock_send):
        """阶段负责人同时也是品总负责人时，只收品级那条，不重复发阶段级。"""
        self.product.assignee = self.owner1
        self.product.save()

        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_stage_owner1']
        self.assertEqual(len(calls), 1)
        content = calls[0][0][1]
        self.assertIn('您负责的 1 个项目存在超期任务', content)
        self.assertNotIn('您负责的 2 个阶段存在超期任务', content)


class PausedProductNotificationTest(TestCase):
    """项目暂停后不再发任何通知：任务提醒、阶段聚合、品聚合、状态变更通知全部跳过。"""

    def setUp(self):
        self.dept = Department.objects.create(name='暂停通知部')
        self.stage_owner = User.objects.create_user(
            username='paused-stage-owner', password='pass', first_name='阶段负责人',
        )
        self.stage_owner.profile.department = self.dept
        self.stage_owner.profile.wechat_userid = 'wx_stage_owner'
        self.stage_owner.profile.save()

        self.owner = User.objects.create_user(
            username='paused-product-owner', password='pass', first_name='品负责人',
        )
        self.owner.profile.wechat_userid = 'wx_product_owner'
        self.owner.profile.save()

        self.admin = User.objects.create_user(
            username='paused-admin', password='pass', first_name='管理员',
        )
        self.admin.profile.role = 'admin'
        self.admin.profile.wechat_userid = 'wx_admin'
        self.admin.profile.save()

        self.product = Product.objects.create(
            name='暂停通知品', creator=self.admin, assignee=self.owner,
            status='paused',
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='阶段1', order=1, department=self.dept,
            status='in_progress', assignee=self.stage_owner,
            started_at=timezone.now() - timedelta(days=10),
        )
        self.task = Task.objects.create(
            product_stage=self.stage, name='任务A', order=1, status='in_progress',
            assignee=self.stage_owner,
            started_at=timezone.now() - timedelta(days=5),
            expected_end_date=date.today() - timedelta(days=1),
        )

    @patch('reminders.wechat.send_wechat_message')
    def test_scan_sends_nothing_for_paused_product(self, mock_send):
        mock_send.return_value = True

        scan_and_remind()

        mock_send.assert_not_called()
        self.assertFalse(ReminderLog.objects.exists())
        self.assertFalse(UpwardNotifyLog.objects.exists())

    @patch('reminders.wechat.send_wechat_message')
    def test_notify_upward_skips_paused_product(self, mock_send):
        mock_send.return_value = True

        notify_upward(self.task, 'overdue')
        notify_upward(self.stage, 'completed')
        notify_upward(self.product, 'completed')

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message')
    def test_scan_sends_again_after_resume(self, mock_send):
        mock_send.return_value = True
        self.product.resume()

        scan_and_remind()

        mock_send.assert_called()
        self.assertTrue(ReminderLog.objects.filter(task=self.task).exists())


class DueBeforeReminderTest(TestCase):
    """项目/阶段/子任务到期前三天（D-3 ~ D-1）提醒，按层级向上两级。"""

    def setUp(self):
        self.dept = Department.objects.create(name='到期提醒部')
        self.creator = User.objects.create_user(username='due_creator', password='pass')

        self.admin = User.objects.create_user(username='due_admin', password='pass')
        self.admin.profile.role = 'admin'
        self.admin.profile.wechat_userid = 'wx_due_admin'
        self.admin.profile.save()

        self.product_owner = User.objects.create_user(
            username='due_po', password='pass', first_name='品负责人',
        )
        self.product_owner.profile.wechat_userid = 'wx_due_po'
        self.product_owner.profile.save()

        self.stage_owner = User.objects.create_user(
            username='due_so', password='pass', first_name='阶段负责人',
        )
        self.stage_owner.profile.wechat_userid = 'wx_due_so'
        self.stage_owner.profile.save()

        self.task_assignee = User.objects.create_user(
            username='due_ta', password='pass', first_name='任务执行人',
        )
        self.task_assignee.profile.wechat_userid = 'wx_due_ta'
        self.task_assignee.profile.save()

        self.today = timezone.localtime(timezone.now()).date()
        self.product = Product.objects.create(
            name='到期测试品', creator=self.creator, assignee=self.product_owner,
            status='active', expected_end_date=self.today + timedelta(days=30),
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='到期测试阶段', department=self.dept,
            assignee=self.stage_owner, order=1, status='in_progress',
            expected_end_date=self.today + timedelta(days=30),
        )
        self.task = Task.objects.create(
            product_stage=self.stage, name='到期测试任务',
            assignee=self.task_assignee, order=1, status='in_progress',
            started_at=timezone.now() - timedelta(days=1),
            expected_end_date=self.today + timedelta(days=30),
            deadline=self.today + timedelta(days=30),
        )

    def _set_task_due_in(self, days, status='in_progress'):
        self.task.expected_end_date = self.today + timedelta(days=days)
        self.task.deadline = self.task.expected_end_date
        self.task.status = status
        self.task.save()

    def _set_stage_due_in(self, days, status='in_progress'):
        self.stage.expected_end_date = self.today + timedelta(days=days)
        self.stage.status = status
        self.stage.save()

    def _set_product_due_in(self, days, status='active'):
        self.product.expected_end_date = self.today + timedelta(days=days)
        self.product.status = status
        self.product.save()

    @staticmethod
    def _contents_to(mock_send, userid):
        return [c[0][1] for c in mock_send.call_args_list if c[0][0] == userid]

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_task_due_in_three_days_notifies_executor_stage_and_product(self, mock_send):
        self._set_task_due_in(3)

        scan_and_remind()

        for userid in ('wx_due_ta', 'wx_due_so', 'wx_due_po'):
            contents = self._contents_to(mock_send, userid)
            self.assertEqual(len(contents), 1, f'{userid} 应收到 1 条子任务到期提醒')
            self.assertIn('到期测试任务', contents[0])
            self.assertIn('距离截止还有 3 天', contents[0])
        # 管理员不是子任务的向上两级，不抄送
        self.assertEqual(self._contents_to(mock_send, 'wx_due_admin'), [])
        self.assertTrue(
            ReminderLog.objects.filter(task=self.task, reminder_type='upcoming').exists()
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_task_due_in_one_day_still_notifies(self, mock_send):
        self._set_task_due_in(1)
        scan_and_remind()
        self.assertEqual(len(self._contents_to(mock_send, 'wx_due_ta')), 1)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_task_due_in_four_days_sends_nothing(self, mock_send):
        self._set_task_due_in(4)
        scan_and_remind()
        self.assertEqual(mock_send.call_args_list, [])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_completed_task_gets_no_due_reminder(self, mock_send):
        self._set_task_due_in(3, status='completed')
        scan_and_remind()
        self.assertEqual(mock_send.call_args_list, [])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_due_notifies_stage_and_product_owners(self, mock_send):
        self._set_stage_due_in(2)

        scan_and_remind()

        for userid in ('wx_due_so', 'wx_due_po'):
            contents = self._contents_to(mock_send, userid)
            self.assertEqual(len(contents), 1, f'{userid} 应收到 1 条阶段到期提醒')
            self.assertIn('到期测试阶段', contents[0])
            self.assertIn('距离截止还有 2 天', contents[0])
        self.assertEqual(self._contents_to(mock_send, 'wx_due_ta'), [])
        # 提前预警不抄送管理员
        self.assertEqual(self._contents_to(mock_send, 'wx_due_admin'), [])
        self.assertTrue(UpwardNotifyLog.objects.filter(
            content_type_label='stage', object_id=self.stage.pk,
            event_type='upcoming', sent_date=self.today,
        ).exists())

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_completed_stage_gets_no_due_reminder(self, mock_send):
        self._set_stage_due_in(2, status='completed')
        scan_and_remind()
        self.assertEqual(mock_send.call_args_list, [])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_product_due_notifies_owner_only(self, mock_send):
        self._set_product_due_in(1)

        scan_and_remind()

        for userid in ('wx_due_po',):
            contents = self._contents_to(mock_send, userid)
            self.assertEqual(len(contents), 1, f'{userid} 应收到 1 条项目到期提醒')
            self.assertIn('到期测试品', contents[0])
            self.assertIn('距离截止还有 1 天', contents[0])
        self.assertEqual(self._contents_to(mock_send, 'wx_due_so'), [])
        self.assertEqual(self._contents_to(mock_send, 'wx_due_ta'), [])
        # 提前预警不抄送管理员
        self.assertEqual(self._contents_to(mock_send, 'wx_due_admin'), [])
        self.assertTrue(UpwardNotifyLog.objects.filter(
            content_type_label='product', object_id=self.product.pk,
            event_type='upcoming', sent_date=self.today,
        ).exists())

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_paused_product_gets_no_due_reminder(self, mock_send):
        self._set_task_due_in(2)
        self._set_stage_due_in(2)
        self._set_product_due_in(2, status='paused')

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_same_person_gets_one_merged_message(self, mock_send):
        """同一个人当天有多条即将到期提醒时，合并成一条；重复扫描也不重发。"""
        self._set_task_due_in(2)
        self._set_stage_due_in(2)
        self._set_product_due_in(2)

        scan_and_remind()
        scan_and_remind()

        self.assertEqual(len(self._contents_to(mock_send, 'wx_due_ta')), 1)

        stage_owner_msgs = self._contents_to(mock_send, 'wx_due_so')
        self.assertEqual(len(stage_owner_msgs), 1)
        self.assertIn('以下 2 项即将到期', stage_owner_msgs[0])
        self.assertIn('“到期测试任务”子任务', stage_owner_msgs[0])
        self.assertIn('到期测试品：到期测试阶段预计', stage_owner_msgs[0])

        product_owner_msgs = self._contents_to(mock_send, 'wx_due_po')
        self.assertEqual(len(product_owner_msgs), 1)
        self.assertIn('以下 3 项即将到期', product_owner_msgs[0])
        for expected in (
            '“到期测试任务”子任务', '到期测试品：到期测试阶段预计', '“到期测试品”项目',
        ):
            self.assertIn(expected, product_owner_msgs[0])

        # 管理员/领导层不再收提前预警
        self.assertEqual(self._contents_to(mock_send, 'wx_due_admin'), [])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_blocked_task_gets_no_due_reminder(self, mock_send):
        """前置任务未完成时任务还不能开始，即使有到期日期也不催。"""
        blocker = Task.objects.create(
            product_stage=self.stage, name='尚未完成的前置任务', order=2,
            status='in_progress', assignee=self.task_assignee,
            started_at=timezone.now() - timedelta(days=1),
            expected_end_date=self.today + timedelta(days=30),
        )
        self.task.depends_on.set([blocker])
        self._set_task_due_in(2)

        scan_and_remind()

        mock_send.assert_not_called()
        self.assertFalse(
            ReminderLog.objects.filter(task=self.task, reminder_type='upcoming').exists()
        )


class IncompleteTaskReminderTest(TestCase):
    """子任务缺执行人/开始时间/结束时间时，每天提醒阶段负责人，补齐即停。"""

    def setUp(self):
        self.dept = Department.objects.create(name='信息补全部')
        self.creator = User.objects.create_user(username='inc_creator', password='pass')

        self.product_owner = User.objects.create_user(
            username='inc_po', password='pass', first_name='品负责人',
        )
        self.product_owner.profile.wechat_userid = 'wx_inc_po'
        self.product_owner.profile.save()

        self.stage_owner = User.objects.create_user(
            username='inc_so', password='pass', first_name='阶段负责人',
        )
        self.stage_owner.profile.wechat_userid = 'wx_inc_so'
        self.stage_owner.profile.save()

        self.executor = User.objects.create_user(
            username='inc_exec', password='pass', first_name='执行人',
        )
        self.executor.profile.wechat_userid = 'wx_inc_exec'
        self.executor.profile.save()

        self.today = timezone.localtime(timezone.now()).date()
        self.product = Product.objects.create(
            name='信息补全测试品', creator=self.creator, assignee=self.product_owner,
            status='active', expected_end_date=self.today + timedelta(days=30),
        )
        self.stage = ProductStage.objects.create(
            product=self.product, name='包装设计', department=self.dept,
            assignee=self.stage_owner, order=1, status='in_progress',
            started_at=timezone.now() - timedelta(days=1),
            expected_end_date=self.today + timedelta(days=30),
        )
        self.task = Task.objects.create(
            product_stage=self.stage, name='彩盒设计', assignee=self.executor,
            order=1, status='in_progress',
            started_at=timezone.now() - timedelta(days=1),
            expected_end_date=self.today + timedelta(days=30),
            deadline=self.today + timedelta(days=30),
        )

    @staticmethod
    def _contents_to(mock_send, userid):
        return [c[0][1] for c in mock_send.call_args_list if c[0][0] == userid]

    def _clear(self, **fields):
        for field, value in fields.items():
            setattr(self.task, field, value)
        self.task.save()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_missing_all_required_fields_notifies_stage_owner(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None)

        scan_and_remind()

        contents = self._contents_to(mock_send, 'wx_inc_so')
        self.assertEqual(len(contents), 1)
        self.assertIn('“信息补全测试品”·“包装设计”·“彩盒设计”', contents[0])
        self.assertIn('缺执行人、开始时间、结束时间', contents[0])
        # 只提醒阶段负责人，不打扰品负责人/执行人
        self.assertEqual(self._contents_to(mock_send, 'wx_inc_po'), [])
        self.assertEqual(self._contents_to(mock_send, 'wx_inc_exec'), [])
        self.assertTrue(UpwardNotifyLog.objects.filter(
            content_type_label='stage', object_id=self.stage.pk,
            event_type='incomplete', sent_date=self.today,
        ).exists())

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_only_missing_fields_are_listed(self, mock_send):
        self._clear(expected_end_date=None)
        # 执行人和开始时间都有，只缺结束时间
        scan_and_remind()

        content = self._contents_to(mock_send, 'wx_inc_so')[0]
        self.assertIn('缺结束时间', content)
        self.assertNotIn('执行人', content)
        self.assertNotIn('开始时间', content)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_all_required_fields_filled_sends_nothing(self, mock_send):
        scan_and_remind()
        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_initiation_stage_sends_no_incomplete_reminder(self, mock_send):
        """立项阶段不再强制要求执行人/起止时间，缺字段也不催阶段负责人。"""
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        self.stage.name = '立项'
        self.stage.save(update_fields=['name'])

        scan_and_remind()

        mock_send.assert_not_called()
        self.assertFalse(UpwardNotifyLog.objects.filter(
            content_type_label='stage', object_id=self.stage.pk,
            event_type='incomplete', sent_date=self.today,
        ).exists())

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_completed_task_sends_no_incomplete_reminder(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None,
                    status='completed')

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_not_started_yet_sends_no_incomplete_reminder(self, mock_send):
        """阶段开始时间还没到：先别催阶段负责人填执行人/起止时间。"""
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        self.stage.started_at = timezone.now() + timedelta(days=3)
        self.stage.save(update_fields=['started_at'])

        scan_and_remind()

        mock_send.assert_not_called()
        self.assertFalse(UpwardNotifyLog.objects.filter(
            content_type_label='stage', object_id=self.stage.pk,
            event_type='incomplete', sent_date=self.today,
        ).exists())

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_without_start_time_sends_no_incomplete_reminder(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        self.stage.started_at = None
        self.stage.save(update_fields=['started_at'])

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_pending_stage_sends_no_incomplete_reminder(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        self.stage.status = 'pending'
        self.stage.save()

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_paused_product_sends_no_incomplete_reminder(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        self.product.status = 'paused'
        self.product.save()

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_multiple_incomplete_tasks_are_aggregated(self, mock_send):
        self._clear(assignee=None, started_at=None, expected_end_date=None)
        Task.objects.create(
            product_stage=self.stage, name='刀模确认', order=2,
            status='in_progress',
        )

        scan_and_remind()

        contents = self._contents_to(mock_send, 'wx_inc_so')
        self.assertEqual(len(contents), 1)
        self.assertIn('有 2 个子任务必填信息未填写', contents[0])
        self.assertIn('“彩盒设计”', contents[0])
        self.assertIn('“刀模确认”', contents[0])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_stage_owner_without_wechat_is_skipped(self, mock_send):
        self.stage_owner.profile.wechat_userid = ''
        self.stage_owner.profile.save()
        self._clear(assignee=None, started_at=None, expected_end_date=None)

        scan_and_remind()

        mock_send.assert_not_called()

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_blocked_task_does_not_trigger_missing_field_reminder(self, mock_send):
        """前置任务没完成时开始时间本来就不该填，不能天天催阶段负责人。"""
        blocker = Task.objects.create(
            product_stage=self.stage, name='尚未完成的前置任务', order=2,
            status='in_progress', assignee=self.executor,
            started_at=timezone.now() - timedelta(days=1),
            expected_end_date=self.today + timedelta(days=30),
        )
        self.task.depends_on.set([blocker])
        self.task.started_at = None
        self.task.save(update_fields=['started_at'])

        scan_and_remind()

        mock_send.assert_not_called()


class LiangZiAngAllOverdueRolesTest(TestCase):
    """同一个人兼任多个角色时，每个角色的超期提醒都要收到。

    梁子昂同时是：管理员、品A的总负责人、品B的阶段负责人、品A两件任务的执行人。
    一次扫描后，他应按角色收到 4 条消息：

      1. 执行人：名下 2 件超期任务合并成一条（不再一件一条）
      2. 阶段负责人：品B「设计」阶段的超期汇总
      3. 项目负责人：品A「策划」阶段的超期汇总
      4. 管理员：所有超期品的汇总

    注意角色之间的去重规则：同一个人既是某阶段的负责人、又是该品的总负责人时，
    只发品级那一条（见 StageOwnerOverdueAggregationTest），本用例把两个角色
    放在不同的品上，才能分别验证两种消息的措辞。
    """

    def setUp(self):
        self.dept = Department.objects.create(name='多角色超期测试部')
        self.today = timezone.localtime(timezone.now()).date()
        yesterday = self.today - timedelta(days=1)

        self.liang = User.objects.create_user(
            username='liang_ziang', password='pass', first_name='梁子昂',
        )
        self.liang.profile.department = self.dept
        self.liang.profile.wechat_userid = 'wx_liang_ziang'
        self.liang.profile.role = 'admin'
        self.liang.profile.save()

        # 这几个同事都不绑企微：本测试只关心梁子昂收到的消息，别把断言搅乱
        self.planner = User.objects.create_user(
            username='role_planner', password='pass', first_name='策划同事',
        )
        self.designer = User.objects.create_user(
            username='role_designer', password='pass', first_name='设计同事',
        )
        self.producer = User.objects.create_user(
            username='role_producer', password='pass', first_name='产品同事',
        )

        # 品A：梁子昂是总负责人；阶段负责人是策划同事
        self.product_a = Product.objects.create(
            name='角色测试品A', creator=self.liang, assignee=self.liang,
            status='active', expected_end_date=self.today + timedelta(days=60),
        )
        self.stage_a = ProductStage.objects.create(
            product=self.product_a, name='策划', department=self.dept,
            assignee=self.planner, order=1, status='in_progress',
            started_at=timezone.now() - timedelta(days=10),
            expected_end_date=self.today + timedelta(days=30),
        )
        # 执行人视角：梁子昂名下两件超期任务，应合并成一条提醒
        self.task_of_liang = Task.objects.create(
            product_stage=self.stage_a, name='执行人视角任务',
            assignee=self.liang, order=1, status='overdue',
            started_at=timezone.now() - timedelta(days=5),
            expected_end_date=yesterday, deadline=yesterday,
        )
        self.task_of_liang_2 = Task.objects.create(
            product_stage=self.stage_a, name='执行人视角任务2',
            assignee=self.liang, order=2, status='overdue',
            started_at=timezone.now() - timedelta(days=5),
            expected_end_date=yesterday, deadline=yesterday,
        )
        # 撑起品级/管理员汇总用的另一件超期任务
        Task.objects.create(
            product_stage=self.stage_a, name='策划任务1',
            assignee=self.planner, order=3, status='overdue',
            started_at=timezone.now() - timedelta(days=5),
            expected_end_date=yesterday, deadline=yesterday,
        )

        # 品B：梁子昂是阶段负责人，总负责人是产品同事
        self.product_b = Product.objects.create(
            name='角色测试品B', creator=self.liang, assignee=self.producer,
            status='active', expected_end_date=self.today + timedelta(days=60),
        )
        self.stage_b = ProductStage.objects.create(
            product=self.product_b, name='设计', department=self.dept,
            assignee=self.liang, order=1, status='in_progress',
            started_at=timezone.now() - timedelta(days=10),
            expected_end_date=self.today + timedelta(days=30),
        )
        Task.objects.create(
            product_stage=self.stage_b, name='设计任务1',
            assignee=self.designer, order=1, status='overdue',
            started_at=timezone.now() - timedelta(days=5),
            expected_end_date=yesterday, deadline=yesterday,
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_liangziang_receives_one_message_per_role(self, mock_send):
        scan_and_remind()

        contents = [
            c[0][1] for c in mock_send.call_args_list
            if c[0][0] == 'wx_liang_ziang'
        ]
        self.assertEqual(len(contents), 4, f'四个角色应各一条，实际：{contents}')

        # 1) 执行人：名下 2 件超期任务合并成一条
        executor = [m for m in contents if '您有 2 个事项已超期' in m]
        self.assertEqual(len(executor), 1, contents)
        self.assertIn(
            '1. “角色测试品A”·“策划”·“执行人视角任务”', executor[0],
        )
        self.assertIn(
            '2. “角色测试品A”·“策划”·“执行人视角任务2”', executor[0],
        )
        self.assertIn('预计', executor[0])
        self.assertIn('已超期 1 天', executor[0])

        # 2) 阶段负责人：品B 的超期阶段汇总
        stage_owner = [m for m in contents if '您负责的 1 个阶段存在超期任务' in m]
        self.assertEqual(len(stage_owner), 1, contents)
        self.assertIn('1. 角色测试品B', stage_owner[0])
        self.assertIn('超期阶段：设计（梁子昂）', stage_owner[0])
        self.assertIn('超期任务：设计任务1', stage_owner[0])

        # 3) 项目负责人：品A 的超期阶段汇总（含具体超期任务名）
        product_owner = [m for m in contents if '您负责的 1 个项目存在超期任务' in m]
        self.assertEqual(len(product_owner), 1, contents)
        self.assertIn('1. 角色测试品A', product_owner[0])
        self.assertIn('超期阶段：策划（策划同事）', product_owner[0])
        self.assertIn(
            '超期任务：执行人视角任务、执行人视角任务2、策划任务1',
            product_owner[0],
        )

        # 4) 管理员：所有超期品汇总
        admin = [m for m in contents if '您有 2 个项目存在超期任务' in m]
        self.assertEqual(len(admin), 1, contents)
        self.assertIn('超期阶段：策划（策划同事）', admin[0])
        self.assertIn('超期阶段：设计（梁子昂）', admin[0])
        self.assertIn(
            '超期任务：执行人视角任务、执行人视角任务2、策划任务1', admin[0],
        )
        self.assertIn('超期任务：设计任务1', admin[0])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_second_scan_same_day_sends_nothing_new_to_liangziang(self, mock_send):
        """同一天再扫一遍，各角色的聚合都不重复发。"""
        scan_and_remind()
        mock_send.reset_mock()
        scan_and_remind()

        contents = [
            c[0][1] for c in mock_send.call_args_list
            if c[0][0] == 'wx_liang_ziang'
        ]
        self.assertEqual(contents, [])


class ExecutorOverdueAggregationTest(TestCase):
    """执行人名下多件超期任务时，每人每天一条合并提醒，不再一件一条。"""

    def setUp(self):
        self.dept = Department.objects.create(name='执行人聚合部')
        self.today = timezone.localtime(timezone.now()).date()
        yesterday = self.today - timedelta(days=1)

        self.executor = User.objects.create_user(
            username='exec_agg', password='pass', first_name='聚合执行人',
        )
        self.executor.profile.department = self.dept
        self.executor.profile.wechat_userid = 'wx_exec_agg'
        self.executor.profile.save()

        self.products = []
        self.tasks = []
        for idx in (1, 2):
            product = Product.objects.create(
                name=f'执行人聚合品{idx}', creator=self.executor, status='active',
            )
            stage = ProductStage.objects.create(
                product=product, name=f'阶段{idx}', department=self.dept,
                order=1, status='in_progress',
                started_at=timezone.now() - timedelta(days=10),
            )
            task = Task.objects.create(
                product_stage=stage, name=f'超期任务{idx}',
                assignee=self.executor, order=1, status='overdue',
                started_at=timezone.now() - timedelta(days=5),
                expected_end_date=yesterday, deadline=yesterday,
            )
            self.products.append(product)
            self.tasks.append(task)

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_multiple_overdue_tasks_send_one_message(self, mock_send):
        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_exec_agg']
        self.assertEqual(len(calls), 1, '两件超期任务应合并成一条')

        content = calls[0][0][1]
        self.assertIn('您有 2 个事项已超期，请尽快处理：', content)
        self.assertIn('1. “执行人聚合品1”·“阶段1”·“超期任务1”', content)
        self.assertIn('2. “执行人聚合品2”·“阶段2”·“超期任务2”', content)
        self.assertIn('已超期 1 天', content)

        # 任务级去重记录仍逐件写，第二天/当天重扫不会重复发
        self.assertEqual(
            ReminderLog.objects.filter(
                task__in=self.tasks, reminder_type='overdue',
            ).count(),
            2,
        )

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_second_scan_same_day_sends_nothing_new(self, mock_send):
        scan_and_remind()
        mock_send.reset_mock()
        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_exec_agg']
        self.assertEqual(calls, [])

    @patch('reminders.wechat.send_wechat_message', return_value=True)
    def test_single_overdue_task_keeps_original_wording(self, mock_send):
        """只有一件超期任务时不套用合并措辞，保持原来的单条提醒。"""
        self.tasks[1].delete()

        scan_and_remind()

        calls = [c for c in mock_send.call_args_list if c[0][0] == 'wx_exec_agg']
        self.assertEqual(len(calls), 1)
        content = calls[0][0][1]
        self.assertIn(
            '您负责的“执行人聚合品1”项目，在“阶段1”阶段的“超期任务1”事项',
            content,
        )
        self.assertIn('但已超期 1 天，请尽快处理！', content)
        self.assertNotIn('事项已超期', content)


class WeekendSilenceTest(TestCase):
    """周六、周日不发送任何定时通知。"""

    def test_is_weekend(self):
        from datetime import datetime
        saturday = timezone.make_aware(datetime(2026, 11, 21, 9, 30))
        sunday = timezone.make_aware(datetime(2026, 11, 22, 9, 30))
        monday = timezone.make_aware(datetime(2026, 11, 23, 9, 30))

        self.assertTrue(is_weekend(saturday))
        self.assertTrue(is_weekend(sunday))
        self.assertFalse(is_weekend(monday))

    @patch('reminders.management.commands.scan_reminders.scan_and_remind')
    @patch('reminders.management.commands.scan_reminders.is_silenced', return_value=True)
    def test_command_skips_weekend(self, mock_silenced, mock_scan):
        call_command('scan_reminders', mode='other')

        mock_scan.assert_not_called()

    @patch('reminders.management.commands.scan_reminders.scan_and_remind', return_value=0)
    @patch('reminders.management.commands.scan_reminders.is_silenced', return_value=True)
    def test_force_runs_on_weekend(self, mock_silenced, mock_scan):
        call_command('scan_reminders', mode='other', force=True)

        mock_scan.assert_called_once_with(mode='other')

    @override_settings(NOTIFY_SILENCE_WEEKEND=True)
    @patch('reminders.weekend.is_weekend', return_value=True)
    def test_is_silenced_respects_setting(self, mock_weekend):
        self.assertTrue(is_silenced())

    @override_settings(NOTIFY_SILENCE_WEEKEND=False)
    @patch('reminders.weekend.is_weekend', return_value=True)
    def test_is_silenced_off_in_tests(self, mock_weekend):
        self.assertFalse(is_silenced())
