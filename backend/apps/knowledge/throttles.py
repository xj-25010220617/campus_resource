"""上传相关接口限流（scope='upload'，限流配额见 settings.DEFAULT_THROTTLE_RATES）。"""
from rest_framework.throttling import ScopedRateThrottle


class UploadRateThrottle(ScopedRateThrottle):
    scope = 'upload'


class UploadThrottleMixin:
    """为上传入口挂载 upload scope 限流；每个请求按用户（匿名按 IP）计数。"""

    def get_throttles(self):
        return [UploadRateThrottle()]
