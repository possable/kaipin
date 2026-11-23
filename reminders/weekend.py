"""周末静默策略：周六、周日不发送任何企微通知。

判断用项目时区（settings.TIME_ZONE），不是服务器时区 —— 服务器时钟曾经
被带偏过（见 memory: kaipin-server-clock-skew）。
"""
from django.conf import settings
from django.utils import timezone


def is_weekend(now=None):
    """按项目时区判断给定时间（默认现在）是不是周六/周日。"""
    return timezone.localdate(now).weekday() >= 5


def is_silenced(now=None):
    """当前是否处于「周末不发通知」的静默期。

    测试命令下 settings.NOTIFY_SILENCE_WEEKEND 为 False：否则周六日
    跑测试会因为「应该发通知」的断言全部落空而误报。
    """
    if not getattr(settings, 'NOTIFY_SILENCE_WEEKEND', True):
        return False
    return is_weekend(now)
