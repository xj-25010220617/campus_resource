"""U-1 文档编辑/审核状态机安全回归测试。"""
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APIClient

from apps.accounts.models import College, User
from apps.classify.models import Department

from ..models import KnowledgeDoc
from ..tasks import index_document_task


class DocEditSecurityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.college_a = College.objects.create(name='计算机学院', code='CS')
        self.college_b = College.objects.create(name='外国语学院', code='FL')
        self.dept_a = Department.objects.create(name='教学管理部')
        self.uploader = User.objects.create_user(
            username='uploader', password='pass12345', role='college_admin',
            college=self.college_a,
        )
        self.other_admin = User.objects.create_user(
            username='other_admin', password='pass12345', role='college_admin',
            college=self.college_a,
        )
        self.doc = KnowledgeDoc.objects.create(
            title='原始标题',
            description='原始描述',
            source_type='upload',
            file_name='a.pdf',
            file_type='pdf',
            uploader=self.uploader,
            status='uploaded',
            review_status='pending',
            visibility='public',
            college=self.college_a,
            department=self.dept_a,
        )

    def test_patch_only_updates_safe_fields(self):
        self.client.force_authenticate(self.uploader)
        resp = self.client.patch(
            f'/api/knowledge/docs/{self.doc.id}/',
            {
                'title': '新标题',
                'review_status': 'approved',
                'status': 'indexed',
                'visibility': 'private',
                'college': self.college_b.id,
                'department': None,
                'reviewer': self.uploader.id,
                'reviewed_at': '2026-01-01T00:00:00Z',
                'review_comment': '伪造',
                'is_sensitive': True,
                'sensitive_checked': True,
            },
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.title, '新标题')
        self.assertEqual(self.doc.review_status, 'pending')
        self.assertEqual(self.doc.status, 'uploaded')
        self.assertEqual(self.doc.visibility, 'public')
        self.assertEqual(self.doc.college_id, self.college_a.id)
        self.assertEqual(self.doc.department_id, self.dept_a.id)
        self.assertIsNone(self.doc.reviewer_id)
        self.assertFalse(self.doc.is_sensitive)

    def test_other_admin_cannot_edit(self):
        self.client.force_authenticate(self.other_admin)
        resp = self.client.patch(
            f'/api/knowledge/docs/{self.doc.id}/',
            {'title': '越权修改'},
            format='json',
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.title, '原始标题')

    def test_index_task_skips_unapproved_doc(self):
        if hasattr(index_document_task, 'run'):
            result = index_document_task.run(self.doc.id)
        else:
            result = index_document_task(None, self.doc.id)
        self.assertIsNone(result)
        self.doc.refresh_from_db()
        self.assertEqual(self.doc.status, 'uploaded')
