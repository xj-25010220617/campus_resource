"""U-6 改密/重置密码/禁用账号后旧 JWT 立即失效的回归测试。"""
from unittest.mock import patch

from django.core.cache import cache
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient

from .models import College, User

LOCMEM_CACHE = {
    'default': {
        'BACKEND': 'django.core.cache.backends.locmem.LocMemCache',
        'LOCATION': 'jwt-version-tests',
    }
}


@override_settings(CACHES=LOCMEM_CACHE)
class JwtVersionTests(TestCase):
    def setUp(self):
        cache.clear()
        # SQLite 测试库没有 MySQL 手工审计表，登录/操作日志打桩，避免事务被缺表污染
        for target in (
            'apps.accounts.views.write_login_log',
            'apps.admin_panel.views.write_operation_log',
        ):
            p = patch(target)
            p.start()
            self.addCleanup(p.stop)
        self.college = College.objects.create(name='计算机学院', code='CS')
        self.user = User.objects.create_user(
            username='u1', password='OldPass123!x', role='user', college=self.college,
        )
        self.super_admin = User.objects.create_user(
            username='root', password='RootPass123!x', role='super_admin',
        )

    def _login(self, username, password):
        client = APIClient()
        resp = client.post(
            '/api/auth/login/',
            {'username': username, 'password': password},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        return resp.data['access'], resp.data['refresh']

    def _me(self, access):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        return client.get('/api/auth/me/')

    def _refresh(self, refresh):
        return APIClient().post('/api/auth/refresh/', {'refresh': refresh}, format='json')

    def test_change_password_invalidates_old_tokens(self):
        access, refresh = self._login('u1', 'OldPass123!x')
        self.assertEqual(self._me(access).status_code, status.HTTP_200_OK)

        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        resp = client.post(
            '/api/auth/change-password/',
            {'old_password': 'OldPass123!x', 'new_password': 'Zx9!qWeR2#Ty'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

        self.assertEqual(self._me(access).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._refresh(refresh).status_code, status.HTTP_401_UNAUTHORIZED)

        new_access, new_refresh = self._login('u1', 'Zx9!qWeR2#Ty')
        self.assertEqual(self._me(new_access).status_code, status.HTTP_200_OK)
        self.assertNotEqual(new_refresh, refresh)

    def test_admin_reset_password_invalidates_old_tokens(self):
        access, refresh = self._login('u1', 'OldPass123!x')

        admin_client = APIClient()
        admin_client.force_authenticate(self.super_admin)
        resp = admin_client.post(
            f'/api/admin/users/{self.user.id}/reset_password/',
            {'new_password': 'Zx9!qWeR2#Ty', 'password_confirm': 'Zx9!qWeR2#Ty'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)

        self.assertEqual(self._me(access).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._refresh(refresh).status_code, status.HTTP_401_UNAUTHORIZED)

    def test_deactivate_user_invalidates_old_tokens(self):
        access, refresh = self._login('u1', 'OldPass123!x')

        admin_client = APIClient()
        admin_client.force_authenticate(self.super_admin)
        resp = admin_client.patch(
            f'/api/admin/users/{self.user.id}/',
            {'is_active': False},
            format='json',
        )
        self.assertIn(resp.status_code, (status.HTTP_200_OK, status.HTTP_204_NO_CONTENT), resp.data)

        self.user.refresh_from_db()
        self.assertFalse(self.user.is_active)
        self.assertEqual(self._me(access).status_code, status.HTTP_401_UNAUTHORIZED)
        self.assertEqual(self._refresh(refresh).status_code, status.HTTP_401_UNAUTHORIZED)
