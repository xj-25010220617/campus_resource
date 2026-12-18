"""基于密码哈希声明的 JWT 刷新校验。

SimpleJWT 的 CHECK_REVOKE_TOKEN 会在签发 refresh/access token 时写入
hash_password = MD5(当前 user.password) 声明，并在认证时与数据库当前
password 比对。因此改密/重置密码后旧 Token 自动失效，无需新增数据库字段。
默认的 TokenRefreshSerializer 不校验用户和该声明，这里补上刷新前校验。
"""
from django.contrib.auth import get_user_model
from django.utils.translation import gettext_lazy as _
from rest_framework_simplejwt.exceptions import InvalidToken
from rest_framework_simplejwt.serializers import TokenRefreshSerializer
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.utils import get_md5_hash_password


class VersionedTokenRefreshSerializer(TokenRefreshSerializer):
    """刷新前校验用户状态与密码哈希声明；不匹配直接 401。"""

    def validate(self, attrs):
        refresh = self.token_class(attrs['refresh'])
        user_id = refresh.payload.get(api_settings.USER_ID_CLAIM)
        User = get_user_model()
        user = (
            User.objects.filter(**{api_settings.USER_ID_FIELD: user_id}).first()
            if user_id is not None else None
        )
        if user is None or not user.is_active:
            raise InvalidToken(_('用户不存在或已禁用'))
        token_hash = refresh.payload.get(api_settings.REVOKE_TOKEN_CLAIM)
        if token_hash != get_md5_hash_password(user.password):
            raise InvalidToken(_('密码已变更，请重新登录'))
        return super().validate(attrs)
