"""
阿里云 OSS 工具模块
- STS 临时凭证签发（前端直传）
- OSS 签名下载 URL 生成
- MD5 去重检查（上传前）
"""
import hashlib
import json
import logging
import os
import time
import uuid as _uuid
from datetime import datetime
from urllib.parse import quote

import oss2
from django.conf import settings
from django.core.files.uploadedfile import UploadedFile

logger = logging.getLogger(__name__)


# 扩展名 → Content-Type 映射。对象上传时写入 OSS 元数据，供浏览器内联预览。
# 注意：阿里云 OSS **不支持**签名 URL 上的 response-content-type 参数
# （会返回 400 InvalidRequest: Can not override response header on content-type），
# 因此 Content-Type 必须在 put_object / multipart 上传时就写对，不能事后覆盖。
MIME_MAP = {
    # 图片
    'png': 'image/png', 'jpg': 'image/jpeg', 'jpeg': 'image/jpeg',
    'gif': 'image/gif', 'webp': 'image/webp', 'bmp': 'image/bmp',
    # SVG 可携带脚本，按纯文本存储，防止内联浏览时执行
    'svg': 'text/plain; charset=utf-8', 'ico': 'image/x-icon', 'tiff': 'image/tiff', 'tif': 'image/tiff',
    'psd': 'image/vnd.adobe.photoshop',
    # 音频
    'mp3': 'audio/mpeg', 'wav': 'audio/wav', 'ogg': 'audio/ogg',
    'flac': 'audio/flac', 'aac': 'audio/aac', 'm4a': 'audio/mp4', 'amr': 'audio/amr',
    # 视频
    'mp4': 'video/mp4', 'm4v': 'video/mp4', 'webm': 'video/webm', 'mov': 'video/quicktime',
    'avi': 'video/x-msvideo', 'mkv': 'video/x-matroska', 'flv': 'video/x-flv',
    # 文档
    'pdf': 'application/pdf',
    'doc': 'application/msword',
    'docx': 'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'ppt': 'application/vnd.ms-powerpoint',
    'pptx': 'application/vnd.openxmlformats-officedocument.presentationml.presentation',
    'xls': 'application/vnd.ms-excel',
    'xlsx': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    # 文本 / 数据
    'txt': 'text/plain', 'md': 'text/markdown',
    # HTML 一律按纯文本存储，避免在 OSS 域内联浏览时执行脚本（存储型 XSS）
    'html': 'text/plain; charset=utf-8', 'htm': 'text/plain; charset=utf-8',
    'csv': 'text/csv', 'json': 'application/json', 'xml': 'application/xml',
    'yaml': 'text/yaml', 'yml': 'text/yaml',
    # 压缩包 / 其它
    'zip': 'application/zip', 'rar': 'application/x-rar-compressed', '7z': 'application/x-7z-compressed',
    'epub': 'application/epub+zip', 'pub': 'application/x-mspublisher',
    'ai': 'application/postscript', 'stl': 'model/stl', 'obj': 'model/obj',
}

DEFAULT_MIME_TYPE = 'application/octet-stream'


def guess_content_type(file_name: str) -> str:
    """按扩展名推断 Content-Type；空/未知一律返回 application/octet-stream。

    支持直接传原始文件名（如 "校园平面图.jpg"），也支持传纯扩展名（"jpg"）。
    """
    if not file_name:
        return DEFAULT_MIME_TYPE
    ext = file_name.rsplit('.', 1)[-1].strip().lower()
    return MIME_MAP.get(ext, DEFAULT_MIME_TYPE)


class OSSClient:
    """阿里云 OSS 操作封装"""

    def __init__(self):
        self.access_key_id = settings.OSS_ACCESS_KEY_ID
        self.access_key_secret = settings.OSS_ACCESS_KEY_SECRET
        raw_endpoint = (settings.OSS_ENDPOINT or '').strip()
        # 移除 protocol 前缀，用于 URL 拼接
        self.endpoint = raw_endpoint.replace('https://', '').replace('http://', '')
        # 保留完整 endpoint（含 protocol），传给 oss2 SDK
        self._raw_endpoint = raw_endpoint if '://' in raw_endpoint else f'https://{raw_endpoint}'
        self.bucket_name = settings.OSS_BUCKET_NAME
        self._auth = None
        self._bucket = None

    @property
    def auth(self):
        if self._auth is None and self.access_key_id:
            self._auth = oss2.Auth(self.access_key_id, self.access_key_secret)
        return self._auth

    @property
    def bucket(self):
        if self._bucket is None and self.auth:
            self._bucket = oss2.Bucket(
                self.auth, self._raw_endpoint, self.bucket_name,
                app_name='campus-resource',
            )
        return self._bucket

    def _sanitize_filename(self, file_name: str) -> str:
        """清理文件名，保留扩展名，替换不安全字符"""
        name, dot, ext = file_name.rpartition('.')
        safe_name = ''.join(c if c.isalnum() or c in '._-' else '_' for c in name)
        return f'{safe_name}.{ext}' if dot else safe_name

    def _generate_oss_key(self, file_name: str, scope: str = 'college',
                          owner_id: int = 0) -> str:
        """
        生成 OSS 对象 Key。
        格式: knowledge/{scope}/{owner_id}/{YYYY-MM}/{uuid}.{ext}

        Args:
            file_name: 原始文件名
            scope: 归属范围（school/college/department）
            owner_id: 归属对象 ID（college_id 或 department_id，school 时为 0）
        """
        ext = file_name.rsplit('.', 1)[-1].lower() if '.' in file_name else 'bin'
        now = datetime.now()
        safe_name = self._sanitize_filename(file_name)
        return f'knowledge/{scope}/{owner_id}/{now:%Y-%m}/{_uuid.uuid4().hex[:12]}.{ext}'

    # ------------------------------------------------------------------
    # STS 临时凭证（前端直传 OSS）
    # ------------------------------------------------------------------
    def get_sts_credentials(self, file_name: str, scope: str = 'college',
                            owner_id: int = 0) -> dict:
        """
        获取 STS 临时凭证，供前端直传 OSS。
        返回:
            {oss_key, upload_url, expiration, dev_mode}
            - dev_mode=True 时无真实 STS 凭证，使用签名直传 URL

        Args:
            file_name: 原始文件名
            scope: 归属范围（school/college/department）
            owner_id: 归属对象 ID
        """
        oss_key = self._generate_oss_key(file_name, scope, owner_id)

        if not self.access_key_id:
            # 本地开发：返回签名直传 URL（有效期 300 秒）
            upload_url = self.bucket.sign_url('PUT', oss_key, 300, headers={'Content-Type': 'application/octet-stream'}, slash_safe=True) if self.bucket else ''
            return {
                'oss_key': oss_key,
                'upload_url': upload_url,
                'expiration': int(time.time()) + 300,
                'dev_mode': True,
            }

        # 生产环境：调用 STS AssumeRole 获取临时凭证
        # NOTE: 需要安装 alibabacloud_sts20150401，STS Policy 限定上传路径前缀
        try:
            # from alibabacloud_sts20150401.client import Client as StsClient
            # from alibabacloud_sts20150401 import models as sts_models
            # sts_client = StsClient(...)
            # policy = {
            #     "Statement": [{
            #         "Effect": "Allow",
            #         "Action": ["oss:PutObject"],
            #         "Resource": [f"acs:oss:*:*:{self.bucket_name}/knowledge/{college_id}/*"]
            #     }],
            #     "Version": "1"
            # }
            # resp = sts_client.assume_role(...)
            # return {AccessKeyId, AccessKeySecret, SecurityToken, ...}
            upload_url = self.bucket.sign_url('PUT', oss_key, 300, headers={'Content-Type': 'application/octet-stream'}, slash_safe=True)
            return {
                'oss_key': oss_key,
                'upload_url': upload_url,
                'expiration': int(time.time()) + 300,
                'sts_credentials': None,  # 部署时替换为真实 STS 凭证
                'dev_mode': False,
            }
        except Exception as e:
            logger.error(f'STS 凭证获取失败: {e}')
            raise

    # ------------------------------------------------------------------
    # 签名下载 URL
    # ------------------------------------------------------------------
    def _build_content_disposition(self, file_name: str) -> str:
        """
        构造 Content-Disposition 头值，使下载的文件使用原始文件名。

        上传时对象名是随机 UUID（见 _generate_oss_key），OSS 默认按对象名保存，
        导致下载文件名与原始文件名不一致。这里通过 response-content-disposition
        响应头覆盖，让浏览器以原始文件名保存：
            - filename="..."  ASCII 回退（兼容旧浏览器）
            - filename*=UTF-8''...  RFC 5987 编码（支持中文等非 ASCII 文件名）
        """
        # ASCII 回退：仅保留可打印 ASCII，去掉引号/分号/反斜杠/路径分隔符等危险字符
        ascii_name = ''.join(
            c for c in file_name if 32 <= ord(c) < 127 and c not in '";\\/'
        ).strip() or 'download'
        # RFC 5987：整名 UTF-8 百分号编码（safe='' 连 '/' 一起转义，防路径注入）
        encoded_name = quote(file_name, safe='')
        return f'attachment; filename="{ascii_name}"; filename*=UTF-8\'\'{encoded_name}'

    def get_download_url(self, oss_key: str, expires: int = 300,
                         file_name: str = None) -> str:
        """
        生成带签名的下载 URL，默认有效期 300 秒。

        Args:
            oss_key: OSS 对象 Key
            expires: 有效期（秒）
            file_name: 原始文件名。传入时通过 response-content-disposition
                响应头覆盖，使下载文件以原始文件名保存（否则为 UUID 对象名）。
                预览场景（<img>/<video> 内联播放）不要传，避免触发附件下载。
        """
        if not self.bucket:
            return ''
        params = None
        if file_name:
            params = {
                'response-content-disposition': self._build_content_disposition(file_name),
            }
        try:
            return self.bucket.sign_url('GET', oss_key, expires, params=params, slash_safe=True)
        except Exception as e:
            logger.error(f'生成下载 URL 失败 oss_key={oss_key}: {e}')
            return ''

    def get_preview_url(self, oss_key: str, expires: int = 3600) -> str:
        """
        生成带签名的预览 URL（有效期 3600 秒，适合音频/视频播放）。
        与 get_download_url 相同机制，仅默认有效期更长。
        不携带 Content-Disposition 覆盖，浏览器内联显示（PDF/图片/音视频）。

        注意：阿里云 OSS **不支持** response-content-type 参数——签名 URL 带上它会返回
        400 InvalidRequest: Can not override response header on content-type。
        因此这里不做 MIME 覆盖，对象的 Content-Type 必须在**上传时**写对
        （见 guess_content_type()），否则浏览器会按 application/octet-stream 处理。

        Args:
            oss_key: OSS 对象 Key
            expires: 有效期（秒）
        """
        if not self.bucket:
            return ''
        try:
            return self.bucket.sign_url('GET', oss_key, expires, slash_safe=True)
        except Exception as e:
            logger.error(f'生成预览 URL 失败 oss_key={oss_key}: {e}')
            return ''

    # ------------------------------------------------------------------
    # 对象元信息校验（上传回调复核）
    # ------------------------------------------------------------------
    def stat_object(self, oss_key: str):
        """读取 OSS 对象元信息；对象不存在或读取失败返回 None。"""
        if not self.bucket:
            return None
        try:
            res = self.bucket.head_object(oss_key)
        except oss2.exceptions.OssError as e:
            logger.warning(f'OSS head_object 失败 oss_key={oss_key}: {e}')
            return None
        except Exception as e:
            logger.warning(f'OSS head_object 异常 oss_key={oss_key}: {e}')
            return None
        return {
            'size': int(getattr(res, 'content_length', 0) or 0),
            'etag': str(getattr(res, 'etag', '') or '').strip('"').lower(),
        }

    def read_object_head(self, oss_key: str, size: int = 64) -> bytes:
        """读取 OSS 对象前 size 字节，用于魔数校验；失败返回 b''。"""
        if not self.bucket:
            return b''
        try:
            res = self.bucket.get_object(oss_key, byte_range=(0, size - 1))
            try:
                return res.read() or b''
            finally:
                res.close()
        except Exception as e:
            logger.warning(f'OSS 读取对象头部失败 oss_key={oss_key}: {e}')
            return b''

    # ------------------------------------------------------------------
    # MD5 去重检查
    # ------------------------------------------------------------------
    @staticmethod
    def compute_md5(file) -> str:
        """
        计算文件 MD5。
        支持: UploadedFile（Django）、BytesIO、本地文件路径
        """
        md5 = hashlib.md5()
        if isinstance(file, UploadedFile):
            for chunk in file.chunks():
                md5.update(chunk)
            file.seek(0)
        elif hasattr(file, 'read'):
            while True:
                chunk = file.read(8192)
                if not chunk:
                    break
                md5.update(chunk)
            file.seek(0)
        elif isinstance(file, str) and os.path.isfile(file):
            with open(file, 'rb') as f:
                while True:
                    chunk = f.read(8192)
                    if not chunk:
                        break
                    md5.update(chunk)
        else:
            md5.update(str(file).encode('utf-8'))
        return md5.hexdigest()

    def check_duplicate(self, md5_hash: str):
        """
        检查 MD5 是否已存在，返回已有的 knowledge_doc 或 None。

        依赖 apps.knowledge.models.KnowledgeDoc（丙负责），
        若模型不存在则返回 None 降级运行。
        """
        try:
            from apps.knowledge.models import KnowledgeDoc
            return KnowledgeDoc.objects.filter(md5_hash=md5_hash).first()
        except ImportError:
            logger.warning('KnowledgeDoc 模型尚未就绪，跳过 MD5 去重检查')
            return None

    # ------------------------------------------------------------------
    # 文本直传（后端 PUT Object）
    # ------------------------------------------------------------------
    def upload_text(self, content: str, oss_key: str) -> bool:
        """
        将文本内容直接上传到 OSS（后端直传）。

        Args:
            content: 文本内容（字符串）
            oss_key: OSS 对象 Key

        Returns:
            True 表示上传成功，False 表示失败
        """
        if not self.bucket:
            logger.error('OSS Bucket 未初始化，无法上传文本')
            return False
        try:
            self.bucket.put_object(
                oss_key, content.encode('utf-8'),
                headers={'Content-Type': 'text/plain; charset=utf-8'},
            )
            logger.info(f'文本上传成功 oss_key={oss_key}, size={len(content)} chars')
            return True
        except Exception as e:
            logger.error(f'OSS 文本上传失败 oss_key={oss_key}: {e}')
            return False

    # ------------------------------------------------------------------
    # 二进制直传（后端 PUT Object，官网爬虫附件下载等场景）
    # ------------------------------------------------------------------
    def upload_bytes(self, content: bytes, oss_key: str, content_type: str = '') -> bool:
        """
        将二进制内容直接上传到 OSS（后端直传）。

        Args:
            content: 二进制内容
            oss_key: OSS 对象 Key
            content_type: Content-Type；空则按 oss_key 扩展名推断（guess_content_type）

        Returns:
            True 表示上传成功，False 表示失败
        """
        if not self.bucket:
            logger.error('OSS Bucket 未初始化，无法上传二进制内容')
            return False
        try:
            self.bucket.put_object(
                oss_key, content,
                headers={'Content-Type': content_type or guess_content_type(oss_key)},
            )
            logger.info(f'二进制上传成功 oss_key={oss_key}, size={len(content)} bytes')
            return True
        except Exception as e:
            logger.error(f'OSS 二进制上传失败 oss_key={oss_key}: {e}')
            return False

    # ------------------------------------------------------------------
    # 文件删除
    # ------------------------------------------------------------------
    def delete(self, oss_key: str) -> bool:
        """删除 OSS 上的文件"""
        if not self.bucket:
            return False
        try:
            self.bucket.delete_object(oss_key)
            return True
        except Exception as e:
            logger.error(f'OSS 文件删除失败 oss_key={oss_key}: {e}')
            return False


# 全局单例
oss_client = OSSClient()
