"""chat 模块限流 / 工具类

- AnonAskThrottle：匿名问答专用的 IP 限流（scope=anon_ask）
"""
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle


class AnonAskThrottle(AnonRateThrottle):
    """匿名用户问答接口限流（scope='anon_ask'，默认 30 次/分钟）"""
    scope = 'anon_ask'
    rate = '30/min'


class UserAskThrottle(UserRateThrottle):
    """登录用户问答接口限流（scope='user_ask'，默认 120 次/分钟）"""
    scope = 'user_ask'
    rate = '120/min'
