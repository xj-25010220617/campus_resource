from rest_framework import serializers

from .models import (
    DocRelation, DocTag, DocVersionCandidate, KnowledgeDoc, KnowledgeDocReview, Keyword, Tag,
)
from utils.oss import oss_client
from utils.timefmt import format_business_time


class KnowledgeDocSerializer(serializers.ModelSerializer):
    """知识文档详情序列化器"""

    # 关联字段展平（只读）
    discipline_name = serializers.CharField(source='discipline.name', read_only=True)
    category_name = serializers.CharField(source='category.name', read_only=True)
    college_name = serializers.CharField(source='college.name', read_only=True)
    folder_name = serializers.CharField(source='folder.name', read_only=True, default='')
    uploader_name = serializers.CharField(source='uploader.username', read_only=True)
    reviewer_name = serializers.CharField(
        source='reviewer.username', read_only=True, default='',
    )

    # 下载：带原始文件名的签名附件 URL（下载文件名与上传时一致，见 oss.get_download_url）
    download_url = serializers.SerializerMethodField()
    # 预览：签名 URL（无 Content-Disposition，浏览器内联显示 PDF/图片/音视频）
    oss_url = serializers.SerializerMethodField()
    # 真实扩展名（docx/pptx/jpg…），由 file_name 解析，见 get_file_ext
    file_ext = serializers.SerializerMethodField()
    # 业务时区展示值，避免前端各自处理时区
    created_at_display = serializers.SerializerMethodField()
    indexed_at_display = serializers.SerializerMethodField()
    # 标签与关联图谱（文件网），详情页懒加载
    tags = serializers.SerializerMethodField()
    relations = serializers.SerializerMethodField()
    # 新旧版本：is_latest=false 表示已被新版本替代（仅保留浏览，不参与问答检索）
    is_latest = serializers.SerializerMethodField()
    superseded_by_title = serializers.SerializerMethodField()

    class Meta:
        model = KnowledgeDoc
        fields = [
            'id', 'title', 'description', 'visibility', 'source_type', 'source_url',
            'oss_key', 'oss_url', 'download_url', 'file_name', 'file_type', 'file_ext', 'file_size',
            'md5_hash', 'page_count',
            'discipline', 'discipline_name',
            'category', 'category_name',
            'folder', 'folder_name',
            'college', 'college_name',
            'uploader', 'uploader_name',
            'status', 'index_error', 'index_attempts', 'index_started_at', 'failed_at',
            'review_status', 'reviewer', 'reviewer_name', 'reviewed_at', 'review_comment',
            'chunk_count', 'is_sensitive', 'sensitive_checked',
            'freshness_date',
            'is_latest', 'superseded_by', 'superseded_by_title', 'superseded_at',
            'created_at', 'created_at_display', 'updated_at',
            'indexed_at', 'indexed_at_display',
            'tags', 'relations',
        ]
        read_only_fields = [
            'id', 'source_type', 'source_url', 'visibility',
            'oss_key', 'file_name', 'file_type', 'file_size', 'md5_hash',
            'page_count', 'uploader', 'status',
            'review_status', 'reviewer', 'reviewed_at', 'review_comment',
            'is_sensitive', 'sensitive_checked', 'freshness_date',
            'college', 'department', 'discipline', 'category',
            'chunk_count', 'created_at', 'updated_at', 'indexed_at',
            'index_error', 'index_attempts', 'index_started_at', 'failed_at',
            'folder', 'superseded_by', 'superseded_at',
        ]

    def _user_context(self):
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if user is None or not user.is_authenticated:
            return {}
        return {
            'user_id': user.id,
            'role': getattr(user, 'role', 'user'),
            'college_id': getattr(user, 'college_id', None),
            'department_id': getattr(user, 'department_id', None),
        }

    def get_download_url(self, obj) -> str:
        """带原始文件名的签名下载 URL（附件下载）。

        私密文档（visibility=private）仅上传者本人与 super_admin 可下载；
        签名有效期缩短为 1 小时，防止链接被二次分享后脱离系统权限。
        """
        from utils.rag import can_access_document
        if not obj.oss_key:
            return ''
        if not can_access_document(self._user_context(), obj, mode='download'):
            return ''
        return oss_client.get_download_url(
            obj.oss_key, expires=3600, file_name=obj.file_name,
        )

    def get_oss_url(self, obj) -> str:
        """签名预览 URL（无 attachment，浏览器内联显示）。

        与下载完全同权限口径——私密文档不会因为走预览路径而泄露；
        签名有效期同样缩短为 1 小时。HTML/SVG 不提供内联预览地址，仅允许下载。
        """
        from utils.rag import can_access_document
        if not obj.oss_key:
            return ''
        if get_file_ext(obj.file_name, obj.file_type).lower() in ('html', 'htm', 'svg'):
            return ''
        if not can_access_document(self._user_context(), obj, mode='preview'):
            return ''
        return oss_client.get_preview_url(obj.oss_key, expires=3600)

    def get_file_ext(self, obj) -> str:
        """真实扩展名（docx/pptx/jpg…）"""
        return get_file_ext(obj.file_name, obj.file_type)

    def get_created_at_display(self, obj) -> str:
        return format_business_time(obj.created_at)

    def get_indexed_at_display(self, obj) -> str:
        return format_business_time(obj.indexed_at)

    def get_tags(self, obj) -> list:
        """文档标签（人工打标，与关键词分离）"""
        return DocTagSerializer(
            obj.doc_tags.select_related('tag').order_by('id'), many=True,
        ).data

    def get_relations(self, obj) -> list:
        """文档对外关联（文件网出边，含目标文档标题）"""
        return DocRelationSerializer(
            obj.outgoing_relations.filter(is_deleted=False)
            .select_related('target_doc').order_by('-created_at'),
            many=True,
        ).data

    def get_is_latest(self, obj) -> bool:
        """是否为当前最新版（被新版本替代后为 False，问答检索不再召回）"""
        return obj.superseded_by_id is None

    def get_superseded_by_title(self, obj) -> str:
        return obj.superseded_by.title if obj.superseded_by_id else ''


_DOC_EDITABLE_FIELDS = ('title', 'description', 'discipline', 'category', 'freshness_date')


class KnowledgeDocUpdateSerializer(KnowledgeDocSerializer):
    """文档元数据编辑序列化器。

    仅允许修改标题、描述、学科方向、资源类型、内容截止日期；
    审核状态、归属、可见性、状态、敏感标记等只能由审核/管理流程修改。
    序列化输出仍沿用详情结构，避免编辑接口响应字段缺失。
    """

    class Meta(KnowledgeDocSerializer.Meta):
        read_only_fields = [
            field for field in KnowledgeDocSerializer.Meta.fields
            if field not in _DOC_EDITABLE_FIELDS
        ]


class DocVersionCandidateSerializer(serializers.ModelSerializer):
    """版本候选序列化器：供上传者确认"新版是否替代旧版"时查看判定依据"""
    new_doc_title = serializers.CharField(source='new_doc.title', read_only=True)
    new_doc_file_name = serializers.CharField(source='new_doc.file_name', read_only=True)
    new_doc_created_at = serializers.DateTimeField(source='new_doc.created_at', read_only=True)
    old_doc_title = serializers.CharField(source='old_doc.title', read_only=True)
    old_doc_file_name = serializers.CharField(source='old_doc.file_name', read_only=True)
    old_doc_created_at = serializers.DateTimeField(source='old_doc.created_at', read_only=True)

    class Meta:
        model = DocVersionCandidate
        fields = [
            'id', 'new_doc', 'new_doc_title', 'new_doc_file_name', 'new_doc_created_at',
            'old_doc', 'old_doc_title', 'old_doc_file_name', 'old_doc_created_at',
            'confidence', 'signals', 'reason', 'status',
            'decided_by', 'decided_at', 'created_at',
        ]
        read_only_fields = fields


class KnowledgeDocListSerializer(serializers.ModelSerializer):
    """知识文档列表序列化器（简化版，用于列表页展示）"""

    college_name = serializers.CharField(source='college.name', read_only=True)
    # 文档归属（供超级管理员按部门树筛选；与上传者所属学院/部门区分）
    college_id = serializers.IntegerField(read_only=True)
    department_id = serializers.IntegerField(read_only=True)
    department_name = serializers.CharField(
        source='department.name', read_only=True, default='',
    )
    discipline_name = serializers.CharField(source='discipline.name', read_only=True)
    folder_name = serializers.CharField(source='folder.name', read_only=True, default='')
    uploader_name = serializers.CharField(source='uploader.username', read_only=True)
    reviewer_name = serializers.CharField(
        source='reviewer.username', read_only=True, default='',
    )
    uploader_college_name = serializers.CharField(
        source='uploader.college.name', read_only=True, default='',
    )
    uploader_department_name = serializers.CharField(
        source='uploader.department.name', read_only=True, default='',
    )
    # 真实扩展名（docx/pptx/jpg…），由 file_name 解析，见 get_file_ext
    file_ext = serializers.SerializerMethodField()
    created_at_display = serializers.SerializerMethodField()
    indexed_at_display = serializers.SerializerMethodField()
    # 文档标签（人工打标）：列表页仅回显 {id, name}，供前端渲染标签徽章
    tags = serializers.SerializerMethodField()
    # 新旧版本：is_latest=false 表示已被新版本替代；列表默认隐藏，可按需展示
    is_latest = serializers.SerializerMethodField()
    superseded_by = serializers.PrimaryKeyRelatedField(read_only=True)
    superseded_by_title = serializers.SerializerMethodField()

    class Meta:
        model = KnowledgeDoc
        fields = [
            'id', 'title', 'file_name', 'file_type', 'file_ext', 'file_size', 'status',
            'index_error', 'index_attempts', 'index_started_at', 'failed_at',
            'review_status', 'reviewer_name', 'reviewed_at', 'review_comment',
            'visibility', 'folder', 'folder_name',
            'college_id', 'college_name', 'department_id', 'department_name',
            'discipline_name', 'uploader_name',
            'uploader_college_name', 'uploader_department_name',
            'chunk_count', 'created_at', 'created_at_display',
            'indexed_at', 'indexed_at_display', 'tags',
            'is_latest', 'superseded_by', 'superseded_by_title', 'superseded_at',
        ]

    def get_file_ext(self, obj) -> str:
        """真实扩展名（docx/pptx/jpg…）"""
        return get_file_ext(obj.file_name, obj.file_type)

    def get_created_at_display(self, obj) -> str:
        return format_business_time(obj.created_at)

    def get_indexed_at_display(self, obj) -> str:
        return format_business_time(obj.indexed_at)

    def get_tags(self, obj) -> list:
        """文档标签（人工打标）：列表页仅回显 {id, name}，供前端渲染标签徽章/点击筛选"""
        return [{'id': t.tag_id, 'name': t.tag.name} for t in obj.doc_tags.all()]

    def get_is_latest(self, obj) -> bool:
        """是否为当前最新版"""
        return obj.superseded_by_id is None

    def get_superseded_by_title(self, obj) -> str:
        return obj.superseded_by.title if obj.superseded_by_id else ''


# 文件大小限制常量（字节）
FILE_SIZE_LIMITS = {
    # 文档类
    'pdf': 50 * 1024 * 1024,                          # PDF — 50MB（多页扫描件/图纸）
    'doc': 30 * 1024 * 1024, 'docx': 30 * 1024 * 1024,  # Word — 30MB
    'xls': 30 * 1024 * 1024, 'xlsx': 30 * 1024 * 1024,  # Excel — 30MB
    'ppt': 50 * 1024 * 1024, 'pptx': 50 * 1024 * 1024,  # PPT — 50MB（含高清图汇报）
    'txt': 50 * 1024 * 1024, 'md': 50 * 1024 * 1024, 'html': 50 * 1024 * 1024,
    'csv': 30 * 1024 * 1024,                          # CSV 表格 — 30MB（名单/数据导出）
    # 图片类 — 30MB（相机原图可放宽至此档）
    'png': 30 * 1024 * 1024, 'jpg': 30 * 1024 * 1024, 'jpeg': 30 * 1024 * 1024,
    'gif': 30 * 1024 * 1024, 'webp': 30 * 1024 * 1024,
    'bmp': 30 * 1024 * 1024, 'tiff': 30 * 1024 * 1024, 'tif': 30 * 1024 * 1024,
    # 压缩包 — 80MB（多文件打包场景）
    'zip': 80 * 1024 * 1024, 'rar': 80 * 1024 * 1024, '7z': 80 * 1024 * 1024,
    # 音频类 — 50MB
    'mp3': 50 * 1024 * 1024, 'wav': 50 * 1024 * 1024, 'ogg': 50 * 1024 * 1024,
    'flac': 50 * 1024 * 1024, 'aac': 50 * 1024 * 1024, 'm4a': 50 * 1024 * 1024,
    'amr': 50 * 1024 * 1024,
    # 视频类 — 500MB
    'mp4': 500 * 1024 * 1024, 'webm': 500 * 1024 * 1024, 'mov': 500 * 1024 * 1024,
    'avi': 500 * 1024 * 1024, 'mkv': 500 * 1024 * 1024, 'flv': 500 * 1024 * 1024,
    'm4v': 500 * 1024 * 1024,
    # 设计源文件 / 3D 模型 / 电子书 / Publisher（二进制附件，归 other 类别）
    'psd': 100 * 1024 * 1024, 'ai': 100 * 1024 * 1024,    # 设计源文件 — 100MB
    'stl': 200 * 1024 * 1024, 'obj': 200 * 1024 * 1024, 'fbx': 200 * 1024 * 1024,  # 3D 模型 — 200MB
    'epub': 50 * 1024 * 1024, 'pub': 50 * 1024 * 1024,    # 电子书 / Publisher — 50MB
    # 其他 — 50MB
    'other': 50 * 1024 * 1024,
}

# 允许上传的文件类型白名单
ALLOWED_FILE_TYPES = {
    # 文档类
    'pdf', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx',
    'txt', 'md', 'html',
    # 表格（纯文本，可索引）
    'csv',
    # 图片类
    'png', 'jpg', 'jpeg', 'gif', 'webp', 'bmp', 'tiff', 'tif',
    # 音频类
    'mp3', 'wav', 'ogg', 'flac', 'aac', 'm4a', 'amr',
    # 视频类
    'mp4', 'webm', 'mov', 'avi', 'mkv', 'flv', 'm4v',
    # 压缩包类
    'zip', 'rar', '7z',
    # 设计源文件 / 3D 模型 / 电子书 / Publisher（二进制附件，归 other）
    'psd', 'ai', 'stl', 'obj', 'fbx', 'epub', 'pub',
    # 其他（兜底）
    'other',
}


def _validate_file_size(file_size: int, file_type: str) -> None:
    """校验文件大小是否在允许范围内，超限抛出 ValidationError"""
    ft = (file_type or 'other').lower()
    max_size = FILE_SIZE_LIMITS.get(ft, FILE_SIZE_LIMITS['other'])
    if file_size > max_size:
        max_mb = max_size // (1024 * 1024)
        cur_mb = file_size // (1024 * 1024)
        raise serializers.ValidationError(
            f'{ft} 文件大小不能超过 {max_mb}MB，当前大小 {cur_mb}MB'
        )


def _validate_file_type(file_type: str) -> None:
    """校验文件类型是否在允许范围内，不支持则抛出 ValidationError"""
    ft = (file_type or 'other').lower()
    if ft not in ALLOWED_FILE_TYPES:
        raise serializers.ValidationError(
            f'不支持的文件类型 "{ft}"，支持的类型：{", ".join(sorted(ALLOWED_FILE_TYPES))}'
        )


# 扩展名 → 文件类型类别映射（与 KnowledgeDoc.FILE_TYPE_CHOICES 对齐）
# KnowledgeDoc.file_type 实际存储「类别」（video/image/audio/pdf/doc/…），
# 而上传时前端/文件名拿到的是「扩展名」（mp4/jpg/docx/…），此处统一归一化。
EXT_TO_FILE_TYPE = {
    # 文档类
    'doc': 'doc', 'docx': 'doc',
    'ppt': 'ppt', 'pptx': 'ppt',
    'xls': 'xls', 'xlsx': 'xls',
    'csv': 'xls',
    'pdf': 'pdf',
    'md': 'md', 'txt': 'txt',
    'html': 'html', 'htm': 'html',
    # 图片类
    'png': 'image', 'jpg': 'image', 'jpeg': 'image',
    'gif': 'image', 'webp': 'image', 'bmp': 'image',
    'tiff': 'image', 'tif': 'image',
    # 音频类
    'mp3': 'audio', 'wav': 'audio', 'ogg': 'audio',
    'flac': 'audio', 'aac': 'audio', 'm4a': 'audio', 'amr': 'audio',
    # 视频类
    'mp4': 'video', 'webm': 'video', 'mov': 'video',
    'avi': 'video', 'mkv': 'video', 'flv': 'video', 'm4v': 'video',
    # 压缩包（归档类归入 other）
    'zip': 'other', 'rar': 'other', '7z': 'other',
    # 设计源文件 / 3D 模型 / 电子书 / Publisher（二进制附件，归 other）
    'psd': 'other', 'ai': 'other',
    'stl': 'other', 'obj': 'other', 'fbx': 'other',
    'epub': 'other', 'pub': 'other',
}


def normalize_file_type(file_type: str) -> str:
    """将文件类型归一化为 KnowledgeDoc.FILE_TYPE_CHOICES 中的类别。

    兼容两种入参（幂等）：
    - 已是类别（video/image/audio/pdf/doc/…）→ 原样返回
    - 扩展名（mp4/avi/mkv/docx/jpg/…）→ 映射到对应类别
    未知扩展名兜底为 'other'。
    """
    ft = (file_type or 'other').strip().lower()
    if ft in dict(KnowledgeDoc.FILE_TYPE_CHOICES):
        return ft
    return EXT_TO_FILE_TYPE.get(ft, 'other')


def get_file_ext(file_name: str, file_type: str) -> str:
    """从原始文件名解析真实扩展名（docx/pptx/xlsx/jpg…）。

    KnowledgeDoc.file_type 存的是归一化后的「类别」（docx → doc、jpg → image），
    真实扩展名只在 file_name 里，此函数把它还原出来供展示用。

    无法解析时（爬虫来源等 file_name 无后缀，或后缀明显不是扩展名，
    如「会议记录.2026」）兜底返回 file_type 类别码，保证字段非空。
    """
    name = (file_name or '').strip()
    if '.' in name:
        ext = name.rsplit('.', 1)[-1].strip().lower()
        # 形如扩展名：字母数字、非纯数字、长度合理
        if ext and ext.isalnum() and not ext.isdigit() and len(ext) <= 16:
            return ext
    return (file_type or 'other').strip().lower()


# 图片类扩展名集合（由 EXT_TO_FILE_TYPE 派生，单一数据源，随映射自动同步）
IMAGE_FILE_TYPES = {ext for ext, cat in EXT_TO_FILE_TYPE.items() if cat == 'image'}


class UploadSTSRequestSerializer(serializers.Serializer):
    """获取OSS上传凭证请求参数"""

    file_name = serializers.CharField(max_length=256, help_text='原始文件名')
    file_size = serializers.IntegerField(min_value=0, help_text='文件大小（字节）')
    file_type = serializers.CharField(
        max_length=16, default='other', help_text='文件类型（用于大小限制校验）',
    )
    md5 = serializers.CharField(max_length=32, help_text='文件MD5哈希值')
    visibility = serializers.ChoiceField(
        choices=['public', 'private'], required=False, default='public',
        help_text='可见性：私密上传不做 MD5 秒传复用',
    )

    def validate_file_size(self, value):
        _validate_file_size(value, self.initial_data.get('file_type', 'other'))
        return value

    def validate_file_type(self, value):
        _validate_file_type(value)
        return value


class UploadCallbackSerializer(serializers.Serializer):
    """OSS上传完成回调请求参数"""

    oss_key = serializers.CharField(max_length=512, help_text='OSS对象Key')
    title = serializers.CharField(
        max_length=512, required=False, default='',
        help_text='文档标题（可选，未提供时由 AI 生成）',
    )
    description = serializers.CharField(
        default='', allow_blank=True, help_text='文档描述（可选，未提供时 AI 生成）',
    )
    publish_date = serializers.DateField(
        required=False, allow_null=True,
        help_text='文档发布日期（用于多版本政策冲突时以最新版本为准）',
    )
    file_name = serializers.CharField(max_length=256, help_text='原始文件名')
    file_size = serializers.IntegerField(min_value=0, help_text='文件大小（字节）')
    file_type = serializers.CharField(max_length=16, help_text='文件类型（pdf/doc/ppt/xls/image/video/audio/md/txt/html/other）')
    md5 = serializers.CharField(max_length=32, help_text='文件MD5哈希值')
    college_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属学院ID（默认取上传者学院）')
    department_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属部门ID（默认取上传者部门）')
    discipline_id = serializers.IntegerField(required=False, allow_null=True, help_text='学科方向ID（可选）')
    folder_id = serializers.IntegerField(required=False, allow_null=True, help_text='资料目录ID（可选，为空表示待分类）')
    personal = serializers.BooleanField(
        required=False, default=False,
        help_text='是否归入我的专属空间（仅超级管理员生效，文件仅本人可见）',
    )
    keywords = serializers.ListField(
        child=serializers.CharField(), required=False, default=list,
        help_text='关键词列表（可选，未提供时 AI 提取）',
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False, default=list,
        help_text='标签名称列表（可选，人工打标，与关键词分离）',
    )
    visibility = serializers.ChoiceField(
        choices=['public', 'private'],
        default='public',
        help_text='可见性（public:公开 / private:私密），默认 public',
    )

    def validate_file_size(self, value):
        _validate_file_size(value, self.initial_data.get('file_type', 'other'))
        return value

    def validate_file_type(self, value):
        _validate_file_type(value)
        return value


class KeywordSerializer(serializers.ModelSerializer):
    """关键词序列化器"""

    created_by_name = serializers.CharField(source='created_by.username', read_only=True)

    class Meta:
        model = Keyword
        fields = [
            'id', 'phrase', 'match_type', 'weight',
            'created_by_name', 'created_at',
        ]
        read_only_fields = ['id', 'created_by_name', 'created_at']


class KeywordCreateSerializer(serializers.Serializer):
    """创建关键词请求参数"""

    phrase = serializers.CharField(max_length=256, help_text='关键词或关键语句')
    match_type = serializers.CharField(
        max_length=16, default='fuzzy',
        help_text='匹配类型（exact:精确匹配 / fuzzy:模糊匹配 / semantic:语义关联）',
    )
    weight = serializers.IntegerField(
        default=1, min_value=1, max_value=10,
        help_text='权重(1-10)，越高检索时越优先',
    )


class TagSerializer(serializers.ModelSerializer):
    """标签序列化器（标签字典，全平台共享）"""

    class Meta:
        model = Tag
        fields = ['id', 'name', 'created_at']
        read_only_fields = ['id', 'created_at']


class DocTagSerializer(serializers.ModelSerializer):
    """文档-标签关联序列化器（展平标签名）"""

    tag_id = serializers.IntegerField(read_only=True)
    tag_name = serializers.CharField(source='tag.name', read_only=True)

    class Meta:
        model = DocTag
        fields = ['id', 'tag_id', 'tag_name', 'created_at']
        read_only_fields = ['id', 'tag_id', 'tag_name', 'created_at']


class DocRelationSerializer(serializers.ModelSerializer):
    """文档关联序列化器（展平目标文档摘要）"""

    source_doc_id = serializers.IntegerField(read_only=True)
    target_doc_id = serializers.IntegerField(read_only=True)
    target_doc_title = serializers.CharField(source='target_doc.title', read_only=True)
    relation_type_name = serializers.CharField(source='get_relation_type_display', read_only=True)

    class Meta:
        model = DocRelation
        fields = [
            'id', 'source_doc_id', 'target_doc_id', 'target_doc_title',
            'relation_type', 'relation_type_name', 'created_at',
        ]
        read_only_fields = [
            'id', 'source_doc_id', 'target_doc_id', 'target_doc_title',
            'relation_type_name', 'created_at',
        ]


class DocRelationCreateSerializer(serializers.Serializer):
    """手动创建文档关联的请求参数"""

    target_doc_id = serializers.IntegerField(min_value=1, help_text='目标文档 ID')
    relation_type = serializers.ChoiceField(
        choices=DocRelation.RELATION_TYPE_CHOICES, default='supplement',
        help_text='关联类型：prerequisite/supplement/same_course/citation/replaces',
    )


class DocTagCreateSerializer(serializers.Serializer):
    """批量打标签请求参数"""

    names = serializers.ListField(
        child=serializers.CharField(max_length=64),
        min_length=1, max_length=20,
        help_text='标签名称列表（不存在则自动创建）',
    )


def _sanitize_content(value: str) -> str:
    """清理文本内容中的控制字符，防止 JSON 解析错误"""
    # 移除不可见的控制字符（保留换行符和制表符）
    import re
    # 移除 ASCII 控制字符（0x00-0x1F），但保留换行符(0x0A)、回车符(0x0D)、制表符(0x09)
    cleaned = re.sub(r'[\x00-\x08\x0B\x0C\x0E-\x1F\x7F]', '', value)
    return cleaned


class TextUploadSerializer(serializers.Serializer):
    """管理员手动录入文本请求参数"""

    title = serializers.CharField(
        max_length=512, required=False, default='',
        help_text='文档标题（可选，未提供时由 AI 自动生成）',
    )
    content = serializers.CharField(help_text='文本内容', validators=[_sanitize_content])
    description = serializers.CharField(
        default='', allow_blank=True, help_text='文档描述（可选，未提供时 AI 生成）',
    )
    publish_date = serializers.DateField(
        required=False, allow_null=True,
        help_text='文档发布日期（用于多版本政策冲突时以最新版本为准）',
    )
    college_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属学院ID（默认取上传者学院）')
    department_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属部门ID（默认取上传者部门）')
    discipline_id = serializers.IntegerField(required=False, allow_null=True, help_text='学科方向ID（可选）')
    folder_id = serializers.IntegerField(required=False, allow_null=True, help_text='资料目录ID（可选，为空表示待分类）')
    personal = serializers.BooleanField(
        required=False, default=False,
        help_text='是否归入我的专属空间（仅超级管理员生效，文件仅本人可见）',
    )
    keywords = serializers.ListField(
        child=serializers.CharField(), required=False, default=list,
        help_text='关键词列表（可选，未提供时 AI 提取）',
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False, default=list,
        help_text='标签名称列表（可选，人工打标，与关键词分离）',
    )
    visibility = serializers.ChoiceField(
        choices=['public', 'private'],
        default='public',
        help_text='可见性（public:公开 / private:私密），默认 public',
    )


class FileUploadSerializer(serializers.Serializer):
    """文件上传请求参数（multipart/form-data）"""

    file = serializers.FileField(help_text='上传的文件')
    title = serializers.CharField(
        max_length=512, required=False, default='',
        help_text='文档标题（可选，默认使用文件名，或由 AI 自动生成）',
    )
    description = serializers.CharField(
        default='', allow_blank=True, help_text='文档描述（可选，未提供时 AI 生成）',
    )
    publish_date = serializers.DateField(
        required=False, allow_null=True,
        help_text='文档发布日期（用于多版本政策冲突时以最新版本为准）',
    )
    college_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属学院ID（默认取上传者学院）')
    department_id = serializers.IntegerField(required=False, allow_null=True, help_text='所属部门ID（默认取上传者部门）')
    discipline_id = serializers.IntegerField(required=False, allow_null=True, help_text='学科方向ID（可选）')
    folder_id = serializers.IntegerField(required=False, allow_null=True, help_text='资料目录ID（可选，为空表示待分类）')
    personal = serializers.BooleanField(
        required=False, default=False,
        help_text='是否归入我的专属空间（仅超级管理员生效，文件仅本人可见）',
    )
    keywords = serializers.ListField(
        child=serializers.CharField(), required=False, default=list,
        help_text='关键词列表（可选，未提供时 AI 提取）',
    )
    tags = serializers.ListField(
        child=serializers.CharField(max_length=64), required=False, default=list,
        help_text='标签名称列表（可选，人工打标，与关键词分离）',
    )
    visibility = serializers.ChoiceField(
        choices=['public', 'private'],
        default='public',
        help_text='可见性（public:公开 / private:私密），默认 public',
    )


class AIClassifySerializer(serializers.Serializer):
    """AI 智能分类推荐请求参数"""

    title = serializers.CharField(
        max_length=512, required=False, default='',
        help_text='文件标题（可选，为空时 AI 根据内容生成）',
    )
    content = serializers.CharField(
        default='', allow_blank=True, help_text='文本内容片段（可选，建议前 2000 字）',
    )
    image = serializers.CharField(
        # 上限约 10MB 原图（base64 放大 ~4/3），防止超大 base64 拖垮解码内存
        max_length=14_000_000,
        required=False, allow_blank=True, default='',
        help_text='图片 base64（可选，可带 data:image/...;base64, 前缀），用于图片内容识别',
    )


class BatchDeleteSerializer(serializers.Serializer):
    """批量删除请求参数"""
    ids = serializers.ListField(
        child=serializers.IntegerField(min_value=1), min_length=1, max_length=100,
        help_text='要删除的文档 ID 列表，最多 100 条',
    )


class DocReviewRejectSerializer(serializers.Serializer):
    """驳回请求参数：理由必填"""

    comment = serializers.CharField(
        max_length=500, allow_blank=False, trim_whitespace=True,
        help_text='驳回理由（必填）',
    )

    def validate_comment(self, value):
        if not value.strip():
            raise serializers.ValidationError('驳回理由不能为空')
        return value


class DocReviewResubmitSerializer(serializers.Serializer):
    """重新提交请求参数：说明可选"""

    comment = serializers.CharField(
        max_length=500, required=False, allow_blank=True, default='',
        help_text='重新提交说明（可选）',
    )


class KnowledgeDocReviewRecordSerializer(serializers.ModelSerializer):
    """审核流水记录"""

    reviewer_name = serializers.CharField(
        source='reviewer.username', read_only=True, default='',
    )
    action_display = serializers.CharField(source='get_action_display', read_only=True)
    doc_title = serializers.CharField(source='doc.title', read_only=True)
    doc_file_name = serializers.CharField(source='doc.file_name', read_only=True)
    created_at_display = serializers.SerializerMethodField()

    class Meta:
        model = KnowledgeDocReview
        fields = [
            'id', 'doc', 'doc_title', 'doc_file_name',
            'action', 'action_display',
            'reviewer', 'reviewer_name', 'comment',
            'created_at', 'created_at_display',
        ]

    def get_created_at_display(self, obj) -> str:
        return format_business_time(obj.created_at)
