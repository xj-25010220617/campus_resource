"""U-7 FAQ 生成日志权限回归测试：仅 super_admin 可见。"""
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import College, User
from apps.classify.models import Department

from .models import FAQGenerationLog


class FAQGenerationLogPermissionTests(TestCase):
    def setUp(self):
        self.college = College.objects.create(name='计算机学院', code='CS')
        self.dept = Department.objects.create(name='教学管理部')
        self.log = FAQGenerationLog.objects.create(
            status='failed',
            error_message='Traceback: internal error',
        )
        self.super_admin = User.objects.create_user(
            username='root', password='pass12345', role='super_admin',
        )
        self.college_admin = User.objects.create_user(
            username='ca', password='pass12345', role='college_admin', college=self.college,
        )
        self.dept_admin = User.objects.create_user(
            username='da', password='pass12345', role='dept_admin', department=self.dept,
        )
        self.legacy_admin = User.objects.create_user(
            username='admin', password='pass12345', role='admin', college=self.college,
        )

    def _get(self, user, url):
        client = APIClient()
        client.force_authenticate(user)
        return client.get(url)

    def test_non_super_admins_forbidden(self):
        for user in (self.college_admin, self.dept_admin, self.legacy_admin):
            list_resp = self._get(user, '/api/faq/generation-logs/')
            self.assertEqual(list_resp.status_code, status.HTTP_403_FORBIDDEN, user.role)
            detail_resp = self._get(user, f'/api/faq/generation-logs/{self.log.id}/')
            self.assertEqual(detail_resp.status_code, status.HTTP_403_FORBIDDEN, user.role)

    def test_super_admin_allowed(self):
        list_resp = self._get(self.super_admin, '/api/faq/generation-logs/')
        self.assertEqual(list_resp.status_code, status.HTTP_200_OK)
        detail_resp = self._get(self.super_admin, f'/api/faq/generation-logs/{self.log.id}/')
        self.assertEqual(detail_resp.status_code, status.HTTP_200_OK)
