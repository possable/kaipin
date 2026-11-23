"""每日提醒扫描，由 systemd timer 触发（见 deploy/kaipin-remind.timer）。

以前这个扫描是挂在 reminders/apps.py 里用进程内 APScheduler 跑的，
但那个启动守卫（RUN_MAIN/WERKZEUG_RUN_MAIN）只有 runserver 会满足，
gunicorn 不设这两个变量，所以生产环境从来没执行过。
现在改成外部 timer + management command，天然单次执行，
也不会像进程内调度器那样在 3 个 gunicorn worker 里各跑一遍。
"""
from django.core.management.base import BaseCommand

from reminders.scheduler import scan_and_remind
from reminders.weekend import is_silenced


class Command(BaseCommand):
    help = '扫描进行中项目的任务，发送临近/超期提醒并做阶段、品的超期聚合通知'

    def add_arguments(self, parser):
        parser.add_argument(
            '--mode', choices=['all', 'advance', 'other'], default='all',
            help=(
                'all=全部提醒（默认，手动执行用）；'
                'advance=只发到期前提醒（工作日 14:30）；'
                'other=只发超期/信息缺失等其余提醒（工作日 09:30）'
            ),
        )
        parser.add_argument(
            '--force', action='store_true',
            help='周末也执行（默认周六、周日不发送任何通知）',
        )

    def handle(self, *args, **options):
        # 周末整体静默：不写 ReminderLog / UpwardNotifyLog，周一还会照常提醒，
        # 不会出现「周末算发过了、周一就不发了」的情况。
        if is_silenced() and not options['force']:
            self.stdout.write('今天是周末，不发送通知，跳过本次提醒扫描。')
            return

        sent = scan_and_remind(mode=options['mode'])
        self.stdout.write(self.style.SUCCESS(
            f'提醒扫描完成（{options["mode"]}），发送 {sent} 条任务提醒'
        ))
