"""Knowledge - 知识文档与关键词视图

包含：文档 CRUD、上传（STS 回调 / 文本录入 / 文件直传）、预览、关键词管理。
"""
import logging
from datetime import datetime, timedelta
from typing import Optional

import django_filters
import requests

import oss2

from django.db import transaction
from django.db.models import Count, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone

from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema

from rest_framework import filters, generics, parsers, permissions, status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import College
from apps.classify.models import Department, Discipline
from apps.resources.models import UploadLog
from config.permissions import CanUploadDocument, IsAdminOrSuperAdmin, IsLoginUser
from utils.oss import guess_content_type, oss_client
from utils.error_codes import ErrorCode
from utils.parsers import CleanJSONParser

from .acl import school_level_q
from .extractor import extract_freshness_for_doc
from .throttles import UploadThrottleMixin
from .folders import (
    find_accessible_folder,
    folder_subtree_ids,
    resolve_folder_scope,
)
from .models import DocRelation, DocTag, Keyword, KnowledgeDoc, Tag
from .review import (
    APPROVED,
    dispatch_index_tasks,
    ensure_reviewable_scope,
    initial_review_status,
    reviewer_scope_q,
)
from .versioning import latest_doc_of
from .serializers import (
    AIClassifySerializer,
    ALLOWED_FILE_TYPES,
    FILE_SIZE_LIMITS,
    IMAGE_FILE_TYPES,
    DocRelationSerializer,
    DocRelationCreateSerializer,
    DocTagCreateSerializer,
    DocTagSerializer,
    FileUploadSerializer,
    KeywordCreateSerializer,
    KeywordSerializer,
    KnowledgeDocListSerializer,
    KnowledgeDocSerializer,
    KnowledgeDocUpdateSerializer,
    normalize_file_type,
    TagSerializer,
    TextUploadSerializer,
    UploadCallbackSerializer,
    UploadSTSRequestSerializer,
)


logger = logging.getLogger(__name__)

# AI 自动识别关键词的个数上限（前后端保持一致）
AI_KEYWORD_LIMIT = 5


class KnowledgeDocFilter(django_filters.FilterSet):
    """知识文档多条件精确过滤器"""
    college_id = django_filters.NumberFilter(field_name='college_id')
    department_id = django_filters.NumberFilter(field_name='department_id')
    discipline_id = django_filters.NumberFilter(field_name='discipline_id')
    file_type = django_filters.CharFilter(field_name='file_type')
    status = django_filters.CharFilter(field_name='status')
    source_type = django_filters.CharFilter(field_name='source_type')
    visibility = django_filters.CharFilter(field_name='visibility')
    uploader_id = django_filters.NumberFilter(field_name='uploader_id')
    days_back = django_filters.NumberFilter(method='filter_days_back')
    # 按标签筛选：tag_id 按 ID，tag 按名称（返回打了该标签的文档）
    tag_id = django_filters.NumberFilter(method='filter_tag_id')
    tag = django_filters.CharFilter(method='filter_tag_name')
    folder_id = django_filters.NumberFilter(method='filter_folder')
    unfiled = django_filters.BooleanFilter(method='filter_unfiled')
    # 新旧版本：is_latest=true 只看最新版，false 只看已被替代的旧版
    is_latest = django_filters.BooleanFilter(method='filter_is_latest')

    class Meta:
        model = KnowledgeDoc
        fields = [
            'college_id', 'department_id', 'discipline_id',
            'file_type', 'status', 'source_type', 'visibility', 'uploader_id',
            'days_back', 'tag_id', 'tag', 'folder_id', 'unfiled', 'is_latest',
        ]

    def filter_days_back(self, queryset, name, value):
        """按时间范围过滤，days_back=0 表示不限时间"""
        if value and value > 0:
            since_date = timezone.now() - timedelta(days=value)
            return queryset.filter(created_at__gte=since_date)
        return queryset

    def filter_tag_id(self, queryset, name, value):
        """按标签 ID 精确筛选（返回打了该标签的文档）"""
        if not value:
            return queryset
        return queryset.filter(doc_tags__tag_id=value)

    def filter_tag_name(self, queryset, name, value):
        """按标签名称精确筛选"""
        if not value:
            return queryset
        return queryset.filter(doc_tags__tag__name=value)

    def filter_folder(self, queryset, name, value):
        """按目录筛选；folder_id=0 表示待分类（未归档）。

        选中上级目录时包含其全部子目录中的文件，例如「教学资料」包含
        「教学资料 / 课程大纲」下的资料。
        """
        if value is None:
            return queryset
        if value == 0:
            return queryset.filter(folder__isnull=True)
        return queryset.filter(folder_id__in=folder_subtree_ids(value))

    def filter_unfiled(self, queryset, name, value):
        """待分类文件：folder_id 为空。"""
        if value:
            return queryset.filter(folder__isnull=True)
        return queryset

    def filter_is_latest(self, queryset, name, value):
        """is_latest=true 只看当前最新版；false 只看已被新版本替代的旧版。"""
        return queryset.filter(superseded_by__isnull=bool(value))


@extend_schema(
    summary='知识文档列表',
    description='分页返回知识文档列表，支持关键词搜索和多条件组合筛选',
    tags=['知识库管理'],
    operation_id='知识文档列表',
)
class KnowledgeDocListView(generics.ListAPIView):
    """
    知识文档列表接口

    GET /api/knowledge/docs/
    功能：分页返回知识文档列表，支持关键词搜索和多条件组合筛选
    请求参数：
        - page (int, default=1): 页码
        - page_size (int, default=20): 每页数量
        - search (str, optional): 关键词搜索，模糊匹配文档标题（title）和描述（description）
        - college_id (int, optional): 按学院ID精确筛选
        - discipline_id (int, optional): 按学科方向ID精确筛选
        - file_type (str, optional): 按文件类型精确筛选（pdf/doc/ppt/xls/image/video/audio/md/txt/html/other）
        - status (str, optional): 按状态精确筛选（uploaded/parsing/chunking/embedding/indexed/failed）
        - source_type (str, optional): 按来源类型精确筛选（upload/website/library）
        - tag_id (int, optional): 按标签ID精确筛选（返回打了该标签的文档）
        - tag (str, optional): 按标签名称精确筛选
    权限规则：
        - super_admin（超级管理员）: 可查看平台全部文档
        - admin（学院管理员）: 仅能查看自己所属学院下的所有文档
        - 普通登录用户: 仅能查看本人自己上传的文档
    返回：DRF 分页包装后的文档简化列表，
          每条包含 id / title / file_type / file_size / status /
          college_name / discipline_name / uploader_name / chunk_count / created_at
    """
    serializer_class = KnowledgeDocListSerializer
    permission_classes = [permissions.IsAuthenticated]
    filter_backends = [DjangoFilterBackend, filters.SearchFilter]
    filterset_class = KnowledgeDocFilter
    search_fields = ['title', 'description', 'file_name']

    def get_queryset(self):
        user = self.request.user

        queryset = KnowledgeDoc.objects.select_related(
            'college', 'department', 'discipline', 'folder', 'uploader',
            'uploader__college', 'uploader__department',
        ).prefetch_related('doc_tags__tag').all()

        # 可见性权限过滤
        queryset = self._admin_scope_filter(queryset, user)

        # 新旧版本：默认隐藏已被替代的旧版；include_superseded=1 或显式传 is_latest 时放开
        include_superseded = self.request.query_params.get(
            'include_superseded', '',
        ).lower() in ('1', 'true', 'yes')
        if not include_superseded and 'is_latest' not in self.request.query_params:
            queryset = queryset.filter(superseded_by__isnull=True)

        # 默认时间范围过滤：近一年（days_back=0 表示不限时间）
        days_back = self.request.query_params.get('days_back', '365')
        try:
            days_back = int(days_back)
        except (ValueError, TypeError):
            days_back = 365

        if days_back > 0:
            since_date = timezone.now() - timedelta(days=days_back)
            queryset = queryset.filter(created_at__gte=since_date)

        return queryset.order_by('-created_at')

    @staticmethod
    def _admin_scope_filter(queryset, user):
        """管理后台权限过滤（通过 college_id/department_id 判断归属）：
        - super_admin：全量，但其他超管上传的 private 文档不可见（仅该超管本人可见）
        - college_admin / admin：校级文档 + 本院文档（含部门级） + 自己上传的
        - dept_admin：校级文档 + 本部门文档 + 自己上传的
        - user：仅本人上传的文档（对齐接口文档「普通用户仅能查看/下载自己上传的文档」，
          避免泄露他人私密/未完成文档）
        未绑定学院/部门的账号不能参与范围匹配：Q(college_id=None) 会命中所有
        学院字段为空的部门级文档，导致越权看到其他部门的文件，故 fail-closed。
        """
        # 校级文档：无学院/部门归属，且没有残留的旧 scope 标记（见 acl.py）
        SCHOOL_LEVEL = school_level_q()

        # 超管上传的私密文档：仅该超管本人可见。超管上传时 college_id/department_id
        # 均为 null（校级文档），会被下文的 SCHOOL_LEVEL 命中而向所有管理角色泄露，
        # 故在角色过滤前先按「private + 上传者为超管」剔除（上传者本人除外）。
        super_private = Q(visibility='private', uploader__role='super_admin')

        if user.role == 'super_admin':
            return queryset.exclude(super_private & ~Q(uploader_id=user.id))

        # 非超管：超管上传的私密文档一律不可见
        queryset = queryset.exclude(super_private)

        if user.role == 'reviewer':
            # 审核员：审核范围（本部门文档 / 本学院学院级文档）+ 校级文档。
            # 校级文档为公开资料，教研问答会引用，需允许预览，否则引用条目点开即 404。
            return queryset.filter(
                SCHOOL_LEVEL | reviewer_scope_q(user) | Q(uploader_id=user.id),
            )

        if user.role in ('college_admin', 'admin'):
            conditions = SCHOOL_LEVEL | Q(uploader_id=user.id)
            if user.college_id:
                conditions |= Q(college_id=user.college_id)
            return queryset.filter(conditions)
        if user.role == 'dept_admin':
            conditions = SCHOOL_LEVEL | Q(uploader_id=user.id)
            if user.department_id:
                conditions |= Q(department_id=user.department_id)
            return queryset.filter(conditions)
        # user（普通用户）：仅本人上传
        return queryset.filter(uploader_id=user.id)

    @staticmethod
    def _rag_scope_filter(queryset, user_context):
        """AI 检索权限过滤（通过 college_id/department_id 判断归属）：
        - 可见性不参与检索过滤：public / private 文档都可被问答搜到，
          仅下载环节区分（private 仅上传者本人与超管可下载）
        - super_admin：所有文档（其他超管的私密文档除外）
        - college_admin / admin：校级文档 + 本院文档（含部门级） + 自己上传
        - dept_admin：校级文档 + 本部门文档 + 自己上传
        - user：校级文档 + 本院文档 + 本部门文档 + 自己上传
        """
        # 校级文档：无学院/部门归属，且没有残留的旧 scope 标记（见 acl.py）
        SCHOOL_LEVEL = school_level_q()

        role = user_context.get('role', 'user')
        user_id = user_context.get('user_id')
        college_id = user_context.get('college_id')
        dept_id = user_context.get('department_id')
        qs = queryset
        if role == 'super_admin':
            return qs
        if role in ('college_admin', 'admin'):
            conditions = SCHOOL_LEVEL
            if college_id:
                conditions |= Q(college_id=college_id)
            if user_id:
                conditions |= Q(uploader_id=user_id)
            return qs.filter(conditions)
        if role == 'dept_admin':
            conditions = SCHOOL_LEVEL
            if dept_id:
                conditions |= Q(department_id=dept_id)
            if user_id:
                conditions |= Q(uploader_id=user_id)
            return qs.filter(conditions)
        # user（普通用户）
        conditions = SCHOOL_LEVEL
        if college_id:
            conditions |= Q(college_id=college_id)
        if dept_id:
            conditions |= Q(department_id=dept_id)
        if user_id:
            conditions |= Q(uploader_id=user_id)
        return qs.filter(conditions)


@extend_schema(
    summary='知识文档详情',
    description='获取文档完整信息或编辑文档元数据',
    tags=['知识库管理'],
    operation_id='知识文档详情',
)
class KnowledgeDocDetailView(generics.RetrieveUpdateAPIView):
    """
    知识文档详情与编辑接口

    GET /api/knowledge/docs/{id}/
    功能：返回指定文档的完整信息，含所有字段及展平的关联名称

    PUT /api/knowledge/docs/{id}/
    功能：编辑文档元数据（按需传入字段，仅更新传入的字段）
    请求参数（均可选，按需传入）：
        - title (str, optional): 文档标题
        - description (str, optional): 文档描述
        - discipline_id (int, optional): 学科方向 ID
        - freshness_date (str, optional): 内容截止日期（格式 YYYY-MM-DD）
    权限规则：
        - super_admin（超级管理员）: 可查看/编辑平台全部文档
        - admin（学院管理员）: 仅能查看/编辑自己所属学院下的文档
        - 普通登录用户: 仅能查看/编辑本人上传的文档
    返回：
        - GET: 文档完整对象，包含 id / title / description / source_type / source_url /
          oss_key / oss_url / file_name / file_type / file_size / md5_hash / page_count /
          discipline / discipline_name /
          college / college_name / uploader / uploader_name /
          status / chunk_count / is_sensitive / sensitive_checked /
          freshness_date / created_at / updated_at / indexed_at
        - PUT: 更新后的文档完整对象
    """
    serializer_class = KnowledgeDocSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_serializer_class(self):
        if self.request.method in ('PUT', 'PATCH'):
            return KnowledgeDocUpdateSerializer
        return KnowledgeDocSerializer

    def get_queryset(self):
        user = self.request.user
        queryset = KnowledgeDoc.objects.select_related(
            'college', 'discipline', 'folder', 'uploader',
        ).all()
        return KnowledgeDocListView._admin_scope_filter(queryset, user)

    def perform_update(self, serializer):
        """仅允许超管或文档所有者编辑"""
        instance = self.get_object()
        if self.request.user.role != 'super_admin' and instance.uploader_id != self.request.user.id:
            raise PermissionDenied('只能编辑自己上传的文档')
        serializer.save()


@extend_schema(
    summary='删除知识文档',
    description='删除文档及其关联数据（OSS文件、MySQL记录）',
    tags=['知识库管理'],
    operation_id='删除知识文档',
)
class KnowledgeDocDeleteView(generics.DestroyAPIView):
    """
    知识文档删除接口

    DELETE /api/knowledge/docs/{id}/
    功能：删除文档及其关联数据——先删 OSS 文件，再事务内删 MySQL 记录（Keyword / DocChunk 级联清理）
    权限规则：
        - super_admin（超级管理员）: 可删除平台全部文档
        - admin（学院管理员）: 仅能删除自己上传的文档
        - 普通登录用户: 仅能删除自己上传的文档
    处理流程：
        1. IsOwnerOrReadOnly 权限校验（超管全放行，其他角色仅允许操作自己上传的文档）
        2. oss_client.delete(instance.oss_key) — 删除 OSS 文件（含容错处理）
        3. transaction.atomic() 内 instance.delete() — 删除 MySQL 记录
           CASCADE 自动级联：KnowledgeDoc → Keyword + DocChunk
        4. 返回 {"detail": "删除成功"}
    注意：
        - Milvus 向量暂不同步删除（TODO，甲同学完成后集成）
        - OSS 删除失败不阻塞 MySQL 删除（OSS 文件可后续清理）
    """
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return self._filter_deletable(KnowledgeDoc.objects.all(), self.request.user)

    def perform_destroy(self, instance):
        if instance.oss_key:
            deleted = oss_client.delete(instance.oss_key)
            if not deleted:
                logger.warning(f'OSS 文件删除失败 oss_key={instance.oss_key}，跳过')
        # 清理向量库（Milvus/Chroma），防止孤儿向量挤占检索召回窗口
        try:
            from utils.milvus import milvus_client
            milvus_client.delete_by_doc(instance.id)
        except Exception as e:
            logger.warning(f'向量清理失败 doc_id={instance.id}: {e}')
        with transaction.atomic():
            instance.delete()

    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        self.perform_destroy(instance)
        return Response({'detail': '删除成功'})

    @staticmethod
    def _filter_deletable(queryset, user):
        """按角色过滤可删除的文档（通过 college_id/department_id 判断归属）

        未绑定学院/部门的账号 fail-closed，避免 Q(college_id=None) 命中
        其他部门的文档（与 _admin_scope_filter 保持一致）。
        """
        # 校级文档：无学院/部门归属，且没有残留的旧 scope 标记（见 acl.py）
        SCHOOL_LEVEL = school_level_q()
        # 超管上传的私密文档仅本人可见，删除权限也保持一致
        super_private = Q(visibility='private', uploader__role='super_admin')

        if user.role == 'super_admin':
            return queryset.exclude(super_private & ~Q(uploader_id=user.id))

        # 非超管：超管上传的私密文档一律不可见/不可删
        queryset = queryset.exclude(super_private)

        if user.role in ('college_admin', 'admin'):
            conditions = SCHOOL_LEVEL | Q(uploader_id=user.id)
            if user.college_id:
                conditions |= Q(college_id=user.college_id)
            return queryset.filter(conditions)
        if user.role == 'dept_admin':
            conditions = SCHOOL_LEVEL | Q(uploader_id=user.id)
            if user.department_id:
                conditions |= Q(department_id=user.department_id)
            return queryset.filter(conditions)
        return queryset.none()


class KnowledgeDocBatchDeleteView(APIView):
    """
    批量删除知识文档

    DELETE /api/knowledge/docs/batch/
    功能：批量删除文档，逐条删 OSS + MySQL，统计成功/失败
    请求参数（JSON body）：
        - ids (list[int], required): 要删除的文档 ID 列表，最多 100 条
    权限规则：同 KnowledgeDocDeleteView
    返回：{"deleted": N, "failed": N, "total": N, "errors": [{id, detail}, ...]}
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request):
        from .serializers import BatchDeleteSerializer
        serializer = BatchDeleteSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        ids = serializer.validated_data['ids']

        deletable_qs = KnowledgeDocDeleteView._filter_deletable(
            KnowledgeDoc.objects.filter(id__in=ids), request.user,
        )
        deletable = list(deletable_qs)
        deletable_ids = {d.id for d in deletable}

        deleted, failed, errors = 0, 0, []
        for doc_id in ids:
            if doc_id not in deletable_ids:
                failed += 1
                errors.append({'id': doc_id, 'detail': '无权限删除此文档'})
                continue
            try:
                doc = next(d for d in deletable if d.id == doc_id)
                if doc.oss_key:
                    oss_client.delete(doc.oss_key)
                # 清理向量库，防止孤儿向量（与单条删除一致）
                try:
                    from utils.milvus import milvus_client
                    milvus_client.delete_by_doc(doc_id)
                except Exception as e:
                    logger.warning(f'向量清理失败 doc_id={doc_id}: {e}')
                with transaction.atomic():
                    doc.delete()
                deleted += 1
            except Exception as e:
                failed += 1
                errors.append({'id': doc_id, 'detail': '删除失败，请稍后重试'})
                logger.error(f'批量删除失败 id={doc_id}: {e}')

        return Response({
            'deleted': deleted, 'failed': failed,
            'total': len(ids), 'errors': errors,
        })


@extend_schema(
    summary='下载知识文档',
    description='生成 OSS 签名下载 URL（有效期 300 秒）',
    tags=['知识库管理'],
    operation_id='下载知识文档',
)
class KnowledgeDocDownloadView(generics.RetrieveAPIView):
    """
    文档下载——生成 OSS 签名下载 URL

    GET /api/knowledge/docs/{id}/download/
    功能：为指定文档生成阿里云 OSS 签名下载 URL（有效期 300 秒），前端拿到后直接跳转或 <a> 下载
    权限规则：
        - super_admin（超级管理员）: 可下载其可见范围内的全部文档（含本人私密文档）
        - 其他角色: 仅可在可见范围内下载公开文档，私密文档仅上传者本人可下载
    处理流程：
        1. IsLoginUser 校验登录状态
        2. get_queryset 按角色限制可见范围，私密文档对非上传者排除
        3. oss_client.get_download_url(instance.oss_key) 生成签名 URL
    返回：{"download_url": "https://bucket.oss-cn-hangzhou.aliyuncs.com/...?Expires=...&Signature=..."}
    """
    permission_classes = [IsLoginUser]

    def get_queryset(self):
        user = self.request.user
        queryset = KnowledgeDocListView._admin_scope_filter(
            KnowledgeDoc.objects.all(), user,
        )
        if user.role == 'super_admin':
            # 超管可下载可见范围内全部文档（含本人私密文档）
            return queryset
        # 私密文档仅上传者本人可下载
        return queryset.filter(Q(visibility='public') | Q(uploader_id=user.id))

    def retrieve(self, request, *args, **kwargs):
        instance = self.get_object()
        download_url = oss_client.get_download_url(
            instance.oss_key, file_name=instance.file_name,
        ) if instance.oss_key else ''
        if not download_url:
            return Response(
                {'detail': '源文件暂不可用', 'id': instance.id,
                 'file_name': instance.file_name, 'status': instance.status},
                status=status.HTTP_404_NOT_FOUND,
            )
        return Response({
            'id': instance.id,
            'file_name': instance.file_name,
            'status': instance.status,
            'download_url': download_url,
        })


@extend_schema(
    summary='关键词列表',
    description='返回指定文档的所有关键词，按权重降序排列',
    tags=['关键词管理'],
    operation_id='关键词列表',
)
class KeywordListView(APIView):
    """
    文档关键词列表

    GET /api/knowledge/docs/{doc_id}/keywords/
    功能：返回指定文档的所有关键词，按权重（weight）降序排列，所有登录用户均可查看
    返回：关键词数组，每条包含 id / phrase / match_type / weight / created_by_name / created_at
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, doc_id):
        """返回文档的关键词列表"""
        # 范围过滤：与文档列表一致，防止读取他人私密/未完成文档的关键词元数据
        doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            id=doc_id,
        )
        keywords = doc.keywords.order_by('-weight', '-created_at')
        return Response(KeywordSerializer(keywords, many=True).data)


@extend_schema(
    summary='添加关键词',
    description='为指定文档添加关键词，用于提升检索召回时的命中权重',
    tags=['关键词管理'],
    operation_id='添加关键词',
)
class KeywordCreateView(APIView):
    """
    为文档添加关键词

    POST /api/knowledge/docs/{doc_id}/keywords/
    功能：为指定文档添加一个关键词，用于提升检索召回时的命中权重
    请求参数：
        - phrase (str, required): 关键词或关键语句
        - match_type (str, default=fuzzy): 匹配类型（exact:精确匹配 / fuzzy:模糊匹配 / semantic:语义关联）
        - weight (int, default=1): 权重 1-10，数值越高检索时排名越靠前
    权限规则：
        - super_admin（超级管理员）: 可给任意文档添加关键词
        - admin（学院管理员）: 仅能给自己上传的文档添加关键词
    约束：同一文档内 phrase 唯一，重复添加返回 409 CONFLICT
    返回：
        - 201: {"id": <keyword.id>, "phrase": "...", "match_type": "...", "weight": N, "created_by_name": "...", "created_at": "..."}
        - 409: {"detail": "关键词 \"xxx\" 已存在于此文档中", "code": "CONFLICT"}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request, doc_id):
        """为指定文档创建关键词"""
        doc = get_object_or_404(KnowledgeDoc, id=doc_id)

        # 权限校验：超管全放行，其余仅允许操作自己上传的文档
        if request.user.role != 'super_admin' and doc.uploader_id != request.user.id:
            raise PermissionDenied('只能给自己上传的文档添加关键词')

        # 参数校验
        serializer = KeywordCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # 同一文档内 phrase 唯一性：已存在则幂等返回 200，否则创建返回 201
        keyword, created = Keyword.objects.get_or_create(
            doc=doc,
            phrase=data['phrase'],
            defaults={
                'match_type': data.get('match_type', 'fuzzy'),
                'weight': data.get('weight', 1),
                'created_by': request.user,
            },
        )

        status_code = status.HTTP_201_CREATED if created else status.HTTP_200_OK
        return Response(KeywordSerializer(keyword).data, status=status_code)


@extend_schema(
    summary='编辑关键词',
    description='编辑指定关键词的匹配类型和权重',
    tags=['关键词管理'],
    operation_id='编辑关键词',
)
class KeywordUpdateView(APIView):
    """
    编辑关键词

    PUT /api/knowledge/keywords/{id}/
    功能：编辑指定关键词的匹配类型和权重
    请求参数（均可选，按需传入）：
        - phrase (str, optional): 关键词或关键语句
        - match_type (str, optional): 匹配类型（exact:精确匹配 / fuzzy:模糊匹配 / semantic:语义关联）
        - weight (int, optional): 权重 1-10，数值越高检索时排名越靠前
    权限规则：
        - super_admin（超级管理员）: 可编辑任意文档下的关键词
        - admin（学院管理员）: 仅能编辑自己上传的文档下的关键词
    返回：更新后的关键词对象
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def put(self, request, pk):
        """编辑指定关键词"""
        keyword = get_object_or_404(Keyword.objects.select_related('doc'), id=pk)

        # 权限校验：超管全放行，其余仅允许编辑自己文档下的关键词
        if request.user.role != 'super_admin' and keyword.doc.uploader_id != request.user.id:
            raise PermissionDenied('只能编辑自己上传的文档下的关键词')

        # 参数校验
        serializer = KeywordCreateSerializer(data=request.data, partial=True)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # 更新字段（仅更新传入的字段）
        if 'phrase' in data:
            keyword.phrase = data['phrase']
        if 'match_type' in data:
            keyword.match_type = data['match_type']
        if 'weight' in data:
            keyword.weight = data['weight']
        keyword.save()

        return Response(KeywordSerializer(keyword).data)


@extend_schema(
    summary='删除关键词',
    description='删除指定关键词记录',
    tags=['关键词管理'],
    operation_id='删除关键词',
)
class KeywordDeleteView(APIView):
    """
    删除关键词

    DELETE /api/knowledge/keywords/{id}/
    功能：删除指定关键词记录
    权限规则：
        - super_admin（超级管理员）: 可删除任意文档下的关键词
        - admin（学院管理员）: 仅能删除自己上传的文档下的关键词
    返回：{"detail": "删除成功"}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def delete(self, request, pk):
        """删除指定关键词"""
        keyword = get_object_or_404(Keyword.objects.select_related('doc'), id=pk)

        # 权限校验：超管全放行，其余仅允许删除自己文档下的关键词
        if request.user.role != 'super_admin' and keyword.doc.uploader_id != request.user.id:
            raise PermissionDenied('只能删除自己上传的文档下的关键词')

        keyword.delete()
        return Response({'detail': '删除成功'})


@extend_schema(
    summary='标签字典列表',
    description='返回全平台共享的标签词表（未删除），供上传打标与筛选使用',
    tags=['标签管理'],
    operation_id='标签列表',
)
class TagListView(APIView):
    """标签字典列表（含各标签可浏览文档数）

    GET /api/knowledge/tags/
    功能：返回全平台共享的标签词表（软删除的不返回），按创建顺序排列
    返回：标签数组，每条包含 id / name / created_at / doc_count
          doc_count = 当前用户可浏览范围内打了该标签的文档数（随权限变化）
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request):
        tags = list(Tag.objects.filter(is_deleted=False).order_by('id'))

        # 各标签在「当前用户可浏览范围」内的文档数（单次聚合，避免逐标签查询）
        scope_docs = KnowledgeDocListView._admin_scope_filter(
            KnowledgeDoc.objects.all(), request.user,
        )
        counts = dict(
            DocTag.objects.filter(tag__is_deleted=False, doc__in=scope_docs)
            .values('tag_id')
            .annotate(c=Count('doc', distinct=True))
            .values_list('tag_id', 'c')
        )

        data = TagSerializer(tags, many=True).data
        for item in data:
            item['doc_count'] = counts.get(item['id'], 0)
        return Response(data)


class TagRenameView(APIView):
    """重命名标签（词表管理，仅超级管理员）

    POST /api/knowledge/tags/{tag_id}/rename/
    请求参数：
        - name (str, required): 新标签名（≤64 字符，全局唯一）
    返回：重命名后的标签 {id, name, created_at}
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request, tag_id):
        if request.user.role != 'super_admin':
            raise PermissionDenied('仅超级管理员可管理标签词表')
        tag = get_object_or_404(Tag, id=tag_id, is_deleted=False)

        name = (request.data.get('name') or '').strip()
        if not name:
            raise ValidationError({'name': '标签名不能为空'})
        if len(name) > 64:
            raise ValidationError({'name': '标签名长度不能超过 64 字符'})
        if Tag.objects.filter(name=name, is_deleted=False).exclude(id=tag_id).exists():
            raise ValidationError({'name': f'标签「{name}」已存在，可直接使用或走合并'})

        tag.name = name
        tag.save(update_fields=['name', 'updated_at'])
        return Response(TagSerializer(tag).data)


class TagMergeView(APIView):
    """合并重复标签（词表管理，仅超级管理员）

    POST /api/knowledge/tags/merge/
    请求参数：
        - source_tag_id (int, required): 被合并（随后软删）的源标签 ID
        - target_tag_id (int, required): 保留的目标标签 ID
    行为：源标签的所有文档关联改指向目标标签（文档已有目标标签时跳过），
          随后软删源标签词条。
    返回：{detail, moved, tag}
    """
    permission_classes = [permissions.IsAuthenticated]

    def post(self, request):
        if request.user.role != 'super_admin':
            raise PermissionDenied('仅超级管理员可管理标签词表')

        source_id = request.data.get('source_tag_id')
        target_id = request.data.get('target_tag_id')
        if not source_id or not target_id:
            raise ValidationError({'detail': 'source_tag_id 与 target_tag_id 均为必填'})
        if source_id == target_id:
            raise ValidationError({'detail': '源标签与目标标签不能相同'})

        source = get_object_or_404(Tag, id=source_id, is_deleted=False)
        target = get_object_or_404(Tag, id=target_id, is_deleted=False)

        # 目标标签已关联的文档集合（避免 uk_doc_tag 唯一约束冲突）
        already_doc_ids = set(
            DocTag.objects.filter(tag=target).values_list('doc_id', flat=True)
        )
        source_doc_tags = list(DocTag.objects.filter(tag=source).select_related('doc'))
        to_create = []
        for dt in source_doc_tags:
            if dt.doc_id not in already_doc_ids:
                to_create.append(DocTag(
                    doc_id=dt.doc_id, tag=target, created_by_id=dt.created_by_id,
                ))
        if to_create:
            DocTag.objects.bulk_create(to_create)

        # 删除源标签的所有关联，再软删源词条
        DocTag.objects.filter(tag=source).delete()
        source.is_deleted = True
        source.deleted_at = timezone.now()
        source.save(update_fields=['is_deleted', 'deleted_at', 'updated_at'])

        return Response({
            'detail': '合并成功',
            'moved': len(to_create),
            'tag': TagSerializer(target).data,
        })


class TagDeleteView(APIView):
    """软删除标签词条（词表管理，仅超级管理员）

    DELETE /api/knowledge/tags/{tag_id}/delete/
    行为：软删标签词条（is_deleted=1），并移除该标签在全部文档上的关联；
          不影响文档本身，也不影响其他标签。
    返回：{"detail": "删除成功"}
    """
    permission_classes = [permissions.IsAuthenticated]

    def delete(self, request, tag_id):
        if request.user.role != 'super_admin':
            raise PermissionDenied('仅超级管理员可管理标签词表')
        tag = get_object_or_404(Tag, id=tag_id, is_deleted=False)

        DocTag.objects.filter(tag=tag).delete()
        tag.is_deleted = True
        tag.deleted_at = timezone.now()
        tag.save(update_fields=['is_deleted', 'deleted_at', 'updated_at'])
        return Response({'detail': '删除成功'})


@extend_schema(
    summary='文档标签列表',
    description='返回指定文档被打上的标签',
    tags=['标签管理'],
    operation_id='文档标签列表',
)
class DocTagListView(APIView):
    """文档标签列表

    GET /api/knowledge/docs/{doc_id}/tags/
    功能：返回指定文档被打上的标签，所有登录用户可查看（文档需在可浏览范围内）
    返回：标签关联数组，每条包含 id / tag_id / tag_name / created_at
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, doc_id):
        doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            id=doc_id,
        )
        doc_tags = doc.doc_tags.select_related('tag').order_by('id')
        return Response(DocTagSerializer(doc_tags, many=True).data)


@extend_schema(
    summary='批量打标签',
    description='为指定文档批量添加标签（名称不存在则自动创建，重复打标幂等）',
    tags=['标签管理'],
    operation_id='批量打标签',
)
class DocTagCreateView(APIView):
    """为文档批量打标签

    POST /api/knowledge/docs/{doc_id}/tags/
    功能：为指定文档批量打标签，标签名不存在则自动创建（全平台共享词表）
    请求参数：
        - names (list[str], required): 标签名称列表
    权限规则：
        - super_admin（超级管理员）: 可给任意文档打标
        - admin（学院管理员）: 仅能给自己上传的文档打标
    返回：
        - 200: {"created": N, "tags": [{id, tag_id, tag_name, created_at}, ...]}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request, doc_id):
        doc = get_object_or_404(KnowledgeDoc, id=doc_id)

        # 权限校验：超管全放行，其余仅允许操作自己上传的文档
        if request.user.role != 'super_admin' and doc.uploader_id != request.user.id:
            raise PermissionDenied('只能给自己上传的文档打标签')

        serializer = DocTagCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        names = serializer.validated_data['names']

        created_count = _create_doc_tags(doc, names, request.user)
        doc_tags = doc.doc_tags.select_related('tag').order_by('id')
        return Response({
            'created': created_count,
            'tags': DocTagSerializer(doc_tags, many=True).data,
        })


@extend_schema(
    summary='删除文档标签',
    description='移除文档上的指定标签（仅删除关联，不删除标签词条）',
    tags=['标签管理'],
    operation_id='删除文档标签',
)
class DocTagDeleteView(APIView):
    """删除文档上的标签关联

    DELETE /api/knowledge/docs/{doc_id}/tags/{tag_id}/
    功能：移除文档上的指定标签（仅删除关联记录，不删除标签词条本身）
    权限规则：
        - super_admin（超级管理员）: 可删除任意文档的标签
        - admin（学院管理员）: 仅能删除自己上传文档的标签
    返回：{"detail": "删除成功"}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def delete(self, request, doc_id, tag_id):
        doc = get_object_or_404(KnowledgeDoc, id=doc_id)

        # 权限校验：超管全放行，其余仅允许操作自己上传的文档
        if request.user.role != 'super_admin' and doc.uploader_id != request.user.id:
            raise PermissionDenied('只能删除自己上传的文档的标签')

        DocTag.objects.filter(doc_id=doc_id, tag_id=tag_id).delete()
        return Response({'detail': '删除成功'})


@extend_schema(
    summary='文档关联列表',
    description='返回指定文档的对外关联（文件网出边），按创建时间倒序',
    tags=['文档关联'],
    operation_id='文档关联列表',
)
class DocRelationListView(APIView):
    """文档关联列表（文件网出边）

    GET /api/knowledge/docs/{doc_id}/relations/
    功能：返回源文档指向其他文档的有向边，所有登录用户可查看（文档需在可浏览范围内）
    返回：关联边数组，每条包含 id / source_doc_id / target_doc_id / target_doc_title / relation_type / relation_type_name / created_at
    """
    permission_classes = [permissions.IsAuthenticated]

    def get(self, request, doc_id):
        doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            id=doc_id,
        )
        relations = doc.outgoing_relations.filter(is_deleted=False).select_related('target_doc').order_by('-created_at')
        return Response(DocRelationSerializer(relations, many=True).data)

    def post(self, request, doc_id):
        """手动创建文档关联边（文件网建边）

        POST /api/knowledge/docs/{doc_id}/relations/
        请求参数：target_doc_id (int), relation_type (choices)
        权限：与删除一致——super_admin 全放行，其余仅允许为自己上传的文档建边；
             目标文档必须在该用户可浏览范围内（防止通过建边探测无权文档）。
        行为：禁止自环；已存在的同类型边幂等返回；软删过的同类型边恢复。
        """
        if request.user.role not in ('admin', 'super_admin'):
            raise PermissionDenied('仅管理员可创建文档关联')

        source_doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            id=doc_id,
        )
        if request.user.role != 'super_admin' and source_doc.uploader_id != request.user.id:
            raise PermissionDenied('只能为自己上传的文档创建关联')

        ser = DocRelationCreateSerializer(data=request.data)
        ser.is_valid(raise_exception=True)
        target_id = ser.validated_data['target_doc_id']
        relation_type = ser.validated_data['relation_type']

        if target_id == source_doc.id:
            raise ValidationError({'detail': '不能关联文档自身'})

        target_doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            id=target_id,
        )

        relation, created = DocRelation.objects.get_or_create(
            source_doc=source_doc, target_doc=target_doc, relation_type=relation_type,
            defaults={'created_by': request.user},
        )
        if not created and relation.is_deleted:
            # 软删过的同类型边直接恢复，避免唯一约束冲突报错
            relation.is_deleted = False
            relation.deleted_at = None
            relation.created_by = request.user
            relation.save(update_fields=['is_deleted', 'deleted_at', 'created_by', 'updated_at'])
            created = True

        return Response(
            DocRelationSerializer(relation).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema(
    summary='删除文档关联',
    description='软删除指定文档关联边（is_deleted=1，保留历史）',
    tags=['文档关联'],
    operation_id='删除文档关联',
)
class DocRelationDeleteView(APIView):
    """删除文档关联（软删，保留历史）

    DELETE /api/knowledge/docs/{doc_id}/relations/{relation_id}/
    功能：软删除指定关联边（is_deleted=1），保留历史记录
    权限规则：
        - super_admin（超级管理员）: 可删除任意关联
        - admin（学院管理员）: 仅能删除自己上传文档的关联
    返回：{"detail": "删除成功"}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def delete(self, request, doc_id, relation_id):
        relation = get_object_or_404(
            DocRelation.objects.select_related('source_doc'),
            id=relation_id, source_doc_id=doc_id, is_deleted=False,
        )

        # 权限校验：超管全放行，其余仅允许删除自己上传文档的关联
        if request.user.role != 'super_admin' and relation.source_doc.uploader_id != request.user.id:
            raise PermissionDenied('只能删除自己上传文档的关联')

        relation.is_deleted = True
        relation.deleted_at = timezone.now()
        relation.save(update_fields=['is_deleted', 'deleted_at'])
        return Response({'detail': '删除成功'})


@extend_schema(
    summary='获取上传凭证',
    description='校验文件 MD5 去重后，签发阿里云 OSS STS 临时凭证供前端直传',
    tags=['文件上传'],
    operation_id='获取上传凭证',
)
class UploadSTSView(UploadThrottleMixin, APIView):
    """
    获取 OSS 直传 STS 凭证（含 MD5 去重检查）

    POST /api/knowledge/upload/sts/
    功能：校验文件 MD5 去重后，签发阿里云 OSS STS 临时凭证供前端直传
    参数：
        - file_name (str, required): 原始文件名
        - file_size (int, required): 文件大小（字节）
        - md5 (str, required): 文件 MD5 哈希值
    返回：
        - 重复文件: {"duplicate": true, "knowledge_doc_id": <doc.id>}
        - 正常凭证: {"oss_key": "...", "upload_url": "...", "sts_credentials": {...}, "dev_mode": false, "duplicate": false}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request):
        """处理 STS 凭证签发请求"""
        from django.core.cache import cache

        serializer = UploadSTSRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        md5_hash = serializer.validated_data['md5']
        file_name = serializer.validated_data['file_name']
        visibility = serializer.validated_data.get('visibility', 'public')

        # MD5 去重检查：私密上传必须生成独立记录，不能复用公开文档
        duplicate_doc = oss_client.check_duplicate(md5_hash) if visibility != 'private' else None
        if duplicate_doc:
            latest_doc = latest_doc_of(duplicate_doc)
            return Response({
                'duplicate': True,
                'knowledge_doc_id': duplicate_doc.id,
                'is_latest': duplicate_doc.superseded_by_id is None,
                'latest_doc_id': latest_doc.id,
            })

        # 获取 STS 临时凭证（scope 根据上传者角色自动确定）
        user = request.user
        if user.role == 'super_admin':
            scope = 'school'
            owner_id = 0
        elif user.role == 'dept_admin' and user.department_id:
            scope = 'department'
            owner_id = user.department_id
        else:
            scope = 'college'
            owner_id = user.college_id or 0
        credentials = oss_client.get_sts_credentials(file_name, scope, owner_id)

        # 记录 STS 签发时的 oss_key → user_id 归属，UploadCallback 必须核对
        # 防止把已知他人的 OSS 对象注册成自己的文档
        oss_key = credentials['oss_key']
        cache.set(
            f'sts_upload_{oss_key}',
            {'user_id': user.id, 'md5': md5_hash, 'file_name': file_name},
            timeout=1800,  # 30 分钟有效（STS 凭证本身也不会比这个长）
        )

        return Response({
            'oss_key': oss_key,
            'upload_url': credentials['upload_url'],
            'sts_credentials': credentials.get('sts_credentials'),
            'dev_mode': credentials.get('dev_mode', False),
            'duplicate': False,
        })


@extend_schema(
    summary='上传完成回调',
    description='OSS 前端直传完成后回调，创建知识文档记录',
    tags=['文件上传'],
    operation_id='上传完成回调',
)
class UploadCallbackView(UploadThrottleMixin, APIView):
    """
    OSS 上传完成回调，创建知识文档记录

    POST /api/knowledge/upload/callback/
    功能：OSS 前端直传完成后回调，校验 oss_key 安全性、MD5 去重后创建知识文档记录
    参数：
        - oss_key (str, required): OSS 对象 Key
        - title (str, optional): 文档标题（未提供时 AI 生成）
        - description (str, optional): 文档描述（未提供时 AI 生成）
        - file_name (str, required): 原始文件名
        - file_size (int, required): 文件大小（字节）
        - file_type (str, required): 文件类型
        - md5 (str, required): 文件 MD5 哈希值
        - visibility (str, default=public): 可见性（public/private）
        - college_id (int, optional): 所属学院 ID（默认取上传者学院）
        - discipline_id (int, optional): 学科方向 ID
    返回：
        - 新建成功: {"id": <doc.id>, "status": "uploaded"}
        - 重复文件: {"id": <existing_doc.id>, "status": "<status>", "duplicate": true}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request):
        """处理上传完成回调，创建文档记录"""
        from django.core.cache import cache

        serializer = UploadCallbackSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # 校验 oss_key 格式合法性（防止路径穿越攻击）
        self._validate_oss_key(data['oss_key'])

        # STS 归属校验：当前 oss_key 必须是本用户刚刚通过 STS 申请过的，
        # 防止把已知他人的 OSS 对象注册成自己的文档
        sts_info = cache.get(f'sts_upload_{data["oss_key"]}')
        if not sts_info or sts_info.get('user_id') != request.user.id:
            logger.warning(
                'OSS 回调归属校验失败 oss_key=%s user_id=%s sts_info=%s',
                data['oss_key'], request.user.id, sts_info,
            )
            raise ValidationError({'oss_key': '上传凭证已失效或无权注册该对象'})
        # 回调声明必须与 STS 签发时一致，防止换文件名/换类型绕过校验
        if sts_info.get('md5') and str(sts_info['md5']).lower() != str(data['md5']).lower():
            raise ValidationError({'md5': '文件 MD5 与上传凭证不一致'})
        if sts_info.get('file_name') and sts_info['file_name'] != data['file_name']:
            raise ValidationError({'file_name': '文件名与上传凭证不一致'})
        # 消费掉，防止同一 oss_key 被重复注册
        cache.delete(f'sts_upload_{data["oss_key"]}')

        # 校验分类关联数据合法性
        self._validate_classification(data)

        # 复核 OSS 实际对象：大小、ETag（单次 PUT 即 MD5）与文件头魔数必须与客户端声明一致，
        # 禁止仅信任客户端上报的 file_size / md5 / file_type
        from utils.file_signature import verify_file_signature
        oss_meta = oss_client.stat_object(data['oss_key'])
        if not oss_meta:
            raise ValidationError({'oss_key': '文件尚未上传成功或对象不存在'})
        if oss_meta['size'] != int(data['file_size']):
            raise ValidationError({'file_size': '文件大小与 OSS 实际对象不一致'})
        claimed_md5 = str(data['md5'] or '').strip().lower()
        if oss_meta['etag'] and oss_meta['etag'] != claimed_md5:
            raise ValidationError({'md5': '文件 MD5 与 OSS 实际对象不一致'})
        file_ext = data['file_name'].rsplit('.', 1)[-1].lower() if '.' in data['file_name'] else ''
        head = oss_client.read_object_head(data['oss_key'], 64)
        try:
            verify_file_signature(file_ext, head)
        except ValueError as exc:
            raise ValidationError({'file': str(exc)})

        # 我的专属空间：仅超管生效，文件固定校级归属且仅本人可见
        personal = bool(data.get('personal')) and request.user.role == 'super_admin'
        folder_scope = resolve_folder_scope(
            request.user,
            department_id=data.get('department_id'),
            college_id=data.get('college_id'),
            personal=personal,
        )

        # 目录归属：只允许落到当前账号可维护的目录；未传则保持待分类
        folder = None
        if data.get('folder_id'):
            folder = find_accessible_folder(data['folder_id'], folder_scope)
            if folder is None:
                raise ValidationError({'folder_id': '资料目录不存在或无权访问'})

        # 再次 MD5 去重（防止并发上传导致重复）
        # 复用已有文档必须同时满足「可见性一致」与「对当前上传者可见」，
        # 否则专属空间的私密文件会被同 MD5 的公开文档替代，或泄露他人私密文档。
        intended_visibility = 'private' if personal else data.get('visibility', 'public')
        duplicate_doc = oss_client.check_duplicate(data['md5'])
        if duplicate_doc and (
            (duplicate_doc.uploader_id == request.user.id
             and duplicate_doc.visibility == intended_visibility)
            or (intended_visibility == 'public' and duplicate_doc.visibility == 'public')
        ):
            return Response({
                'id': duplicate_doc.id,
                'status': duplicate_doc.status,
                'duplicate': True,
                'is_latest': duplicate_doc.superseded_by_id is None,
                'latest_doc_id': latest_doc_of(duplicate_doc).id,
            })

        # 创建文档记录
        # 文档归属根据上传者角色自动确定：非超管强制使用本人归属，防止跨学院/跨部门污染
        if personal:
            doc_college_id = None
            doc_department_id = None
        elif request.user.role == 'super_admin':
            doc_college_id = data.get('college_id') or None
            doc_department_id = data.get('department_id') or None
        else:
            doc_college_id = request.user.college_id
            doc_department_id = request.user.department_id

        # 审核：非超管上传必须能落到学院或部门（否则没有审核人可接）；超管上传免审
        ensure_reviewable_scope(request.user, doc_college_id, doc_department_id)
        review_status = initial_review_status(request.user)

        new_doc = KnowledgeDoc.objects.create(
            oss_key=data['oss_key'],
            title=data['title'],
            description=data.get('description', ''),
            file_name=data['file_name'],
            file_size=data['file_size'],
            file_type=normalize_file_type(data['file_type']),
            md5_hash=data['md5'],
            source_type='upload',
            uploader=request.user,
            status='uploaded',
            review_status=review_status,
            college_id=doc_college_id,
            department_id=doc_department_id,
            discipline_id=data.get('discipline_id'),
            folder=folder,
            freshness_date=data.get('publish_date'),
            visibility=intended_visibility,
        )

        # 创建关联关键词（去重：同一文档内 phrase 不重复）
        keywords = data.get('keywords', [])
        seen = set()
        for phrase in keywords:
            p = phrase.strip() if isinstance(phrase, str) else ''
            if p and p not in seen:
                seen.add(p)
                Keyword.objects.get_or_create(
                    doc=new_doc, phrase=p,
                    defaults={'match_type': 'fuzzy', 'weight': 1, 'created_by': request.user},
                )

        # 人工打标签（标签与关键词分离，标签名不存在则自动创建）
        _create_doc_tags(new_doc, _normalize_tags(request, data.get('tags', [])), request.user)

        # 审核通过后才派发解析/向量化/自动关联任务（先审后索引）
        if review_status == APPROVED:
            dispatch_index_tasks(new_doc.id)

        return Response({
            'id': new_doc.id,
            'status': new_doc.status,
        })

    @staticmethod
    def _validate_classification(data: dict) -> None:
        """校验关联数据合法性（college_id / department_id 存在性）"""
        if data.get('college_id') and not College.objects.filter(id=data['college_id']).exists():
            raise ValidationError({'college_id': '学院不存在'})
        if data.get('department_id') and not Department.objects.filter(id=data['department_id']).exists():
            raise ValidationError({'department_id': '部门不存在'})

    @staticmethod
    def _validate_oss_key(oss_key: str) -> None:
        """校验 oss_key 格式合法性，防止路径穿越攻击"""
        if '..' in oss_key:
            raise ValidationError({'oss_key': '包含非法路径字符 ".."'})
        if oss_key.startswith('/'):
            raise ValidationError({'oss_key': '不能以 "/" 开头'})
        if not oss_key.startswith('knowledge/'):
            raise ValidationError({'oss_key': 'OSS Key 格式不合法，必须以 "knowledge/" 开头'})



class TextUploadView(UploadThrottleMixin, APIView):
    """
    文本录入接口

    POST /api/knowledge/upload/text/
    功能：用户输入文本内容，后端直传 OSS 并创建知识文档记录。
          visibility 由用户选择，文档归属根据上传者角色自动确定；title/description/keywords 未提供时由 AI 自动填充。
    请求参数：
        - content (str, required): 文本内容
        - visibility (str, default=public): 可见性（public/private）
        - title (str, optional): 文档标题（未提供时 AI 自动生成）
        - description (str, optional): 文档描述（未提供时 AI 生成）
        - college_id (int, optional): 学院 ID（默认使用上传者学院ID）
        - department_id (int, optional): 部门 ID（默认使用上传者部门ID）
        - discipline_id (int, optional): 学科方向 ID
        - keywords (list[str], optional): 关键词列表（未提供时 AI 提取）
    返回：{"id": <doc.id>, "status": "uploaded", "file_name": "<title>.txt"}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [CleanJSONParser]

    def post(self, request):
        """处理文本录入请求"""
        import hashlib
        import uuid

        # 填充默认值：学院ID和部门ID默认使用上传者的
        req_data = request.data.copy()
        if 'college_id' not in req_data or req_data.get('college_id') in (None, '', 'null'):
            req_data['college_id'] = request.user.college_id
        if 'department_id' not in req_data or req_data.get('department_id') in (None, '', 'null'):
            req_data['department_id'] = request.user.department_id

        serializer = TextUploadSerializer(data=req_data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        content = data['content']

        # 校验分类关联数据合法性（复用 UploadCallbackView 的校验逻辑）
        UploadCallbackView._validate_classification(data)

        # 我的专属空间：仅超管生效，文件固定校级归属且仅本人可见
        personal = bool(data.get('personal')) and request.user.role == 'super_admin'
        folder_scope = resolve_folder_scope(
            request.user,
            department_id=data.get('department_id'),
            college_id=data.get('college_id'),
            personal=personal,
        )

        # 目录归属：只允许落到当前账号可维护的目录；未传则保持待分类
        folder = None
        if data.get('folder_id'):
            folder = find_accessible_folder(data['folder_id'], folder_scope)
            if folder is None:
                raise ValidationError({'folder_id': '资料目录不存在或无权访问'})

        # 审核前置校验：非超管上传必须能落到学院或部门，放在写 OSS 之前
        ensure_reviewable_scope(
            request.user,
            data.get('college_id') or request.user.college_id,
            data.get('department_id') or request.user.department_id,
        )

        # 判断用户是否显式传了 visibility（检查原始请求，排除序列化器默认值）
        user_provided_visibility = 'visibility' in request.data

        # AI 自动填充缺失字段
        user_title = data.get('title', '')
        user_description = data.get('description', '')
        user_keywords = data.get('keywords', [])

        needs_ai = (
            not user_title
            or not user_description
            or not user_keywords
            or not user_provided_visibility
        )
        if needs_ai:
            ai_result = _ai_classify(user_title or '', content[:2000])
            if ai_result:
                title = user_title or ai_result['title'] or '未命名文档'
                description = user_description or ai_result['description'] or ''
                keywords = user_keywords or ai_result['keywords']
                visibility = data['visibility'] if user_provided_visibility else ai_result['visibility']
            else:
                # AI 不可用降级
                title = user_title or '未命名文档'
                description = user_description
                keywords = user_keywords or []
                visibility = data['visibility']
        else:
            title = user_title
            description = user_description
            keywords = user_keywords
            visibility = data['visibility']

        title = title or '未命名文档'
        description = description or ''

        # 生成 OSS 对象 Key（根据上传者角色确定路径）
        now = datetime.now()
        if request.user.role == 'super_admin':
            oss_scope = 'school'
            owner_id = 0
        elif request.user.role == 'dept_admin' and request.user.department_id:
            oss_scope = 'department'
            owner_id = request.user.department_id
        else:
            oss_scope = 'college'
            owner_id = request.user.college_id or 0
        oss_key = f'knowledge/{oss_scope}/{owner_id}/{now:%Y-%m}/{uuid.uuid4().hex[:12]}.txt'

        # 上传文本到 OSS
        success = oss_client.upload_text(content, oss_key)

        if not success:
            return Response(
                {'detail': '文本上传到 OSS 失败，请稍后重试', 'code': ErrorCode.UPLOAD_FAILED.value},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 计算 MD5
        md5_hash = hashlib.md5(content.encode('utf-8')).hexdigest()

        # 生成 OSS 访问 URL
        oss_url = f'https://{oss_client.bucket_name}.{oss_client.endpoint}/{oss_key}'

        # 文档归属根据上传者角色自动确定；超管可按所选学院/部门显式归属
        if personal:
            doc_college_id = None
            doc_department_id = None
            visibility = 'private'
        elif request.user.role == 'super_admin':
            doc_college_id = data.get('college_id') or None
            doc_department_id = data.get('department_id') or None
        else:
            doc_college_id = data.get('college_id') or request.user.college_id
            doc_department_id = data.get('department_id') or request.user.department_id

        # 超管上传免审（approved），其余管理员上传待审核（pending）
        review_status = initial_review_status(request.user)

        # 创建 KnowledgeDoc 记录
        new_doc = KnowledgeDoc.objects.create(
            title=title,
            description=description,
            source_type='upload',
            oss_key=oss_key,
            oss_url=oss_url,
            file_name=f'{title}.txt',
            file_type='txt',
            file_size=len(content.encode('utf-8')),
            md5_hash=md5_hash,
            college_id=doc_college_id,
            department_id=doc_department_id,
            discipline_id=data.get('discipline_id'),
            folder=folder,
            uploader=request.user,
            status='uploaded',
            review_status=review_status,
            freshness_date=data.get('publish_date'),
            visibility=visibility,
        )

        # 创建关联关键词（去重：同一文档内 phrase 不重复）
        _seen = set()
        for phrase in keywords:
            p = phrase.strip() if isinstance(phrase, str) else ''
            if p and p not in _seen:
                _seen.add(p)
                Keyword.objects.get_or_create(
                    doc=new_doc, phrase=p,
                    defaults={'match_type': 'fuzzy', 'weight': 1, 'created_by': request.user},
                )

        # 人工打标签（标签与关键词分离，标签名不存在则自动创建）
        _create_doc_tags(new_doc, _normalize_tags(request, data.get('tags', [])), request.user)

        # 审核通过后才触发异步索引（切片 + 向量化），使文档可被 AI 智能问答检索
        if review_status == APPROVED:
            dispatch_index_tasks(new_doc.id)

        return Response({
            'id': new_doc.id,
            'status': new_doc.status,
            'file_name': new_doc.file_name,
            'title': new_doc.title,
            'description': new_doc.description,
            'keywords': keywords,
        })


class KnowledgeDocPreviewView(APIView):
    """
    文档内容预览接口

    GET /api/knowledge/docs/{id}/preview/
    功能：根据文件类型返回预览内容——文本类返回原文，音视频/图片/文档返回 OSS 签名预览 URL
    权限规则：
        - super_admin：可预览平台全部文档
        - admin / college_admin / dept_admin：按对应角色权限预览
        - user（普通学生）：不能直接预览单条文档，请通过 /api/chat/ask/ AI 检索
    返回格式：
        - 文本类: {"preview_type": "text", "content": "<原文>", "file_type": "txt", "file_name": "..."}
        - 音频类: {"preview_type": "url", "content": "<signed_url>", "file_type": "audio", "file_name": "..."}
        - 视频类: {"preview_type": "url", "content": "<signed_url>", "file_type": "video", "file_name": "..."}
        - 图片类: {"preview_type": "url", "content": "<signed_url>", "file_type": "image", "file_name": "..."}
        - 文档类: {"preview_type": "url", "content": "<signed_url>", "file_type": "document", "file_name": "..."}
    """
    permission_classes = [permissions.IsAuthenticated]

    # 音频扩展名
    AUDIO_TYPES = {'mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a'}
    # 视频扩展名
    VIDEO_TYPES = {'mp4', 'webm', 'mov', 'avi', 'mkv', 'flv'}
    # 图片扩展名
    IMAGE_TYPES = {'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'svg'}
    # 纯文本扩展名（返回原文）
    TEXT_TYPES = {'txt', 'md', 'html', 'csv', 'json', 'xml', 'yaml', 'yml'}

    def get(self, request, pk):
        """返回文档预览内容"""
        # 范围过滤：user 仅可预览本人上传；管理员仅限自己管理范围内文档，
        # 防止通过枚举 pk 预览其他学院/部门/私密文档
        doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.select_related('uploader'), request.user,
            ),
            id=pk,
        )

        # 私密文档二次硬限制：即使 _admin_scope_filter 放行（例如同超管本人），
        # 也统一交由 can_access_document 判定，确保 RAG / 预览 / 下载权限口径一致
        from utils.rag import can_access_document
        user_ctx = {
            'user_id': request.user.id,
            'role': getattr(request.user, 'role', 'user'),
            'college_id': getattr(request.user, 'college_id', None),
            'department_id': getattr(request.user, 'department_id', None),
        }
        if not can_access_document(user_ctx, doc, mode='preview'):
            raise PermissionDenied('无权预览该私密文档')

        ft = doc.file_type.lower() if doc.file_type else 'other'

        # 纯文本：返回原文（从 OSS 拉取）
        if ft in self.TEXT_TYPES:
            return self._text_preview(doc, ft)

        # 音频：返回签名预览 URL（前端 <audio> 播放）
        if ft in self.AUDIO_TYPES:
            return self._media_preview(doc, 'audio')

        # 视频：返回签名预览 URL（前端 <video> 播放）
        if ft in self.VIDEO_TYPES:
            return self._media_preview(doc, 'video')

        # 图片：返回签名预览 URL（前端 <img> 渲染）
        if ft in self.IMAGE_TYPES:
            return self._media_preview(doc, 'image')

        # 文档 / 其他：返回签名预览 URL
        return self._media_preview(doc, 'document')

    def _media_preview(self, doc, file_type):
        """生成签名预览 URL，供前端 <audio>/<video>/<img> 等标签使用"""
        # 阿里云 OSS 不支持 response-content-type 覆盖（400 InvalidRequest），
        # 文件 Content-Type 已在上传时写对（guess_content_type），这里不再做覆盖。
        preview_url = oss_client.get_preview_url(doc.oss_key)
        return Response({
            'preview_type': 'url',
            'content': preview_url,
            'file_type': file_type,
            'file_name': doc.file_name,
        })

    def _text_preview(self, doc, file_type):
        """从 OSS 下载文本内容并直接返回"""
        from utils.http_client import ExternalClient

        download_url = oss_client.get_download_url(doc.oss_key, expires=60)
        try:
            resp = ExternalClient.get('oss_download', download_url)
            resp.raise_for_status()
            text_content = resp.text
        except Exception as e:
            logger.error(f'预览文本下载失败 oss_key={doc.oss_key}: {e}')
            text_content = ''
        return Response({
            'preview_type': 'text',
            'content': text_content,
            'file_type': file_type,
            'file_name': doc.file_name,
        })
@extend_schema(
    summary='AI 提取发布日期',
    description='调用 LLM 从文档内容中提取发布日期 / 适用学期，写回 freshness_date',
    tags=['文件上传'],
    operation_id='AI提取发布日期',
)
class ExtractFreshnessView(APIView):
    """
    AI 提取发布日期

    POST /api/knowledge/docs/{id}/extract-freshness/
    功能：
        1. 从 OSS 下载指定文档
        2. 按文件类型抽取文本（PDF/DOCX/PPTX/XLSX/MD/TXT/HTML）
        3. 调用 DeepSeek 提取"发布日期 / 适用学期"
        4. 把结果写回 KnowledgeDoc.freshness_date
    参数：
        - id (path int, required): KnowledgeDoc 主键
        - async (query bool, default=true): true=异步（Celery）；false=同步阻塞（限调试）
    权限：
        - super_admin: 可对任意文档触发
        - admin: 仅可对自己上传的文档触发
    返回：
        - 202 Accepted: {"task_id": "...", "status": "queued", "doc_id": <int>}
          （Celery 可用时返回；celery 入队失败/未安装时自动降级为同步执行，返回 200）
        - 200 OK: 单个对象 {freshness_date, confidence, source_excerpt, raw_response}
          （async=false 显式同步 OR Celery 不可用自动降级）
    错误码：
        - 401 UNAUTHORIZED: 未登录
        - 403 PERMISSION_DENIED: 越权触发
        - 404 NOT_FOUND: 文档不存在
    注意：
        - 图片/视频/音频类型无法抽取文本，confidence='none'
        - 失败时 freshness_date 留空，前端可再次手动触发
        - celery 未安装（本地开发）时 utils.shared_task_compat 会自动同步执行任务，
          接口仍返回 200 而非 500；部署到生产前请确保 requirements.txt 中的 celery 已安装
          且 worker 正常运行
    """
    permission_classes = [IsLoginUser]

    def post(self, request, pk):
        doc = get_object_or_404(
            KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.all(), request.user,
            ),
            pk=pk,
        )

        # 权限校验：超管可对全部文档操作；其他管理角色仅限其管理范围内文档
        if request.user.role not in ('super_admin', 'admin', 'college_admin', 'dept_admin'):
            self._raise_permission_error('只有管理员可以触发 AI 日期提取')

        # 是否走异步
        run_async = request.query_params.get('async', 'true').lower() != 'false'
        if run_async:
            from .tasks import extract_freshness_task
            from utils.celery_dispatcher import safe_delay
            # safe_delay 返回 AsyncResult → Celery 入队成功；返回 None → Celery 不可用
            async_result = safe_delay(extract_freshness_task, doc.id)
            if async_result is not None:
                return Response(
                    {'task_id': async_result.id, 'status': 'queued', 'doc_id': doc.id},
                    status=status.HTTP_202_ACCEPTED,
                )
            # Celery 不可用 → 降级到同步执行

        # 同步执行（async=false 显式 OR Celery 不可用降级）
        result = extract_freshness_for_doc(doc.id)
        if result is None:
            return Response(
                {'detail': '文档不存在', 'code': ErrorCode.NOT_FOUND.value},
                status=status.HTTP_404_NOT_FOUND,
            )
        # 200 返回单个对象（按 CONVENTIONS.md 第 8 节："返回单个对象"）
        return Response({
            'freshness_date': result.freshness_date,
            'confidence': result.confidence,
            'source_excerpt': result.source_excerpt,
            'raw_response': result.raw_response,
        })


class FileUploadView(UploadThrottleMixin, APIView):
    """
    文件直传上传接口（multipart/form-data）

    POST /api/knowledge/upload/file/
    功能：接收前端上传的文件，后端存到 OSS 并创建知识文档记录。
          visibility 由用户选择，文档归属根据上传者角色自动确定；title/description/keywords 未提供时由 AI 自动填充。
    请求参数（form-data）：
        - file (file, required): 上传的文件
        - visibility (str, default=public): 可见性（public/private）
        - title (str, optional): 文档标题（默认使用文件名；AI 生成的名字作为「推荐名」返回，供用户选择）
        - description (str, optional): 文档描述（未提供时 AI 生成）
        - college_id (int, optional): 学院 ID（默认使用上传者学院ID）
        - department_id (int, optional): 部门 ID（默认使用上传者部门ID）
        - discipline_id (int, optional): 学科方向 ID
        - keywords (str, optional): JSON 数组字符串，如 '["关键词1","关键词2"]'（未提供时 AI 提取）
    返回：{"id": <doc.id>, "status": "uploaded", "file_name": "...", "title": "<原文件名>",
          "recommended_title": "<AI推荐名，可为空>", "description": "...", "keywords": [...]}
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser]

    # 可提取文本的文件类型
    TEXT_EXTRACTABLE_TYPES = {'txt', 'md', 'html', 'csv', 'json', 'xml', 'yaml', 'yml'}
    # 可用解析器提取文本的文档类型
    DOCUMENT_EXTRACTABLE_TYPES = {'pdf', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx'}

    def post(self, request):
        """处理文件上传"""
        import hashlib
        import json
        import os
        import tempfile
        import uuid

        # 填充默认值：学院ID和部门ID默认使用上传者的
        req_data = request.data.copy()
        if 'college_id' not in req_data or req_data.get('college_id') in (None, '', 'null'):
            req_data['college_id'] = request.user.college_id
        if 'department_id' not in req_data or req_data.get('department_id') in (None, '', 'null'):
            req_data['department_id'] = request.user.department_id

        serializer = FileUploadSerializer(data=req_data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        uploaded_file = data['file']

        # 校验分类关联数据合法性
        UploadCallbackView._validate_classification(data)

        # 我的专属空间：仅超管生效，文件固定校级归属且仅本人可见
        personal = bool(data.get('personal')) and request.user.role == 'super_admin'
        folder_scope = resolve_folder_scope(
            request.user,
            department_id=data.get('department_id'),
            college_id=data.get('college_id'),
            personal=personal,
        )

        # 目录归属：只允许落到当前账号可维护的目录；未传则保持待分类
        folder = None
        if data.get('folder_id'):
            folder = find_accessible_folder(data['folder_id'], folder_scope)
            if folder is None:
                raise ValidationError({'folder_id': '资料目录不存在或无权访问'})

        # 审核前置校验：非超管上传必须能落到学院或部门（否则没有审核人可接），
        # 放在 OSS 上传之前，避免白传文件。
        ensure_reviewable_scope(
            request.user,
            data.get('college_id') or request.user.college_id,
            data.get('department_id') or request.user.department_id,
        )

        # 校验文件类型
        ext = uploaded_file.name.rsplit('.', 1)[-1].lower() if '.' in uploaded_file.name else 'other'
        if ext not in ALLOWED_FILE_TYPES:
            raise ValidationError(
                {'file': f'不支持的文件类型 ".{ext}"，支持的类型：{", ".join(sorted(ALLOWED_FILE_TYPES))}'}
            )

        # 校验文件大小
        max_size = FILE_SIZE_LIMITS.get(ext, FILE_SIZE_LIMITS['other'])
        if uploaded_file.size > max_size:
            max_mb = max_size // (1024 * 1024)
            cur_mb = uploaded_file.size // (1024 * 1024)
            raise ValidationError(
                {'file': f'{ext} 文件大小不能超过 {max_mb}MB，当前大小 {cur_mb}MB'}
            )

        # 生成 OSS 对象 Key（根据上传者角色确定路径）
        now = datetime.now()
        safe_filename = f'{uuid.uuid4().hex[:12]}.{ext}'
        if request.user.role == 'super_admin':
            oss_scope = 'school'
            owner_id = 0
        elif request.user.role == 'dept_admin' and request.user.department_id:
            oss_scope = 'department'
            owner_id = request.user.department_id
        else:
            oss_scope = 'college'
            owner_id = request.user.college_id or 0
        oss_key = f'knowledge/{oss_scope}/{owner_id}/{now:%Y-%m}/{safe_filename}'

        # 读取文件二进制内容 + 计算 MD5
        file_bytes = uploaded_file.read()
        md5_hash = hashlib.md5(file_bytes).hexdigest()

        # 魔数校验：文件头必须与扩展名一致，防止改扩展名伪装类型
        from utils.file_signature import verify_file_signature
        try:
            verify_file_signature(ext, file_bytes[:64])
        except ValueError as exc:
            raise ValidationError({'file': str(exc)})

        # 上传到 OSS
        try:
            if not oss_client.bucket:
                logger.error(f'OSS Bucket 未初始化，请检查 OSS 配置')
                return Response(
                    {'detail': 'OSS 配置异常，请联系管理员', 'code': ErrorCode.OSS_CONFIG_ERROR.value},
                    status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                )

            oss_client.bucket.put_object(
                oss_key, file_bytes,
                headers={'Content-Type': guess_content_type(safe_filename)},
            )
            oss_url = f'https://{oss_client.bucket_name}.{oss_client.endpoint}/{oss_key}'
            logger.info(f'OSS 上传成功 oss_key={oss_key}, size={len(file_bytes)}')
        except oss2.exceptions.OssError as e:
            logger.error(f'OSS 服务端错误 oss_key={oss_key}: {e}')
            return Response(
                {'detail': 'OSS 服务异常，请稍后重试', 'code': ErrorCode.OSS_SERVER_ERROR.value},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )
        except Exception as e:
            logger.error(f'OSS 文件上传失败 oss_key={oss_key}: {type(e).__name__}: {e}')
            return Response(
                {'detail': '文件上传失败，请稍后重试', 'code': ErrorCode.UPLOAD_FAILED.value},
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 确定初始 title：优先用户提供 → 文件名（去扩展名）
        user_title = data.get('title', '')
        fallback_title = uploaded_file.name.rsplit('.', 1)[0] if '.' in uploaded_file.name else uploaded_file.name
        title = user_title or fallback_title
        # AI 生成的「推荐名」（默认空；AI 成功后回填，供前端展示在原文件名旁让用户选择）
        recommended_title = ''

        # 提取文本内容（用于 AI 分析）
        extracted_text = ''
        if ext in self.TEXT_EXTRACTABLE_TYPES:
            try:
                extracted_text = file_bytes.decode('utf-8', errors='replace')[:4000]
            except Exception:
                pass
        elif ext in self.DOCUMENT_EXTRACTABLE_TYPES:
            try:
                from apps.knowledge.extractor import _EXTRACTORS
                parser = _EXTRACTORS.get(ext)
                if parser:
                    fd, tmp_path = tempfile.mkstemp(suffix=f'.{ext}')
                    os.close(fd)
                    try:
                        with open(tmp_path, 'wb') as f:
                            f.write(file_bytes)
                        parsed = parser(tmp_path)
                        if parsed:
                            extracted_text = parsed[:4000]
                    except Exception as e:
                        logger.warning(f'文档文本提取失败 ({ext}): {e}')
                    finally:
                        try:
                            os.remove(tmp_path)
                        except OSError:
                            pass
            except ImportError:
                logger.warning('无法导入文档解析器，跳过文档文本提取')

        # 判断用户是否显式传了 visibility（检查原始请求，排除序列化器默认值）
        user_provided_visibility = 'visibility' in request.data

        # AI 自动填充缺失字段
        user_description = data.get('description', '')
        # multipart 兼容：前端可能以 JSON 字符串 / 重复字段 / keywords[] 等多种形式发送关键词
        raw_keywords = _normalize_keywords(request, data.get('keywords', []))

        # 空文件检测：0 字节，或文本类（直接 decode 文件字节，不依赖解析库）提取不到任何内容。
        # 文档类（pdf/docx 等）不通过「提取不到文本」判空：解析库缺失/失败同样会返回空，
        # 会把有内容的正常文档误判为「空文件」（PDF/PPT/Excel 解析库未安装时尤甚）。
        is_empty_file = (
            len(file_bytes) == 0
            or (
                ext in self.TEXT_EXTRACTABLE_TYPES
                and not extracted_text.strip()
            )
        )
        if is_empty_file:
            # 空文件跳过 AI，标题固定「空文件」，描述/关键词留空，分类保留真实格式
            title = '空文件'
            description = ''
            raw_keywords = []
            visibility = data['visibility']

        if not is_empty_file:
            needs_ai = (
                not user_title
                or not user_description
                or not raw_keywords  # 直接检查列表是否为空
                or not user_provided_visibility
            )
            if needs_ai:
                image_bytes = file_bytes if ext in IMAGE_FILE_TYPES else None
                ai_result = _ai_classify(title, extracted_text, image_bytes=image_bytes)
                if ai_result:
                    # 标题默认保留原文件名，AI 生成的名字仅作为「推荐名」返回，供前端让用户选择
                    title = user_title or fallback_title
                    recommended_title = ai_result['title'] or ''
                    description = user_description or ai_result['description'] or ''
                    visibility = data['visibility'] if user_provided_visibility else ai_result['visibility']
                    # 关键词：用户提供的优先
                    if raw_keywords:
                        pass  # 用户已提供关键词，保留
                    else:
                        raw_keywords = ai_result['keywords']
                else:
                    # AI 不可用降级
                    title = title or fallback_title
                    description = user_description
                    visibility = data['visibility']
            else:
                description = user_description
                visibility = data['visibility']

            # 二次归一：确保变量有值
            title = title or fallback_title
            description = description or ''

        # 文档归属根据上传者角色自动确定；超管可按所选学院/部门显式归属
        if personal:
            doc_college_id = None
            doc_department_id = None
            visibility = 'private'
        elif request.user.role == 'super_admin':
            doc_college_id = data.get('college_id') or None
            doc_department_id = data.get('department_id') or None
        else:
            doc_college_id = data.get('college_id') or request.user.college_id
            doc_department_id = data.get('department_id') or request.user.department_id

        # 超管上传免审（approved），其余管理员上传待审核（pending）
        review_status = initial_review_status(request.user)

        # 创建 KnowledgeDoc 记录
        new_doc = KnowledgeDoc.objects.create(
            title=title,
            description=description,
            source_type='upload',
            oss_key=oss_key,
            oss_url=oss_url,
            file_name=uploaded_file.name,
            file_type=normalize_file_type(ext),
            file_size=uploaded_file.size,
            md5_hash=md5_hash,
            college_id=doc_college_id,
            department_id=doc_department_id,
            discipline_id=data.get('discipline_id'),
            folder=folder,
            uploader=request.user,
            status='uploaded',
            review_status=review_status,
            freshness_date=data.get('publish_date'),
            visibility=visibility,
        )

        # 创建上传日志记录
        try:
            UploadLog.objects.create(
                user=request.user,
                knowledge_doc=new_doc,
                file_name=uploaded_file.name,
                file_size=uploaded_file.size,
                file_type=ext,
                college_id=data.get('college_id') or request.user.college_id,
                department_id=data.get('department_id') or request.user.department_id,
                status='success',
                ip_address=request.META.get('REMOTE_ADDR'),
                user_agent=request.META.get('HTTP_USER_AGENT', '')[:512],
            )
        except Exception as e:
            logger.error(f'创建上传日志失败: {e}')

        # 创建关联关键词（去重：同一文档内 phrase 不重复）
        _seen = set()
        for phrase in raw_keywords:
            p = phrase.strip() if isinstance(phrase, str) else ''
            if p and p not in _seen:
                _seen.add(p)
                Keyword.objects.get_or_create(
                    doc=new_doc, phrase=p,
                    defaults={'match_type': 'fuzzy', 'weight': 1, 'created_by': request.user},
                )

        # 人工打标签（标签与关键词分离，标签名不存在则自动创建）
        _create_doc_tags(new_doc, _normalize_tags(request, data.get('tags', [])), request.user)

        # 审核通过后才触发异步索引（切片 + 向量化），使文档可被 AI 智能问答检索
        # 遵循规范第 9 节：异常处理下沉到 utils 层，视图层不写 try/except
        if review_status == APPROVED:
            dispatch_index_tasks(new_doc.id)

        # 确保 raw_keywords 始终是列表（给前端返回用）
        if not isinstance(raw_keywords, list):
            raw_keywords = []

        return Response({
            'id': new_doc.id,
            'status': new_doc.status,
            'file_name': new_doc.file_name,
            'title': new_doc.title,
            'recommended_title': recommended_title,
            'description': new_doc.description,
            'keywords': raw_keywords,
        })


class BatchFileUploadView(UploadThrottleMixin, APIView):
    """
    多文件批量上传接口（multipart/form-data）

    POST /api/knowledge/upload/batch/
    功能：一次性上传多个文件，每个文件独立调用 AI 自动生成描述/关键词，
          并给出「推荐名」（标题默认保留原文件名）；文档归属根据上传者角色自动确定。
    请求参数（form-data）：
        - files (file[], required): 上传的文件列表（支持拖拽多选）
        - visibility (str, default=public): 所有文件的统一可见性（public/private）
    权限规则：IsAdminOrSuperAdmin，仅管理员及以上可上传
    返回：
        {
            "success": [{id, file_name, status, title, recommended_title, description, visibility, file_type, file_size}, ...],
            "failed": [{file_name, error}, ...],
            "total_count": N,
            "success_count": N,
            "failed_count": N
        }
    注意：
        - 单个文件失败不影响其他文件处理
        - 每个文件独立调用 AI，结果不会搞混
        - 返回顺序与上传顺序一致
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser]

    # 可提取文本的文件类型
    TEXT_EXTRACTABLE_TYPES = {'txt', 'md', 'html', 'csv', 'json', 'xml', 'yaml', 'yml'}

    def post(self, request):
        """处理多文件批量上传"""
        import hashlib
        import json
        import uuid

        # 1. 获取文件列表
        files = request.FILES.getlist('files')
        if not files:
            return Response(
                {'detail': '请至少上传一个文件', 'code': ErrorCode.VALIDATION_ERROR.value},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 2. 获取统一的可见性设置
        visibility = request.data.get('visibility', 'public')
        if visibility not in ('public', 'private'):
            visibility = 'public'

        # 2b. 统一的发布日期：批量上传时对整批文件生效（用于多版本政策冲突取最新）
        from django.utils.dateparse import parse_date
        publish_date_raw = str(request.data.get('publish_date') or '').strip()
        batch_publish_date = parse_date(publish_date_raw) if publish_date_raw else None
        if publish_date_raw and batch_publish_date is None:
            return Response(
                {'detail': '发布日期格式应为 YYYY-MM-DD', 'code': ErrorCode.VALIDATION_ERROR.value},
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 3. 根据上传者角色确定文档归属；超管可按所选学院/部门显式归属
        user = request.user
        if user.role == 'super_admin':
            doc_college_id = request.data.get('college_id') or None
            doc_department_id = request.data.get('department_id') or None
            if doc_college_id or doc_department_id:
                UploadCallbackView._validate_classification({
                    'college_id': doc_college_id,
                    'department_id': doc_department_id,
                })
            oss_scope = 'department' if doc_department_id else (
                'college' if doc_college_id else 'school'
            )
            owner_id = doc_department_id or doc_college_id or 0
        elif user.role == 'dept_admin' and user.department_id:
            doc_college_id = user.college_id
            doc_department_id = user.department_id
            oss_scope = 'department'
            owner_id = user.department_id
        else:
            doc_college_id = user.college_id
            doc_department_id = user.department_id
            oss_scope = 'college'
            owner_id = user.college_id or 0

        # 审核：非超管上传必须能落到学院或部门（否则没有审核人可接）；超管上传免审
        ensure_reviewable_scope(user, doc_college_id, doc_department_id)
        review_status = initial_review_status(user)

        # 4. 逐个处理文件
        success_results = []
        failed_results = []

        for uploaded_file in files:
            file_name = uploaded_file.name
            try:
                # 4a. 校验文件类型
                ext = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else 'other'
                if ext not in ALLOWED_FILE_TYPES:
                    failed_results.append({
                        'file_name': file_name,
                        'error': f'不支持的文件类型 ".{ext}"',
                    })
                    continue

                # 4a2. 校验文件大小
                max_size = FILE_SIZE_LIMITS.get(ext, FILE_SIZE_LIMITS['other'])
                if uploaded_file.size > max_size:
                    max_mb = max_size // (1024 * 1024)
                    cur_mb = uploaded_file.size // (1024 * 1024)
                    failed_results.append({
                        'file_name': file_name,
                        'error': f'{ext} 文件大小不能超过 {max_mb}MB，当前大小 {cur_mb}MB',
                    })
                    continue

                # 4b. 生成 OSS 对象 Key 并上传
                now = datetime.now()
                safe_filename = f'{uuid.uuid4().hex[:12]}.{ext}'
                oss_key = f'knowledge/{oss_scope}/{owner_id}/{now:%Y-%m}/{safe_filename}'

                # 读取文件二进制内容 + 计算 MD5
                file_bytes = uploaded_file.read()
                md5_hash = hashlib.md5(file_bytes).hexdigest()

                # 魔数校验：文件头必须与扩展名一致
                from utils.file_signature import verify_file_signature
                try:
                    verify_file_signature(ext, file_bytes[:64])
                except ValueError as exc:
                    failed_results.append({
                        'file_name': file_name,
                        'error': str(exc),
                    })
                    continue

                # 上传到 OSS
                if not oss_client.bucket:
                    logger.error('OSS Bucket 未初始化，批量上传中止')
                    return Response(
                        {'detail': 'OSS 配置异常，请联系管理员', 'code': ErrorCode.OSS_CONFIG_ERROR.value},
                        status=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    )

                try:
                    oss_client.bucket.put_object(
                        oss_key, file_bytes,
                        headers={'Content-Type': guess_content_type(safe_filename)},
                    )
                    oss_url = f'https://{oss_client.bucket_name}.{oss_client.endpoint}/{oss_key}'
                    logger.info(f'批量上传 OSS 成功 oss_key={oss_key}, size={len(file_bytes)}')
                except oss2.exceptions.OssError as e:
                    logger.error(f'OSS 服务端错误 oss_key={oss_key}: {e}')
                    failed_results.append({
                        'file_name': file_name,
                        'error': 'OSS 服务异常，请稍后重试',
                    })
                    continue

                # 4c. 提取文本内容用于 AI 分析
                extracted_text = ''
                if ext in self.TEXT_EXTRACTABLE_TYPES:
                    try:
                        extracted_text = file_bytes.decode('utf-8', errors='replace')[:4000]
                    except Exception:
                        pass

                # 4d. AI 自动生成描述、关键词，并给出「推荐名」；标题默认保留原文件名
                fallback_title = file_name.rsplit('.', 1)[0] if '.' in file_name else file_name
                recommended_title = ''
                if len(file_bytes) == 0:
                    # 空文件跳过 AI，标题固定「空文件」，描述/关键词留空，分类保留真实格式
                    title = '空文件'
                    description = ''
                    raw_keywords = []
                else:
                    image_bytes = file_bytes if ext in IMAGE_FILE_TYPES else None
                    ai_result = _ai_classify(fallback_title, extracted_text, image_bytes=image_bytes)
                    if ai_result:
                        title = fallback_title
                        recommended_title = ai_result.get('title') or ''
                        description = ai_result.get('description') or ''
                        raw_keywords = ai_result.get('keywords', [])
                    else:
                        # AI 不可用降级：使用文件名作为标题
                        title = fallback_title
                        description = ''
                        raw_keywords = []

                # 4e. 创建 KnowledgeDoc 记录
                new_doc = KnowledgeDoc.objects.create(
                    title=title,
                    description=description,
                    source_type='upload',
                    oss_key=oss_key,
                    oss_url=oss_url,
                    file_name=file_name,
                    file_type=normalize_file_type(ext),
                    file_size=uploaded_file.size,
                    md5_hash=md5_hash,
                    college_id=doc_college_id,
                    department_id=doc_department_id,
                    uploader=user,
                    status='uploaded',
                    review_status=review_status,
                    freshness_date=batch_publish_date,
                    visibility=visibility,
                )

                # 4f. 创建关键词（去重：同一文档内 phrase 不重复）
                _seen = set()
                for phrase in raw_keywords:
                    p = phrase.strip() if isinstance(phrase, str) else ''
                    if p and p not in _seen:
                        _seen.add(p)
                        Keyword.objects.get_or_create(
                            doc=new_doc, phrase=p,
                            defaults={'match_type': 'fuzzy', 'weight': 1, 'created_by': user},
                        )

                # 人工打标签（标签与关键词分离，标签名不存在则自动创建）
                _create_doc_tags(new_doc, _normalize_tags(request, request.data.get('tags', [])), user)

                # 4g. 创建上传日志
                try:
                    UploadLog.objects.create(
                        user=user,
                        knowledge_doc=new_doc,
                        file_name=file_name,
                        file_size=uploaded_file.size,
                        file_type=ext,
                        college_id=doc_college_id,
                        department_id=doc_department_id,
                        status='success',
                        ip_address=request.META.get('REMOTE_ADDR'),
                        user_agent=request.META.get('HTTP_USER_AGENT', '')[:512],
                    )
                except Exception as e:
                    logger.error(f'批量上传创建日志失败 file={file_name}: {e}')

                # 4g-2. 审核通过后才触发异步索引（切片 + 向量化），使文档可被 AI 智能问答检索
                if review_status == APPROVED:
                    dispatch_index_tasks(new_doc.id)

                # 4h. 记录成功
                success_results.append({
                    'id': new_doc.id,
                    'file_name': new_doc.file_name,
                    'status': new_doc.status,
                    'title': new_doc.title,
                    'recommended_title': recommended_title,
                    'description': description,
                    'visibility': new_doc.visibility,
                    'file_type': new_doc.file_type,
                    'file_size': new_doc.file_size,
                })

            except Exception as e:
                logger.error(f'批量上传文件处理失败 file={file_name}: {type(e).__name__}: {e}')
                failed_results.append({
                    'file_name': file_name,
                    'error': '文件处理失败，请稍后重试',
                })

        # 5. 返回汇总结果
        return Response({
            'success': success_results,
            'failed': failed_results,
            'total_count': len(files),
            'success_count': len(success_results),
            'failed_count': len(failed_results),
        })


def _normalize_string_list(request, field_name: str, validated_value) -> list:
    """通用字符串列表归一：兼容 JSON body 与 multipart 的多种发送格式。

    前端可能以下列任意形式发送列表字段（关键词 / 标签）：
        - 真数组（JSON body 或重复字段 field=a&field=b）
        - 单个 JSON 字符串，如 field='["a","b"]'
        - 数组命名字段 field[]=a&field[]=b

    统一归整为「去空后的字符串列表」，避免因格式不符被误判为空。

    Args:
        request: DRF Request，用于在 multipart 下回读原始字段
        field_name: 字段名（如 'keywords' / 'tags'）
        validated_value: 序列化器 ListField 解析出的值（list 或其它）

    Returns:
        规整后的字符串列表（可能为空）
    """
    import json

    candidates = []
    if isinstance(validated_value, list):
        candidates = list(validated_value)
    elif isinstance(validated_value, str) and validated_value.strip():
        candidates = [validated_value]

    # multipart 下若序列化器没接到，回读原始请求（兼容 field / field[] 两种命名）
    if not candidates and hasattr(request.data, 'getlist'):
        candidates = request.data.getlist(field_name) or request.data.getlist(f'{field_name}[]')

    # 单元素且是 JSON 数组字符串时展开，如 ['["a","b"]'] → ['a', 'b']
    if len(candidates) == 1 and isinstance(candidates[0], str):
        text = candidates[0].strip()
        if text.startswith('[') and text.endswith(']'):
            try:
                parsed = json.loads(text)
                if isinstance(parsed, list):
                    candidates = parsed
            except (json.JSONDecodeError, TypeError):
                pass

    return [str(k).strip() for k in candidates if str(k).strip()]


def _normalize_keywords(request, validated_value) -> list:
    """提取关键词字符串列表（委托通用归一），详见 _normalize_string_list。"""
    return _normalize_string_list(request, 'keywords', validated_value)


def _normalize_tags(request, validated_value) -> list:
    """提取标签名称字符串列表（委托通用归一），详见 _normalize_string_list。"""
    return _normalize_string_list(request, 'tags', validated_value)


def _create_doc_tags(doc, tag_names: list, user) -> int:
    """为文档批量打标签：标签名不存在则自动创建（全平台共享词表），重复打标幂等。

    Args:
        doc: KnowledgeDoc 实例
        tag_names: 归一后的标签名称列表
        user: 打标人

    Returns:
        实际新增的标签关联数量
    """
    from utils.rag import invalidate_tag_cache

    created_count = 0
    vocab_changed = False
    for name in tag_names:
        name = str(name).strip()
        if not name:
            continue
        tag, tag_created = Tag.objects.get_or_create(name=name)
        if tag_created:
            vocab_changed = True
        _, created = DocTag.objects.get_or_create(
            doc=doc, tag=tag, defaults={'created_by': user},
        )
        if created:
            created_count += 1
    if vocab_changed:
        invalidate_tag_cache()  # 新标签立即可被问答检索命中，不等缓存 TTL
    return created_count


def _decode_image_base64(image_str: str) -> Optional[bytes]:
    """解码前端传来的图片 base64，返回原始字节。

    支持带 / 不带 data URL 前缀（如 'data:image/jpeg;base64,...'）。空串或解码失败返回 None。
    """
    import base64
    import re

    image_str = (image_str or '').strip()
    if not image_str:
        return None
    match = re.match(r'^data:[^;]+;base64,', image_str)
    if match:
        image_str = image_str[match.end():]
    try:
        return base64.b64decode(image_str, validate=False)
    except Exception:
        return None


def _ai_classify(title: str = '', content: str = '', image_bytes: Optional[bytes] = None) -> Optional[dict]:
    """调用 LLM（视觉或文本）智能分析文档，返回 title/description/keywords/visibility。

    供 AIClassifyView、FileUploadView、TextUploadView、BatchUploadView 复用。
    - 传入 image_bytes 且 VISION_PROVIDER 配置了可用视觉模型时走视觉分支；
    - 未启用视觉（如学校文本模型无视觉能力）或视觉失败时，先本地 OCR 识别图中文字，
      再交给文本模型分类；OCR 也无文字（纯照片）时按文件名保守降级。
    视觉识别失败时回退文本分类；仍失败返回 None，调用方自行降级处理。

    Args:
        title: 文档标题（可为空字符串）
        content: 文本内容片段（可为空字符串）
        image_bytes: 图片二进制（可为 None；有值时优先视觉，未启用视觉则走 OCR + 文本）

    Returns:
        成功: {'title': str, 'description': str, 'keywords': list[str],
                'visibility': str, 'confidence': str}
        失败: None
    """
    import json
    import re

    json_schema = (
        '只返回JSON（不要markdown代码块标记）：\n'
        '{"title":"生成的标题","description":"生成的描述","keywords":["关键词1","关键词2",...],'
        '"visibility":"public|private","confidence":"high|medium|low"}'
    )

    def _parse_ai_json(raw: Optional[str]) -> Optional[dict]:
        """解析 LLM 返回的 JSON；空结果或非 JSON 返回 None（供视觉/文本分支共用）。"""
        if not raw:
            return None
        try:
            match = re.search(r'\{.*\}', raw, re.DOTALL)
            return json.loads(match.group(0)) if match else json.loads(raw)
        except (json.JSONDecodeError, AttributeError):
            logger.warning(f'LLM 返回非 JSON，跳过该分支 raw={raw[:200]!r}')
            return None

    result = None
    has_image = image_bytes is not None
    image_ocr_text = ''

    # 1) 视觉分支：仅在 VISION_PROVIDER 配置了可用视觉模型时调用。
    #    学校文本模型没有视觉能力时默认 off，避免每次图片上传都打一次必然失败的请求。
    from utils.llm import llm_client
    if has_image and llm_client.vision_available():
        vision_prompt = (
            f"你是校园知识库智能助手。这是一张上传到校园知识库的图片，请直接观察图片画面内容，完成以下任务：\n"
            f"1. 根据图片内容生成一个简洁的标题（20字以内）\n"
            f"2. 生成一段100-200字的描述，准确概括图片画面内容（禁止只写文件名或图片类型）\n"
            f"3. 提取最多5个与图片内容相关的关键词\n"
            f"4. 推荐可见性（visibility）：\n"
            f"   - public: 公开（一般资料、教学图片等）\n"
            f"   - private: 私密（涉及人事、财务、敏感信息等）\n\n"
            f"参考标题（文件名）：{title or '（未提供）'}\n\n"
            f"{json_schema}"
        )
        try:
            from utils.llm import image_bytes_to_data_url
            data_url = image_bytes_to_data_url(image_bytes)
            if data_url:
                raw = llm_client.chat_vision(vision_prompt, [data_url], temperature=0.0, max_tokens=500)
                result = _parse_ai_json(raw)
        except Exception as e:
            logger.error(f'视觉 LLM 分析失败: {e}')
        if result is None:
            logger.warning('视觉分析失败或返回非 JSON，回退文本分类')
    elif has_image:
        logger.info('视觉未启用，图片改用本地 OCR + 文本模型分类')

    # 1.5 图片本地 OCR：视觉不可用时先识别图中文字，作为文本分类依据。
    #     截图、扫描件、带文字的公告图能获得准确描述；纯照片识别不出文字则保守降级。
    if has_image and result is None and not (content or '').strip():
        try:
            from .extractor import _ocr_image_detailed
            ocr_text, ocr_error = _ocr_image_detailed(image_bytes)
            if ocr_error:
                logger.warning(f'图片 OCR 不可用，改走保守降级: {ocr_error}')
            image_ocr_text = (ocr_text or '').strip()
            # 一两个字符通常是噪点，不足以支撑分类
            if len(image_ocr_text) < 4:
                image_ocr_text = ''
        except Exception as e:
            logger.warning(f'图片 OCR 失败，改走保守降级: {e}')

    # 2) 文本分支：无图、视觉失败，或 OCR 后的兜底
    if result is None:
        effective_content = (content or '').strip() or image_ocr_text
        if has_image and not effective_content:
            # 纯照片：OCR 没有可用文字，只依据文件名做保守推断，禁止臆测画面
            text_prompt = (
                f"你是校园知识库智能助手。这是一张上传的图片，但本地 OCR 未识别出可用文字"
                f"（可能是照片、插图或纯图形）。请完成以下任务：\n"
                f"1. 根据文件名推断一个简洁的标题（20字以内），不要编造画面细节\n"
                f"2. 生成一段简短描述，明确说明这是图片资料、具体内容以原图为准\n"
                f"3. 提取最多5个与文件名相关的关键词\n"
                f"4. 推荐可见性（visibility）：public（一般资料）或 private（敏感信息）\n\n"
                f"原文件名（仅供参考）：{title or '（未提供）'}\n\n"
                f"{json_schema}"
            )
        else:
            content_label = (
                '以下是从图片中 OCR 识别出的文字'
                if (has_image and image_ocr_text and not (content or '').strip())
                else '文档内容'
            )
            text_prompt = (
                f"你是校园知识库智能助手。请根据文档信息完成以下任务：\n"
                f"1. 根据文档内容生成一个简洁的推荐标题（20字以内），不要直接照抄原文件名\n"
                f"2. 如果内容非空，生成一段100-200字的文档描述\n"
                f"3. 提取最多5个关键词\n"
                f"4. 推荐可见性（visibility）：\n"
                f"   - public: 公开（一般文档、教学资料等）\n"
                f"   - private: 私密（涉及人事、财务、敏感信息等）\n\n"
                f"原文件名（仅供参考，生成推荐标题请基于内容而非照抄文件名）：{title or '（未提供）'}\n"
                f"{content_label}：{effective_content[:2000] or '（未提供）'}\n\n"
                f"{json_schema}"
            )
        try:
            raw = llm_client.chat(
                messages=[{'role': 'user', 'content': text_prompt}],
                temperature=0.0, max_tokens=500,
            )
            result = _parse_ai_json(raw)
        except Exception as e:
            logger.error(f'LLM 分析失败: {e}')

    if result is None:
        logger.warning('LLM 分析最终失败（空结果或解析失败）')
        return None

    # 校验 AI 返回的 visibility 是否在合法范围内
    ai_visibility = result.get('visibility', 'public')
    if ai_visibility not in ('public', 'private'):
        ai_visibility = 'public'

    # 关键词归一：兼容字符串 / 数组，去空去重，最多保留 5 个
    raw_keywords = result.get('keywords') or []
    if isinstance(raw_keywords, str):
        raw_keywords = re.split(r'[,，、;；\n]', raw_keywords)
    if not isinstance(raw_keywords, (list, tuple)):
        raw_keywords = []
    ai_keywords = []
    for item in raw_keywords:
        phrase = str(item).strip()
        if phrase and phrase not in ai_keywords:
            ai_keywords.append(phrase)
        if len(ai_keywords) >= AI_KEYWORD_LIMIT:
            break

    return {
        'title': result.get('title', '') or title or '未命名文档',
        'description': result.get('description', ''),
        'keywords': ai_keywords,
        'visibility': ai_visibility,
        'confidence': result.get('confidence', 'medium'),
    }


def _ai_auto_link_relations(doc, limit: int = 100) -> int:
    """AI 自动关联：分析文档并从「上传者可浏览范围的公开文档」中挑选相关项，直接创建有向关联边。

    候选池 = 上传者可浏览范围内、visibility='public' 的文档，排除文档自身与已关联目标，
    按最近上传取前 limit 条；LLM 按 ID 挑选相关项并给出关联类型，直接落成 DocRelation 边。
    用户无需（也不应）手动选择目标文档，关联由 AI 静默完成。LLM 不可用/解析失败时返回 0。

    Args:
        doc: 源文档（其 uploader 决定候选池范围）
        limit: 送入 LLM 的候选数量上限（控制 prompt 长度与调用成本）

    Returns:
        实际新建的关联边数量
    """
    import json
    import re

    uploader = doc.uploader
    if uploader is None:
        return 0

    # 已关联目标先排除，避免重复建边
    existing_target_ids = set(
        doc.outgoing_relations.filter(is_deleted=False).values_list('target_doc_id', flat=True)
    )
    candidates = list(
        KnowledgeDocListView._admin_scope_filter(KnowledgeDoc.objects.all(), uploader)
        .filter(visibility='public')
        .exclude(id=doc.id)
        .exclude(id__in=existing_target_ids)
        .order_by('-created_at')[:limit]
    )
    if not candidates:
        return 0

    id_to_doc = {c.id: c for c in candidates}
    candidate_lines = '\n'.join(f'{c.id}. {c.title}' for c in candidates)

    keyword_phrases = list(doc.keywords.values_list('phrase', flat=True)[:10])
    source_desc = (
        f"标题：{doc.title}\n"
        f"描述：{(doc.description or '')[:500]}\n"
        f"关键词：{'、'.join(keyword_phrases) or '（无）'}"
    )
    relation_types = ' / '.join(f'{k}={v}' for k, v in DocRelation.RELATION_TYPE_CHOICES)

    prompt = (
        f"你是校园知识库的关联助手。请从下面的候选文档列表中，为「源文档」挑选最相关的若干文档，"
        f"并判断关联类型。\n\n"
        f"源文档：\n{source_desc}\n\n"
        f"候选文档（编号. 标题）：\n{candidate_lines}\n\n"
        f"关联类型只能从以下取值中选择：{relation_types}\n"
        f"只返回 JSON（不要 markdown 代码块标记），格式为：\n"
        f'[{{"target_doc_id": 编号, "relation_type": "supplement"}}]\n'
        f"最多关联 10 个；若无明显相关文档，返回空数组 []。"
    )

    raw = None
    try:
        from utils.llm import llm_client
        raw = llm_client.chat(
            messages=[{'role': 'user', 'content': prompt}],
            temperature=0.0, max_tokens=800,
        )
    except Exception as e:
        logger.error(f'AI 自动关联失败: {e}')
        return 0

    if not raw:
        return 0
    try:
        match = re.search(r'\[.*\]', raw, re.DOTALL)
        parsed = json.loads(match.group(0)) if match else json.loads(raw)
    except (json.JSONDecodeError, AttributeError):
        logger.warning(f'AI 自动关联返回非 JSON raw={raw[:200]!r}')
        return 0
    if not isinstance(parsed, list):
        return 0

    valid_types = {c[0] for c in DocRelation.RELATION_TYPE_CHOICES}
    created_count = 0
    for item in parsed:
        if not isinstance(item, dict):
            continue
        try:
            target_id = int(item.get('target_doc_id'))
        except (TypeError, ValueError):
            continue
        target = id_to_doc.get(target_id)
        if target is None or target.id == doc.id:
            continue  # 丢弃 LLM 编造/越权 ID 与自关联
        relation_type = item.get('relation_type', 'supplement')
        if relation_type not in valid_types:
            relation_type = 'supplement'
        _, created = DocRelation.objects.get_or_create(
            source_doc=doc,
            target_doc=target,
            relation_type=relation_type,
            defaults={'created_by': uploader},
        )
        if created:
            created_count += 1
    return created_count


class AIClassifyView(APIView):
    """
    AI 智能分析推荐

    POST /api/knowledge/upload/ai-classify/
    功能：接收文件标题和内容片段，调用 LLM 分析并返回推荐的标题、描述和关键词
    请求参数：
        - title (str, optional): 文件标题（为空时 AI 根据内容自动生成）
        - content (str, optional): 文本内容片段（建议前 2000 字）
    返回：
        {
            "title": "AI生成的标题",
            "description": "AI生成的描述",
            "keywords": ["关键词1", "关键词2", ...],
            "visibility": "public",
            "confidence": "high"
        }
    """
    permission_classes = [permissions.IsAuthenticated, IsAdminOrSuperAdmin]

    def post(self, request):
        """AI 分析文档并推荐元数据"""
        serializer = AIClassifySerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        title = data.get('title', '')
        content = data.get('content', '')
        image_bytes = _decode_image_base64(data.get('image', ''))

        # 调用公共 AI 分析函数（有图走视觉，无图走文本）
        ai_result = _ai_classify(title, content, image_bytes=image_bytes)

        if ai_result is None:
            return Response(
                {'detail': 'AI 服务暂时不可用，请手动填写信息', 'code': ErrorCode.AI_UNAVAILABLE.value},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )

        return Response({
            'title': ai_result['title'],
            'description': ai_result['description'],
            'keywords': ai_result['keywords'],
            'visibility': ai_result['visibility'],
            'confidence': ai_result['confidence'],
        })

