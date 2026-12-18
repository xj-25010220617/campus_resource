import hashlib
import logging
import secrets
import string
import threading
import time

from django.conf import settings
from django.core.cache import cache
from django.http import StreamingHttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.utils import extend_schema
from rest_framework import generics, parsers, permissions, status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from apps.knowledge.models import KnowledgeDoc
from apps.knowledge.serializers import KnowledgeDocListSerializer
from apps.knowledge.views import KnowledgeDocListView

from utils import rag
from utils import tracing
from utils.llm import llm_client, LLMTimeoutError
from utils.sensitive_filter import check_sensitive
from utils.sse import _format_sse, build_images_events, build_references_events
from utils.timefmt import format_business_time, to_iso
from utils.error_codes import ErrorCode
from apps.classify.utils.query_parser import parse as parse_query

from .models import Conversation, ChatMessage, QueryLog, SensitiveLog
from .serializers import (
    AskSerializer, ChatMessageSerializer, ConversationListSerializer,
    ConversationRenameSerializer, ConversationSerializer,
    FeedbackSerializer, MessageRateSerializer, VoiceAskSerializer,
)


logger = logging.getLogger(__name__)

# ------------------------------------------------------------------
# 匿名会话访问凭证（防止匿名用户通过枚举/猜测 conversation_id 串号）
# ------------------------------------------------------------------
ANON_CONV_TOKEN_KEY = 'anon_conv_token_{conv_id}'
ANON_CONV_TOKEN_TTL = 60 * 60 * 24 * 7  # 匿名会话凭证有效期 7 天


def _issue_anon_conv_token(conversation_id: int) -> str:
    """为新建的匿名会话签发高熵访问凭证并存入缓存。

    后续匿名用户使用此会话时必须同时携带 conversation_id 和 token，
    二者不匹配或 token 过期都会被拒绝，杜绝 IDOR。
    """
    alphabet = string.ascii_letters + string.digits
    token = ''.join(secrets.choice(alphabet) for _ in range(32))
    cache.set(ANON_CONV_TOKEN_KEY.format(conv_id=conversation_id), token, ANON_CONV_TOKEN_TTL)
    return token


def _verify_anon_conv_token(conversation_id: int, token: str) -> bool:
    """校验匿名会话凭证。返回 True 表示通过。"""
    if not conversation_id or not token:
        return False
    expected = cache.get(ANON_CONV_TOKEN_KEY.format(conv_id=conversation_id))
    if not expected:
        return False
    return secrets.compare_digest(expected, token)


# ------------------------------------------------------------------
# 单轮问答精确答案缓存 + 并发单飞
# 学校端点并发有限，相同问题短时间内重复提问时只让一个请求真正调用 LLM，
# 其余请求命中缓存或等待后复用，减少排队与首字延迟。
# 只缓存最终答案文本，检索证据与引用仍按本次请求实时生成。
# ------------------------------------------------------------------
_answer_inflight = {}
_answer_inflight_lock = threading.Lock()


def _chunk_text(text: str, size: int = 24):
    """把缓存答案切块回放为 token 事件，避免一次性大块导致前端卡顿。"""
    for i in range(0, len(text), size):
        yield text[i:i + size]


def _build_answer_cache_key(question, user_context, scope_doc_ids, scope_tag_ids,
                            result_doc_ids, strict_evidence):
    """答案缓存 key：问题 + 角色/权限范围 + 引用范围 + 本次命中文件序列。

    命中文件序列参与 key，保证缓存答案里的引用编号与本次检索结果一致。
    """
    raw = '|'.join([
        question.strip(),
        str(user_context.get('role') or ''),
        str(user_context.get('college_id') or ''),
        str(user_context.get('department_id') or ''),
        ','.join(str(d) for d in sorted(scope_doc_ids or [])),
        ','.join(str(t) for t in sorted(scope_tag_ids or [])),
        ','.join(str(d) for d in result_doc_ids or []),
        'strict' if strict_evidence else 'normal',
    ])
    return 'answer:v1:' + hashlib.md5(raw.encode('utf-8')).hexdigest()


def _enter_answer_generation(cache_key):
    """并发单飞：返回 (is_owner, event, cached_text)。

    - 首个请求成为 owner，负责真正生成，结束时通过 _leave_answer_generation 唤醒等待者；
    - 后到请求等待 owner 完成后读取缓存；等待超时则自行生成（不注册 owner）。
    """
    if not cache_key:
        return True, None, None
    with _answer_inflight_lock:
        event = _answer_inflight.get(cache_key)
        if event is None:
            event = threading.Event()
            _answer_inflight[cache_key] = event
            return True, event, None

    wait_timeout = float(getattr(settings, 'ANSWER_CACHE_WAIT_TIMEOUT', 90.0))
    event.wait(timeout=wait_timeout)
    from utils.cache_safe import safe_get
    return False, None, safe_get(cache_key)


def _leave_answer_generation(cache_key, event):
    """释放单飞标记并唤醒等待者（owner 在 finally 中调用）。"""
    if not cache_key or event is None:
        return
    with _answer_inflight_lock:
        if _answer_inflight.get(cache_key) is event:
            _answer_inflight.pop(cache_key, None)
    event.set()


# ------------------------------------------------------------------
# 文字提问专用：同一会话内的文件上下文继承
# ------------------------------------------------------------------
# 语音入口（_stream_answer）不调用以下任何函数，行为保持不变。

_DOC_CONTEXT_MAX_TURNS = 2
_DOC_TIME_QUERY_TYPES = ('doc_upload_time', 'doc_index_time')
_DOC_CONTEXT_REPLAY_TYPES = (
    'doc_upload_time', 'doc_index_time', 'list_docs_by_range', 'find_docs',
)


def _user_context_for(user):
    return {
        'user_id': getattr(user, 'id', None),
        'role': getattr(user, 'role', 'user'),
        'college_id': getattr(user, 'college_id', None),
        'department_id': getattr(user, 'department_id', None),
    }


def _extract_doc_ids_from_result(result):
    """从 execute_query 结果提取本轮命中的 doc_id，并判断是否可能被截断。"""
    if not isinstance(result, dict) or not result.get('success'):
        return [], False

    data = result.get('data')
    total = None
    if isinstance(data, dict):
        items = data.get('matches')
        if items is None:
            items = data.get('items') or []
        total = data.get('total')
        truncated = bool(data.get('truncated'))
    elif isinstance(data, list):
        items = data
        truncated = False
    else:
        return [], False

    ids = sorted({
        int(item.get('id'))
        for item in items
        if isinstance(item, dict)
        and isinstance(item.get('id'), int)
        and item['id'] > 0
    })
    if isinstance(total, int) and total > len(ids):
        truncated = True
    return ids, truncated


def _authorized_rag_doc_ids(raw_ids, user):
    """把上一轮 RAG 命中的 doc_id 重新按当前权限过滤。"""
    ids = sorted({
        int(item) for item in (raw_ids or [])
        if isinstance(item, int) and item > 0
    })
    if not ids:
        return []

    from utils.rag import authorized_knowledge_docs

    allowed = set(
        authorized_knowledge_docs(_user_context_for(user))
        .filter(id__in=ids, status='indexed')
        .values_list('id', flat=True)
    )
    return [item for item in ids if item in allowed]


def _turn_doc_context(conversation, turn_msg, upper_msg, user):
    """解析某一轮指向的 doc_id，返回 (ids, ambiguous, source) 或 None。

    优先使用服务端持久化的 RAG 检索日志（仅当前会话、当前轮次窗口）；
    没有可用日志时，重放该轮的结构化查询（只读，且重新过当前权限）。
    """
    from utils.data_query import execute_query
    from utils.query_router import route_text_question

    log = (
        QueryLog.objects.filter(
            conversation=conversation,
            question=turn_msg.content,
            created_at__gte=turn_msg.created_at,
            created_at__lt=upper_msg.created_at,
        )
        .order_by('-created_at', '-id')
        .first()
    )
    if log is not None:
        ids = _authorized_rag_doc_ids(log.top_doc_ids, user)
        if ids:
            return ids, len(ids) > 1, 'rag_log'
        # 该轮日志没有可用 doc_id（如语音数据查询轮），继续按重放解析

    # 回放历史轮次只走确定性规则，不重复调用模型分类。
    route = route_text_question(
        turn_msg.content, user, context=None, allow_llm=False,
    )
    if route.get('query_type') not in _DOC_CONTEXT_REPLAY_TYPES:
        return None

    result = execute_query(route, user)
    ids, truncated = _extract_doc_ids_from_result(result)
    if not ids:
        return None
    return ids, (truncated or len(ids) > 1), 'data_query_replay'


def _is_text_time_followup(text, user):
    """该轮本身是否只是“这个文件/什么时候上传的”这类无具体文件名的追问。"""
    from utils.query_router import route_text_question

    route = route_text_question(text, user, context=None, allow_llm=False)
    if route.get('query_type') not in _DOC_TIME_QUERY_TYPES:
        return False
    params = route.get('params') or {}
    return not params.get('keywords') and not params.get('doc_id')


def _resolve_doc_context(conversation, current_user_msg, user):
    """只在当前会话内回溯最近的用户轮次，返回唯一的文件线索或澄清标记。

    - 最近一轮能唯一确定文件时立即采用；
    - 多候选时立即返回 ambiguous，不猜测、不再向更早回溯；
    - 只有上一轮本身也是“文件时间追问”时才继续向前回溯；
    - 不跨会话、不跨用户，不读取客户端传入的 doc_id。
    """
    if not user or not getattr(user, 'is_authenticated', False):
        return {}

    turns = list(
        conversation.messages
        .filter(role='user', id__lt=current_user_msg.id)
        .order_by('-id')[:_DOC_CONTEXT_MAX_TURNS + 1]
    )

    for index, turn_msg in enumerate(turns[:_DOC_CONTEXT_MAX_TURNS]):
        upper_msg = turns[index - 1] if index > 0 else current_user_msg
        try:
            turn_ctx = _turn_doc_context(conversation, turn_msg, upper_msg, user)
        except Exception:
            logger.warning('解析上一轮文件上下文失败 message=%s', turn_msg.id)
            turn_ctx = None

        if turn_ctx is not None:
            ids, ambiguous, source = turn_ctx
            return {'doc_ids': ids, 'ambiguous': ambiguous, 'source': source}

        if not _is_text_time_followup(turn_msg.content, user):
            break
    return {}


@extend_schema(
    summary='会话管理',
    description='会话管理接口，支持列表、创建、详情、编辑、删除',
    tags=['AI对话'],
)
class ConversationViewSet(ModelViewSet):
    """
    会话 ViewSet

    GET    /api/chat/conversations/           - 会话列表
    POST   /api/chat/conversations/          - 新建会话（可选）
    GET    /api/chat/conversations/{id}/     - 会话详情
    PATCH  /api/chat/conversations/{id}/     - 编辑会话
    DELETE /api/chat/conversations/{id}/     - 删除会话
    """
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_permissions(self):
        """create 允许匿名访问，其他操作需要登录"""
        if self.action == 'create':
            return [permissions.AllowAny()]
        return [permissions.IsAuthenticated()]

    def get_queryset(self):
        if self.request.user.is_anonymous:
            return Conversation.objects.none()
        
        qs = Conversation.objects.filter(user=self.request.user)
        
        # 搜索功能：支持按标题或消息内容模糊搜索
        search_query = self.request.query_params.get('q', '').strip()
        if search_query:
            from django.db.models import Q
            # 搜索标题，同时搜索关联的消息内容
            qs = qs.filter(
                Q(title__icontains=search_query) |
                Q(messages__content__icontains=search_query)
            ).distinct()
        
        return qs.prefetch_related('messages')

    def get_serializer_class(self):
        if self.action == 'list':
            return ConversationListSerializer
        if self.action == 'partial_update':
            return ConversationRenameSerializer
        return ConversationSerializer

    def perform_create(self, serializer):
        serializer.save(user=self.request.user if self.request.user.is_authenticated else None)

    def create(self, request, *args, **kwargs):
        """新建会话。匿名用户会额外收到 session_token，后续使用该会话必须携带。"""
        response = super().create(request, *args, **kwargs)
        if response.status_code == status.HTTP_201_CREATED and request.user.is_anonymous:
            conv_id = response.data.get('id')
            if conv_id:
                anon_token = _issue_anon_conv_token(conv_id)
                response.data['session_token'] = anon_token
                response.data['anon_session'] = True
        return response

    def partial_update(self, request, *args, **kwargs):
        """
        PATCH /api/chat/conversations/{id}/
        重命名会话，仅返回 id、title、created_at、updated_at
        """
        instance = self.get_object()
        data = dict(request.data)
        # 空 title（纯问候语如"你好"被前端摘要逻辑剥空）视为"不修改"，
        # 避免 title 字段 required/不允许 blank 直接 400。
        title = data.get('title')
        if title is not None and str(title).strip() == '':
            data.pop('title', None)
        serializer = ConversationRenameSerializer(instance, data=data, partial=True)
        serializer.is_valid(raise_exception=True)
        self.perform_update(serializer)
        return Response(serializer.data)


@extend_schema(
    summary='消息管理',
    description='消息反馈和引用来源查看',
    tags=['AI对话'],
)
class MessageViewSet(ModelViewSet):
    """
    消息 ViewSet（用于消息反馈和引用来源查看）

    POST   /api/chat/message/{id}/rate/        - 消息反馈（点赞/点踩）
    GET    /api/chat/message/{id}/references/  - 查看引用来源（KnowledgeDoc + freshness_date）
    """
    queryset = ChatMessage.objects.all()
    serializer_class = ChatMessageSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        # 仅查询当前用户可访问的会话，避免通过消息 ID 跨会话读取引用。
        if self.request.user.is_anonymous:
            return ChatMessage.objects.none()
        return ChatMessage.objects.filter(
            conversation__user=self.request.user,
        ).select_related('conversation')

    @action(detail=True, methods=['post'], url_path='rate')
    def rate(self, request, pk=None):
        """
        POST /api/chat/message/{id}/rate/
        消息反馈：点赞(like)或点踩(dislike)
        """
        serializer = MessageRateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        message = self.get_object()
        rating = serializer.validated_data['rating']

        # 权限校验：只能对自己的消息进行反馈，或者当前用户是消息所属用户
        if message.conversation.user_id != request.user.id:
            return Response(
                {'detail': '无权对此消息进行反馈'},
                status=status.HTTP_403_FORBIDDEN
            )

        # 更新 ChatMessage 的 rating 字段
        # rating='none' 表示取消反馈，置为 None
        if rating == 'none':
            message.rating = None
        else:
            message.rating = rating
        message.save(update_fields=['rating'])

        # 更新关联的 QueryLog — 取该会话最新一条（即本轮问答对应的查询日志）
        feedback_value = 1 if rating == 'like' else (0 if rating == 'dislike' else -1)
        QueryLog.objects.filter(
            conversation=message.conversation,
            user=request.user,
        ).order_by('-created_at').update(
            user_feedback=feedback_value,
        )

        return Response({'status': 'ok', 'rating': message.rating})

    @extend_schema(
        summary='查看消息引用来源',
        description=(
            '返回消息引用的知识文档列表（KnowledgeDoc），每条记录包含 '
            'KnowledgeDoc 元数据 + content_snippet + freshness_date（AI 提取的发布日期）。'
            'freshness_date 为 null 时，前端可继续调 '
            'POST /api/knowledge/docs/{doc_id}/extract-freshness/ 主动触发提取。'
        ),
        tags=['AI对话'],
    )
    @action(detail=True, methods=['get'], url_path='references')
    def references(self, request, pk=None):
        """
        GET /api/chat/message/{id}/references/
        查看引用来源文档（管理员与审核员可用）

        返回每条引用对应的 KnowledgeDoc 元数据 + AI 提取的发布日期，
        前端可在不调 extract-freshness 接口的情况下拿到 freshness_date。
        freshness_date 为 null 时，前端可继续调
        POST /api/knowledge/docs/{doc_id}/extract-freshness/ 主动触发提取。
        """
        # 权限检查（审核员已开放教研问答，与管理员同样可查看引用来源；
        # 证据严谨模式下教师账号也需要回看引用原文）
        strict_evidence = rag.requires_evidence_answer(request.user.role)
        if (
            request.user.role not in (
                'admin', 'college_admin', 'dept_admin', 'super_admin', 'reviewer',
            )
            and not strict_evidence
        ):
            return Response(
                {'detail': '仅管理员/审核员可查看引用来源'},
                status=status.HTTP_403_FORBIDDEN
            )

        message = self.get_object()
        references_detail = message.references or []

        if not references_detail:
            return Response([])

        # message.references 实际存的是 build_references_events 返回的
        # references_detail 列表（list[dict]），每个元素的 doc_id 是
        # KnowledgeDoc.id。为兼容历史纯 ID 列表的脏数据做一次判断。
        if isinstance(references_detail[0], dict):
            doc_ids = [r['doc_id'] for r in references_detail]
            snippet_map = {
                r['doc_id']: r.get('content_snippet', '')
                for r in references_detail
            }
        else:
            doc_ids = list(references_detail)
            snippet_map = {}

        # 查询 KnowledgeDoc（doc_id 即 KnowledgeDoc.id，不是 Resource.id）
        if strict_evidence and request.user.role not in (
            'admin', 'college_admin', 'dept_admin', 'super_admin',
        ):
            # 教师/普通用户走与检索一致的授权口径，保证能看到被引用的公开文档
            user_context = {
                'user_id': request.user.id,
                'role': request.user.role,
                'college_id': getattr(request.user, 'college_id', None),
                'department_id': getattr(request.user, 'department_id', None),
            }
            queryset = rag.authorized_knowledge_docs(user_context).filter(
                id__in=doc_ids, status='indexed',
            )
        else:
            queryset = KnowledgeDocListView._admin_scope_filter(
                KnowledgeDoc.objects.filter(id__in=doc_ids, status='indexed'),
                request.user,
            )

        # 用列表序列化器作为基础字段，再叠加 content_snippet / freshness_date
        base_data = KnowledgeDocListSerializer(queryset, many=True).data
        doc_map = {item['id']: item for item in base_data}

        data = []
        for doc_id in doc_ids:
            item = doc_map.get(doc_id)
            if not item:
                continue
            doc = queryset.get(id=doc_id)
            item['content_snippet'] = snippet_map.get(doc_id, '')
            # 上传时间与索引完成时间分开返回（均为北京时间展示值 + ISO 原值）
            item['created_at'] = to_iso(doc.created_at)
            item['created_at_display'] = format_business_time(doc.created_at)
            item['indexed_at'] = to_iso(doc.indexed_at)
            item['indexed_at_display'] = format_business_time(doc.indexed_at)
            item['freshness_date'] = (
                doc.freshness_date.isoformat() if doc.freshness_date else None
            )
            data.append(item)

        return Response(data)


@extend_schema(
    summary='会话列表',
    description='返回当前用户的会话列表',
    tags=['AI对话'],
    operation_id='会话列表',
)
class ConversationListView(generics.ListAPIView):
    """
    会话列表（兼容旧接口）

    GET /api/chat/conversations/
    功能：返回当前用户的会话列表（不含消息详情），按更新时间倒序
    """
    serializer_class = ConversationListSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Conversation.objects.filter(user=self.request.user).order_by('-updated_at')


@extend_schema(
    summary='会话详情',
    description='返回指定会话的完整消息列表',
    tags=['AI对话'],
    operation_id='会话详情',
)
class ConversationDetailView(generics.RetrieveAPIView):
    """
    会话详情（兼容旧接口）

    GET /api/chat/conversations/<id>/
    功能：返回指定会话的完整消息列表（包含 AI 回答和用户提问）
    """
    serializer_class = ConversationSerializer
    permission_classes = [permissions.IsAuthenticated]

    def get_queryset(self):
        return Conversation.objects.filter(user=self.request.user).prefetch_related('messages')


@extend_schema(
    summary='AI问答',
    description='AI问答接口，流式输出回答结果',
    tags=['AI对话'],
    operation_id='AI问答',
)
class AskView(APIView):
    """
    AI 问答接口（流式输出）

    POST /api/chat/ask/
    功能：
        1. 接收用户提问 → RAG 双路检索 → AI 流式生成
        2. 支持多轮对话（传入 conversation_id）
        3. SSE 逐字输出（text/event-stream）
        4. 流结束后自动生成 3 个相关推荐问题
        5. 按用户角色返回引用溯源
    参数：
        - conversation_id (int, optional): 会话ID（不传则新建会话）
        - question (str, required): 用户提问（最长 2000 字符）
    返回：SSE 流式响应（text/event-stream）
        事件类型：
        - event: start          → data: {"conversation_id": int, "message_id": int}
        - event: token          → data: {"content": "..."}
        - event: suggested      → data: [{"display": "引导句", "question": "干净问句"}, ...]
        - event: references     → data: {"count": 3, "summary": "参考了3份文档"}
        - event: references_detail → data: [{"doc_id": int, "doc_title": "...", ...}]
        - event: done           → data: {"message_id": int}
    权限：
        - 所有登录用户可用
        - 引用详情：admin/super_admin 可看完整详情，普通用户仅看摘要
    注意：
        - 前端用 EventSource 或 fetch + ReadableStream 消费
        - 捕获 error 事件处理异常
    """
    permission_classes = [permissions.AllowAny]

    def get_throttles(self):
        """匿名和登录用户分别使用不同 scope 的限流。"""
        from rest_framework.throttling import AnonRateThrottle
        from .utils import AnonAskThrottle, UserAskThrottle
        if self.request.user.is_anonymous:
            return [AnonRateThrottle(), AnonAskThrottle()]
        return [UserAskThrottle()]

    def post(self, request, *args, **kwargs):
        serializer = AskSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        # 思考时长计时起点：用户发送问题 → AI 输出首字（含意图解析/知识检索/LLM 首 token 等待）
        t0 = time.time()

        # 链路追踪：本次问答的所有阶段日志共用同一 trace_id
        trace_id = tracing.new_trace_id()

        question = serializer.validated_data['question']
        conversation_id = serializer.validated_data.get('conversation_id')
        scope_doc_ids = serializer.validated_data.get('doc_ids') or []
        scope_tag_ids = serializer.validated_data.get('tag_ids') or []
        has_scope_request = bool(scope_doc_ids or scope_tag_ids)

        # 处理匿名用户
        user = request.user if request.user.is_authenticated else None
        user_id = user.id if user else None
        user_role = user.role if user else 'user'
        # 证据严谨模式：教师/领导等校内用户的回答必须有原文依据。
        # 匿名用户不做拒答，但同样使用严格引用 Prompt。
        strict_evidence = rag.requires_evidence_answer(user_role)
        strict_refuse = strict_evidence and bool(user)
        user_context = {
            'user_id': user_id,
            'role': user_role,
            'college_id': getattr(user, 'college_id', None),
            'department_id': getattr(user, 'department_id', None),
        }

        # 0. 敏感内容检查
        sensitive_result = check_sensitive(question)
        tracing.trace_log('sensitive', 'hit=%s role=%s', sensitive_result.is_sensitive, user_role)
        if sensitive_result.is_sensitive:
            logger.warning(
                '敏感内容拦截: user=%s question=%s... rules=%s',
                user.username if user else 'anonymous', question[:60], sensitive_result.matched_rules,
            )
            SensitiveLog.objects.create(
                user=user,
                question=question,
                matched_rules=sensitive_result.matched_rules,
                matched_texts=sensitive_result.matched_texts,
                refuse_message=sensitive_result.refuse_message,
            )
            return Response(
                {
                    'detail': sensitive_result.refuse_message,
                    'code': ErrorCode.SENSITIVE_CONTENT.value,
                    'matched_rules': sensitive_result.matched_rules,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 0.5 实时网页分析 / 联网搜索
        import re as _re
        _url = _re.search(r'https?://[^\s,，。；;]+', question)
        if not _url:
            _url = _re.search(r'(www\.nsu\.edu\.cn[\S]*)', question)
        if not _url:
            # 放宽 topic 拦截：只有当问题明确要求"最新/当前/实时"信息时才劫持到联网搜索
            # 避免用户问关于"图书馆"的知识库内容也被强制联网
            _topic_map = {'通知公告': '', '公告': '', '校园时讯': '', '新闻': '', '学校概况': '', '招生就业': '', '图书馆': ''}
            _fresh_keywords = ['最新', '今天', '最近', '当前', '实时', '现', '即时']
            has_fresh_intent = any(kw in question for kw in _fresh_keywords)

            if has_fresh_intent:
                for _topic in _topic_map:
                    if _topic in question:
                        return self._handle_search_query(question, user, conversation_id, _topic)
        if _url:
            return self._handle_web_query(question, user, conversation_id, _url.group())

        # 0.6 意图路由：判断问题类型（文件管理查询 / 常规 RAG）
        from utils.query_router import route_question
        from utils.data_query import execute_query, build_data_query_prompt
        route = route_question(question, user)
        is_data_query = route['type'] == 'data_query'
        tracing.trace_log('route', 'type=%s params=%s', route['type'], route.get('params'))

        # 匿名用户不支持文件管理查询
        if is_data_query and not user:
            return Response(
                {'detail': '请先登录以使用查询功能', 'code': ErrorCode.UNAUTHORIZED.value},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # 1. 获取或新建会话（匿名用户只能查自己刚创建 user=null 的对话）
        session_token = serializer.validated_data.get('session_token') or ''
        if conversation_id:
            if not user:
                conversation = get_object_or_404(
                    Conversation, id=conversation_id, user__isnull=True,
                )
                # 匿名会话必须校验访问凭证，防止 IDOR
                if not _verify_anon_conv_token(conversation_id, session_token.strip()):
                    return Response(
                        {'detail': '匿名会话访问凭证无效，请重新创建会话', 'code': ErrorCode.UNAUTHORIZED.value},
                        status=status.HTTP_401_UNAUTHORIZED,
                    )
            else:
                conversation = get_object_or_404(
                    Conversation, id=conversation_id, user=user,
                )
        else:
            conversation = Conversation.objects.create(
                user=user, title=question[:50],
            )
            # 匿名新建会话时向调用方签发一次性访问凭证
            if not user:
                _issue_anon_conv_token(conversation.id)
            logger.info('新建会话 id=%d user=%s', conversation.id, user.username if user else 'anonymous')

        # 2. 保存用户消息
        user_msg = ChatMessage.objects.create(
            conversation=conversation, role='user', content=question,
        )

        # 文件管理查询路由（文字入口：允许继承同一会话上一轮的唯一文件）
        # @/# 已显式限定回答范围时不走 data_query：用户意图是"基于引用文档作答"，
        # 而非全库结构化查询（表格问答除外情况由后续 RAG 链路内的表格内容覆盖）。
        if is_data_query and not has_scope_request:
            from utils.query_router import route_text_question
            doc_context = _resolve_doc_context(conversation, user_msg, user)
            text_route = route_text_question(question, user, context=doc_context)
            if text_route.get('type') == 'data_query':
                route = text_route
            tracing.trace_log(
                'data_query', 'type=%s params=%s', route.get('type'), route.get('params'),
            )

            # 表格问答：失败时静默回退到 RAG 主链路，不向用户暴露 SQL/加载错误
            precomputed = None
            tabular_fallback = False
            if route.get('query_type') == 'tabular_query':
                precomputed = execute_query(route, user)
                if not precomputed.get('success') and precomputed.get('fallback') == 'rag':
                    logger.info('表格问答回退 RAG 主链路: %s', precomputed.get('error'))
                    tabular_fallback = True
                    precomputed = None

            if not tabular_fallback:
                return self._handle_data_query(
                    question, user, conversation, route, doc_context,
                    precomputed_result=precomputed,
                )

        # 3. 获取历史消息（用于多轮对话上下文）
        history = list(
            conversation.messages
            .filter(role__in=['user', 'assistant'])
            .order_by('created_at')
            .values('role', 'content')
        )

        # 3.1 问题解析（LLM 抽取硬过滤条件，失败走规则回退）
        parsed = parse_query(question, user_context)
        tracing.trace_log('parse', 'filters=%s', parsed)
        logger.debug(f'parsed_filters: {parsed}')

        # 3.1.5 FAQ 短路：高频问题走 FAQ 表（如果有）
        # 收紧条件：仅对非常短的问题（<=15 字）且 FAQ 问题也较短（<=25 字）时才短路
        try:
            from apps.faq.models import FAQ
            from django.db.models import Q
            from django.db.models.functions import Length
            if len(question) <= 15 and not has_scope_request:
                # 只匹配问题长度相近的 FAQ，避免用长 FAQ 匹配短问题
                faq_hit = FAQ.objects.filter(
                    Q(question__iexact=question) | Q(question__contains=question),
                ).annotate(q_len=Length('question')).filter(q_len__lte=25).first()
                if faq_hit:
                    logger.info('FAQ 短路命中: q=%s faq_id=%d', question[:30], faq_hit.id)
                    return Response({
                        'answer': faq_hit.answer,
                        'source': 'faq',
                        'faq_id': faq_hit.id,
                    })
        except (ImportError, AttributeError, Exception):
            pass  # 没有 FAQ 表或字段不匹配，静默跳过

        # 3.2 RAG 检索（新版：硬过滤 + 双路召回 + 权限校验）
        # @/# 范围限定：用户显式 @文档 / #标签 时，检索范围收窄到这些文档；
        # 引用解析为空（不存在/无权限/未索引）时走拒答，不做任何检索。
        doc_scope = None
        scope_info = None
        scope_refuse = False
        if has_scope_request:
            scope_info = rag.resolve_scope_doc_ids(
                doc_ids=scope_doc_ids, tag_ids=scope_tag_ids,
                user_context=user_context,
            )
            doc_scope = scope_info['doc_ids']
            if not doc_scope:
                scope_refuse = True
                logger.info(
                    '@/# 引用解析为空: user=%s docs=%s tags=%s',
                    user_id, scope_doc_ids, scope_tag_ids,
                )

        t_retrieve = time.time()
        if scope_refuse:
            results = []
        else:
            results = rag.retrieve(
                question=question,
                user_context=user_context,
                parsed_filters=parsed,
                doc_scope=doc_scope,
            )
        tracing.trace_log(
            'retrieve', 'hits=%d top=%s cost=%dms',
            len(results),
            round(max((r.get('score', 0) for r in results), default=0.0), 3),
            int((time.time() - t_retrieve) * 1000),
        )

        # 3.2c 标签穷举：问题命中唯一标签且含列举意图时，返回该标签下
        #     全部文档清单（每文档一条），实现"用标签提问→快速定位文件"
        #     （@/# 已显式限定范围时不再做标签穷举扩展）
        tag_list_name = None
        tag_listing = None
        if doc_scope is None:
            tag_listing, tag_list_name = rag.try_expand_tag_listing(
                question, user_context,
            )
        if tag_listing is not None:
            listed_ids = {r['doc_id'] for r in tag_listing}
            results = tag_listing + [
                r for r in results if r.get('doc_id') not in listed_ids
            ]
            tracing.trace_log(
                'expand', 'tag=%s docs=%d', tag_list_name, len(tag_listing),
            )

        # 3.2d 穷举类问题扩展：名单类查询把目标文档全部分块拉进上下文，
        #     避免"15级优秀毕业生"这类跨 13 块的名单被 top-5 槽位截断；
        #     标签穷举已给出完整文件清单时不再叠加单文档扩展
        enum_doc_title = None
        if results and tag_list_name is None:
            results, enum_doc_title = rag.try_expand_enumeration(
                question, results, user_context,
            )
            if enum_doc_title:
                tracing.trace_log(
                    'expand', 'target=%s chunks=%d', enum_doc_title, len(results),
                )

        # 3.2a 分角色严谨度：管理员（需精准引用）知识库无可靠命中时直接拒答，
        #      不调用 LLM、不联网兜底（联网摘要非知识库权威来源，不能作为管理员依据）。
        should_refuse = False
        if scope_refuse:
            # @/# 引用的文档全部不可用（不存在/无权限/未索引），直接拒答
            should_refuse = True
            refuse_text = '你引用的文档不存在、无权限或尚未完成索引，无法基于它们回答。'
        elif doc_scope:
            # 引用有效但检索为空：明确告知"已检索过这些文档但没找到"，
            # 与"引用不可用"区分开，用户才知道是文档里确实没有相关内容。
            if not results:
                should_refuse = True
                scope_doc_count = len(doc_scope)
                refuse_text = (
                    f'已在你引用的 {scope_doc_count} 份文档中检索，'
                    f'未找到与该问题相关的内容。'
                )
            else:
                refuse_text = '知识库暂无相关资料，无法给出可靠回答。'
        else:
            refuse_text = '知识库暂无相关资料，无法给出可靠回答。'
        if not should_refuse and (strict_refuse or rag.is_strict_role(user_role)):
            top_score = max((r.get('score', 0) for r in results), default=0.0)
            if not results or top_score < rag.active_admin_min_score():
                should_refuse = True
                logger.info(
                    '证据严谨模式拒答 role=%s top_score=%.3f results=%d q=%s',
                    user_role, top_score, len(results), question[:50],
                )

        # 3.2b 知识库无结果/低置信 → 检查未索引文档 + 联网搜索兜底
        #     低置信（有召回但最高分低于阈值）说明命中大概率是泛化内容，直接改用联网结果，
        #     避免模型据泛化内容对时效性/具体新闻类问题开脑洞编造（如把"与华为合作"脑补成具体获奖）。
        web_search_used = False
        pending_docs = []
        top_score = max((r.get('score', 0) for r in results), default=0.0)
        low_confidence = bool(results) and top_score < rag.active_web_search_min_score()
        if (
            not should_refuse
            and not strict_refuse  # 证据严谨模式：联网摘要不是可核验的原文，不作依据
            and doc_scope is None  # @/# 限定范围时不联网兜底，答案只来自引用文档
            and not rag._is_time_question(question)
            and (not results or low_confidence)
        ):
            # 区分"文件存在但未索引"和"没有匹配文件"（未索引文档不传给 LLM）
            pending_docs = rag.find_pending_index_docs(question, user_context)
            if pending_docs:
                logger.info(
                    '知识库存在未索引的匹配文档 %d 个: %s',
                    len(pending_docs), [d['doc_title'] for d in pending_docs],
                )
            logger.info(
                '知识库无结果或低置信(top=%.3f)，启动联网搜索兜底: %s',
                top_score, question[:50],
            )
            from utils.web_search import search_school
            search_results = search_school(question, max_results=5)
            if search_results:
                web_search_used = True
                web_count = len(search_results)
                if low_confidence:
                    # 低分召回是泛化内容，丢弃，避免干扰模型；联网结果作唯一事实来源
                    results[:] = []
                for sr in search_results:
                    results.append({
                        'doc_id': 0,
                        'doc_title': sr['title'],
                        'content': (
                            f"标题：{sr['title']}\n"
                            f"摘要：{sr['snippet']}\n"
                            f"来源：{sr['url']}"
                        ),
                        'score': 0.6,
                        'page': 0,
                        'source_type': 'web_search',
                    })
                logger.info('联网搜索兜底命中 %d 条', len(search_results))
            else:
                logger.info('联网搜索也无结果')
            tracing.trace_log(
                'web_search', 'used=%s hits=%d pending_docs=%d',
                web_search_used, len(search_results) if web_search_used else 0,
                len(pending_docs),
            )

        # 3.2b-2 单轮答案缓存：相同问题 + 权限范围 + 命中文件在 TTL 内直接复用答案；
        #        并发相同问题只放行一个请求真正调用 LLM，其余等待后读缓存。
        answer_cache_key = None
        cached_answer = None
        if (
            getattr(settings, 'ANSWER_CACHE_ENABLED', True)
            and len(history) == 1          # 仅单轮：多轮上下文每轮不同
            and not should_refuse
            and results
            and not web_search_used        # 联网结果时效性强，不进缓存
            and not rag._is_time_question(question)
        ):
            from utils.cache_safe import safe_get
            answer_cache_key = _build_answer_cache_key(
                question, user_context, scope_doc_ids, scope_tag_ids,
                [r.get('doc_id') for r in results if r.get('doc_id')],
                strict_evidence,
            )
            cached_answer = safe_get(answer_cache_key)
            tracing.trace_log('answer_cache', 'hit=%s', bool(cached_answer))

        # 3.2c 图片检索（用于回答内联展示相关图片）
        image_intent = rag._detect_image_intent(question)
        images = rag.retrieve_images(
            question=question,
            user_context=user_context,
            parsed_filters=parsed,
            top_k=8 if image_intent else 4,
        )
        images_events = build_images_events(images)  # 预计算，保持流内无异常

        # 3.3 写 query_log（预创建，response_ms 在流内回填「思考时长」：请求进入 → 首个 token）
        query_log = QueryLog.objects.create(
            user=user,
            conversation=conversation,
            question=question,
            trace_id=trace_id,
            parsed_filters=parsed,
            hit_count=len(results),
            top_doc_ids=[r['doc_id'] for r in results],
            response_ms=0,
        )

        # 5. 构造 Prompt（含历史上下文）
        llm_question = question
        suffix_parts = []
        if scope_info and doc_scope:
            scope_labels = []
            if scope_info['doc_titles']:
                titles = '、'.join(f'《{t}》' for t in scope_info['doc_titles'][:10])
                scope_labels.append(f'文档 {titles}')
            if scope_info['tag_names']:
                names = '、'.join(f'「{n}」' for n in scope_info['tag_names'])
                scope_labels.append(f'标签 {names} 下的文档')
            suffix_parts.append(
                f'（用户通过 @/# 指定了回答范围：{"，以及".join(scope_labels)}。'
                f'请仅依据这些文档对应的参考资料作答；若参考资料中没有相关内容，'
                f'请明确告知用户所引用的文档里找不到答案，不要编造或引用其他资料。）'
            )
            if scope_info.get('truncated'):
                suffix_parts.append(
                    '（注意：引用范围命中的文档过多，已仅纳入前 '
                    f'{rag.SCOPE_MAX_DOCS} 份。请在回答开头提示用户：'
                    '引用范围过大，建议缩小标签或改为引用具体文档以获得更准确的回答。）'
                )
            superseded_pairs = scope_info.get('superseded_pairs') or []
            if superseded_pairs:
                pairs_text = '；'.join(
                    f'《{p["title"]}》已被《{p["superseded_by_title"]}》取代'
                    for p in superseded_pairs
                )
                suffix_parts.append(
                    f'（注意：用户引用的文档中有历史版本——{pairs_text}。'
                    f'回答时请明确说明该内容来自旧版，并提示用户以新版为准。）'
                )
        if tag_list_name:
            suffix_parts.append(
                f'（系统已按标签「{tag_list_name}」检索到该标签下的全部文档'
                f'（共{len(tag_listing)}份，参考资料每份一条）。'
                f'请完整罗列所有文件的名称，不得省略，不得用"等"字概括；'
                f'并提示用户可在参考来源中查看或下载对应文件。）'
            )
        if enum_doc_title:
            suffix_parts.append(
                f'（系统已检索到《{enum_doc_title}》的完整内容分块。'
                f'请基于参考资料完整作答；如需列举人员名单，必须穷尽参考资料中的全部条目，'
                f'不得省略，不得用"等"字概括。）'
            )
        if image_intent and images:
            titles = '、'.join(img['doc_title'] for img in images[:6])
            suffix_parts.append(
                f'（系统已为你检索到相关图片：{titles}。请在回答末尾说明"已为你找到相关图片，详见下方"。）'
            )
        if suffix_parts:
            llm_question = f'{question}\n\n' + '\n'.join(suffix_parts)
        messages = rag.build_rag_prompt(
            llm_question, results, history=history,
            max_chars=rag.ENUM_CONTEXT_MAX_CHARS if (enum_doc_title or tag_list_name) else rag.CONTEXT_MAX_CHARS,
            strict_evidence=strict_evidence,
        )

        # 6. 创建 AI 消息占位（流结束后写入完整内容）
        # 审核员已开放教研问答，引用详情与管理员一致；
        # 证据严谨模式下教师（user 角色）同样需要看到原文片段以核对依据。
        is_authorized = user_role in ('admin', 'super_admin', 'reviewer') or strict_refuse
        references_detail = build_references_events(
            results, user_role, user_id, user_context=user_context,
            include_detail=strict_evidence,
        ).get('references_detail', [])

        assistant_msg = ChatMessage.objects.create(
            conversation=conversation, role='assistant',
            content='', references=references_detail,
        )

        # 7. SSE 流式响应
        def event_stream():
            """生成 SSE 事件流（finally 保证 query_log 回填；断连时把已收内容落库后结束）。"""
            nonlocal cached_answer
            collected_tokens = []
            saved_len = 0
            first_token_ts = None  # 思考时长终点：首个 token 到达时刻
            answer_event = None

            def _persist_partial():
                """把当前已生成内容增量落库，避免客户端断连/切走后回答丢失。"""
                nonlocal saved_len
                content = ''.join(collected_tokens)
                if len(content) > saved_len:
                    ChatMessage.objects.filter(id=assistant_msg.id).update(content=content)
                    saved_len = len(content)

            try:
                # start 事件
                yield _format_sse('start', {
                    'conversation_id': conversation.id,
                    'message_id': assistant_msg.id,
                    'trace_id': trace_id,
                })

                # 并发单飞：未命中缓存时抢占生成权，后到请求等待首个请求完成后复用缓存
                if not should_refuse and answer_cache_key and not cached_answer:
                    is_owner, answer_event, cached_answer = _enter_answer_generation(answer_cache_key)
                    if cached_answer:
                        tracing.trace_log('answer_cache', 'hit=waited')

                # 流式生成（管理员低置信时拒绝生成，直接返回固定提示，不调用 LLM）
                if should_refuse:
                    first_token_ts = time.time()
                    collected_tokens.append(refuse_text)
                    yield _format_sse('token', {'content': refuse_text})
                elif cached_answer:
                    # 缓存回放：按块输出，保持与流式一致的 token 事件
                    first_token_ts = time.time()
                    for token in _chunk_text(cached_answer):
                        collected_tokens.append(token)
                        yield _format_sse('token', {'content': token})
                else:
                    # 穷举类问题名单可能很长，放宽输出上限防止答案尾部被 max_tokens 截断
                    # 证据严谨模式下调低温度，压缩模型发挥空间，忠于原文
                    stream = llm_client.chat_stream(
                        messages,
                        temperature=0.1 if strict_evidence else 0.3,
                        max_tokens=4096 if (enum_doc_title or tag_list_name) else 2048,
                    )
                    for token in stream:
                        if token:
                            if first_token_ts is None:
                                first_token_ts = time.time()  # 思考时长终点：首字到达
                            collected_tokens.append(token)
                            yield _format_sse('token', {'content': token})
                            # 每 20 token 增量落库，防止切走/断连后内容丢失
                            if len(collected_tokens) % 20 == 0:
                                _persist_partial()

                full_answer = ''.join(collected_tokens)

                # 缓存生成结果（仅 owner 写入；核验提示在下面追加，不进缓存以便按本次结果重算）
                if (answer_cache_key and not should_refuse and not cached_answer
                        and full_answer.strip()):
                    from utils.cache_safe import safe_set
                    safe_set(
                        answer_cache_key, full_answer,
                        getattr(settings, 'ANSWER_CACHE_TTL', 300),
                    )
                    tracing.trace_log('answer_cache', 'store chars=%d', len(full_answer))

                # 6.1 依据核验（严格证据模式）：检查引用编号是否有效、含数字/日期的
                #     结论能否在对应原文块中找到。流式内容无法撤回，未通过时追加
                #     核验提示，明确告知哪些结论未获原文支持，避免用户误信。
                grounding = None
                if strict_evidence and not should_refuse:
                    grounding = rag.validate_answer_grounding(full_answer, results)
                    notice = rag.build_grounding_notice(grounding)
                    if notice:
                        collected_tokens.append(notice)
                        yield _format_sse('token', {'content': notice})
                        full_answer = ''.join(collected_tokens)
                    tracing.trace_log(
                        'grounding',
                        'verified=%s citations=%d unsupported=%d uncited=%d',
                        grounding.get('verified'),
                        len(grounding.get('citation_indices') or []),
                        len(grounding.get('unsupported_numbers') or []),
                        len(grounding.get('uncited_number_lines') or []),
                    )

                # 保存 AI 回答（流结束后写库）
                if full_answer:
                    _persist_partial()
                    tracing.trace_log(
                        'generate', 'answer_chars=%d tokens=%d',
                        len(full_answer), len(collected_tokens),
                    )
                    logger.info(
                        'AI 回答完成 msg_id=%d conv_id=%d tokens=%d',
                        assistant_msg.id, conversation.id, len(collected_tokens),
                    )

                # 生成相关推荐（模板化优先，不额外调用 LLM；拒答时跳过）
                if not should_refuse:
                    suggested = rag.generate_suggested_questions(
                        question, full_answer, references=results,
                    )
                    if suggested:
                        yield _format_sse('suggested', suggested)

                # 未索引文档提示（知识库有匹配文件但暂不可检索，不作为 LLM 来源）
                if pending_docs:
                    yield _format_sse('pending_docs', {
                        'count': len(pending_docs),
                        'summary': (
                            '已找到相关知识库文件，但尚未完成索引，'
                            '暂时无法基于正文回答'
                        ),
                        'docs': pending_docs,
                    })

                # 引用溯源
                refs = build_references_events(
                    results, user_role, user_id, user_context=user_context,
                    include_detail=strict_evidence,
                )
                if 'references' in refs:
                    yield _format_sse('references', refs['references'])
                if 'references_detail' in refs and is_authorized:
                    yield _format_sse('references_detail', refs['references_detail'])

                # 图片（内联展示）
                if images_events.get('images'):
                    yield _format_sse('images', images_events['images'])

                # 依据核验结果（未通过时前端可高亮提示；verified=False 表示
                # 回答中部分数字/结论未能在引用原文中核对到）
                if grounding is not None:
                    yield _format_sse('grounding', {
                        'verified': grounding['verified'],
                        'issues': grounding['issues'][:5],
                        'citation_count': len(grounding.get('citation_indices') or []),
                    })

                # done 事件
                yield _format_sse('done', {'message_id': assistant_msg.id})

            except GeneratorExit:
                # 客户端断开：把已收到的部分内容落库后直接结束。
                # 后台续收由前端方案 A 覆盖（切换时不 abort，SSE 后台继续收），后端不再兜底拉完。
                _persist_partial()
                raise
            except LLMTimeoutError as e:
                # AI 回答超时：下发明确提示 + 已检索到的图片（让图片不因超时而丢失）
                logger.warning(f'AI 回答超时: {e}')
                _persist_partial()
                yield _format_sse('error', {'message': 'AI回答超时，请稍后重试', 'code': ErrorCode.SSE_ERROR.value})
                if images_events.get('images'):
                    yield _format_sse('images', images_events['images'])
            except Exception as e:
                logger.error(f'SSE 流异常: {e}')
                _persist_partial()
                yield _format_sse('error', {'message': '回答生成失败，请重试', 'code': ErrorCode.SSE_ERROR.value})
            finally:
                # 释放单飞标记：唤醒等待中的同问题请求（缓存已在上方写入）
                _leave_answer_generation(answer_cache_key, answer_event)
                # 兜底落库 + 保证流中断时 response_ms 也能回填（客户端断连、Django 回收 generator 时触发）
                try:
                    _persist_partial()
                except Exception:
                    pass
                # 思考时长口径：请求进入 → 首个 token 到达；未收到任何 token
                # （超时/异常/断连）回填 0，由统计端 response_ms>0 过滤排除
                if first_token_ts is not None:
                    elapsed_ms = int((first_token_ts - t0) * 1000)
                else:
                    elapsed_ms = 0
                try:
                    QueryLog.objects.filter(id=query_log.id).update(response_ms=elapsed_ms)
                except Exception:
                    logger.warning('回填 response_ms 失败 query_log.id=%d', query_log.id)
                tracing.trace_log(
                    'done', 'msg_id=%d response_ms=%d total_ms=%d',
                    assistant_msg.id, elapsed_ms, tracing.elapsed_ms(),
                )

        response = StreamingHttpResponse(
            event_stream(),
            content_type='text/event-stream',
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['Access-Control-Allow-Origin'] = '*'
        response['X-Trace-Id'] = trace_id
        return response

    def _handle_data_query(self, question, user, conversation, route, doc_context=None,
                           precomputed_result=None):
        """处理文件管理类查询：查询数据库 → LLM 格式化 → SSE 流式输出。

        precomputed_result：调用方已预执行的查询结果（表格问答用于失败回退前
        预检），传入后不再重复执行 execute_query。
        """
        from utils.data_query import (
            annotate_doc_time_status, build_text_data_query_prompt, execute_query,
        )
        from utils.sse import _format_sse

        # 执行查询
        query_result = precomputed_result if precomputed_result is not None else execute_query(route, user)

        # 上一轮多候选：不猜测文件，标记为需要澄清（仅文字入口）
        if doc_context and doc_context.get('ambiguous') and query_result.get('success'):
            data = query_result.get('data')
            if isinstance(data, dict) and data.get('need_filename'):
                data = dict(data)
                data['context_ambiguous'] = True
                query_result = dict(query_result)
                query_result['data'] = data

        # 状态标注与提示词包装只服务于文字入口；语音入口仍调用原函数
        query_result = annotate_doc_time_status(query_result, route)
        messages = build_text_data_query_prompt(question, query_result)

        # 创建 AI 消息占位
        assistant_msg = ChatMessage.objects.create(
            conversation=conversation, role='assistant',
            content='',
        )

        # SSE 流式响应
        def event_stream():
            try:
                yield _format_sse('start', {
                    'conversation_id': conversation.id,
                    'message_id': assistant_msg.id,
                })

                collected = []
                for token in llm_client.chat_stream(messages, temperature=0.3, max_tokens=1024):
                    if token:
                        collected.append(token)
                        yield _format_sse('token', {'content': token})

                full_answer = ''.join(collected)
                if full_answer:
                    ChatMessage.objects.filter(id=assistant_msg.id).update(
                        content=full_answer,
                    )

                suggested = rag.generate_suggested_questions(question, full_answer)
                if suggested:
                    yield _format_sse('suggested', suggested)

                yield _format_sse('done', {'message_id': assistant_msg.id})

            except GeneratorExit:
                raise
            except Exception as e:
                logger.error(f'数据查询 SSE 流输出失败: {e}')
                yield _format_sse('error', {'message': '查询失败，请重试', 'code': ErrorCode.SSE_ERROR.value})

        response = StreamingHttpResponse(
            event_stream(),
            content_type='text/event-stream',
        )
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['Access-Control-Allow-Origin'] = '*'
        return response

    def _handle_web_query(self, question, user, conversation_id, url, topic=''):
        """实时抓取网页 → LLM 分析 → SSE 流式输出（不存储）。"""
        from utils.web_fetcher import fetch_page
        from utils.sse import _format_sse

        # 联网抓取为 SSRF 敏感路径：必须登录后才允许触发
        if not user:
            return Response(
                {'detail': '请先登录以使用联网查询功能', 'code': ErrorCode.UNAUTHORIZED.value},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        # 抓取（用户触发的网页分析禁用 Playwright，避免浏览器二次解析绕过 SSRF 校验）
        page_text = fetch_page(url, allow_playwright=False)
        if not page_text or len(page_text) < 500:
            # 网页抓取失败或内容太少（JS渲染页），走内建知识库
            logger.info(f'网页内容不足({len(page_text) if page_text else 0}字)，走内建知识库')
            return self._fallback_to_knowledge(question, user, conversation_id, topic or url)

        # 会话归属校验：与主路径 AskView 一致，仅允许自己的会话
        if conversation_id:
            conv = get_object_or_404(Conversation, id=conversation_id, user=user)
        else:
            conv = Conversation.objects.create(user=user, title=f'网页分析: {url[:40]}')
        ChatMessage.objects.create(conversation=conv, role='user', content=question)
        assistant_msg = ChatMessage.objects.create(
            conversation=conv, role='assistant', content='',
        )

        # 构造 Prompt：把网页内容作为上下文给 LLM
        from utils.context import build_system_context
        from utils.untrusted import (
            UNTRUSTED_CONTENT_POLICY, neutralize_special_tokens, wrap_untrusted,
        )
        source_desc = f'（{neutralize_special_tokens(str(topic))[:100]}）' if topic else ''
        safe_url = neutralize_special_tokens(str(url))[:500]
        wrapped_page = wrap_untrusted(page_text, source='网页正文', max_chars=6000)
        system_prompt = (
            f'{build_system_context()}\n\n'
            '你是一个网站内容分析助手。用户要求查看网站内容，你已实时获取了该页面的内容。'
            '请阅读并回答用户的问题。\n\n'
            f'网页地址：{safe_url} {source_desc}\n'
            f'网页内容：\n{wrapped_page}\n\n'
            '请根据获取到的网页内容直接回答。如果页面内容是导航菜单而非具体文章，'
            '请如实告知用户该页面上有哪些栏目或链接可供查看。'
            + UNTRUSTED_CONTENT_POLICY
        )

        def event_stream():
            try:
                yield _format_sse('start', {
                    'conversation_id': conv.id, 'message_id': assistant_msg.id,
                })
                full_answer = []
                for token in llm_client.chat_stream(
                    [{'role': 'system', 'content': system_prompt},
                     {'role': 'user', 'content': question}],
                    temperature=0.3, max_tokens=2048,
                ):
                    if token:
                        full_answer.append(token)
                        yield _format_sse('token', {'content': token})
                yield _format_sse('references', {'count': 1, 'summary': '实时抓取: ' + url})
                suggested = rag.generate_suggested_questions(question, ''.join(full_answer))
                if suggested:
                    yield _format_sse('suggested', suggested)
                yield _format_sse('done', {'message_id': assistant_msg.id})
            except Exception as e:
                logger.error(f'网页分析 SSE 异常: {e}')
                yield _format_sse('error', {'message': '分析失败，请重试'})

        response = StreamingHttpResponse(event_stream(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['Access-Control-Allow-Origin'] = '*'
        return response

    def _fallback_to_knowledge(self, question, user, conversation_id, topic):
        """网页抓取失败时，用内建知识库回答。"""
        from utils.sse import _format_sse
        from utils.rag import NEUSOFT_KNOWLEDGE
        from utils.context import build_system_context

        # 会话归属校验：与主路径 AskView 一致，仅允许自己的会话
        if conversation_id:
            conv = get_object_or_404(Conversation, id=conversation_id, user=user)
        else:
            conv = Conversation.objects.create(user=user, title=f'学校咨询: {question[:40]}')
        ChatMessage.objects.create(conversation=conv, role='user', content=question)
        assistant_msg = ChatMessage.objects.create(conversation=conv, role='assistant', content='')

        prompt = (
            f'{build_system_context()}\n\n'
            '你是成都东软学院的AI智能助手。用户想了解学校信息，'
            '但学校官网是JS动态渲染的，无法直接抓取内容。\n\n'
            f'请使用以下内建知识库回答：\n---\n{NEUSOFT_KNOWLEDGE}\n---\n\n'
            '如果内建知识库不足以回答，请如实告知并建议访问官网 https://www.nsu.edu.cn。'
        )

        def _stream():
            try:
                yield _format_sse('start', {'conversation_id': conv.id, 'message_id': assistant_msg.id})
                full_answer = []
                for token in llm_client.chat_stream(
                    [{'role': 'system', 'content': prompt}, {'role': 'user', 'content': question}],
                    temperature=0.3, max_tokens=1024,
                ):
                    if token:
                        full_answer.append(token)
                        yield _format_sse('token', {'content': token})
                yield _format_sse('references', {'count': 1, 'summary': '内建知识库'})
                suggested = rag.generate_suggested_questions(question, ''.join(full_answer))
                if suggested:
                    yield _format_sse('suggested', suggested)
                yield _format_sse('done', {'message_id': assistant_msg.id})
            except Exception as e:
                logger.error(f'知识库SSE异常: {e}')
                yield _format_sse('error', {'message': '查询失败'})

        response = StreamingHttpResponse(_stream(), content_type='text/event-stream')
        response['Access-Control-Allow-Origin'] = '*'
        return response

    def _handle_search_query(self, question, user, conversation_id, topic):
        """联网搜索 → LLM 分析 → SSE 输出。"""
        from utils.web_search import search_school
        from utils.sse import _format_sse
        from utils.context import build_system_context

        results = search_school(question)
        # 会话归属校验：与主路径 AskView 一致，仅允许自己的会话
        if conversation_id:
            conv = get_object_or_404(Conversation, id=conversation_id, user=user)
        else:
            conv = Conversation.objects.create(user=user, title=f'搜索: {question[:40]}')
        ChatMessage.objects.create(conversation=conv, role='user', content=question)
        msg = ChatMessage.objects.create(conversation=conv, role='assistant', content='')

        from utils.untrusted import UNTRUSTED_CONTENT_POLICY, wrap_untrusted
        if not results:
            sp = f'{build_system_context()}\n\n你搜索了 "%s" 但没有找到结果，请如实告知。' % question
        else:
            lines = '\n'.join(
                '%d.\n%s' % (
                    i + 1,
                    wrap_untrusted(
                        '%s\n%s\n%s' % (r['title'], r['url'], r['snippet']),
                        source=f'搜索结果{i + 1}', max_chars=2000,
                    ),
                )
                for i, r in enumerate(results)
            )
            sp = (
                f'{build_system_context()}\n\n'
                '以下是通过搜索引擎找到的成都东软学院相关信息。请阅读并整理回答。\n\n'
                '%s\n\n请列出信息来源链接。'
                '只能依据上述搜索结果作答，搜索结果未提及的内容必须明确说明“未找到”，'
                '禁止推测或补全。%s' % (lines, UNTRUSTED_CONTENT_POLICY)
            )

        def _s():
            try:
                yield _format_sse('start', {'conversation_id': conv.id, 'message_id': msg.id})
                full_answer = []
                for t in llm_client.chat_stream(
                    [{'role': 'system', 'content': sp}, {'role': 'user', 'content': question}],
                    temperature=0.3, max_tokens=1024,
                ):
                    if t:
                        full_answer.append(t)
                        yield _format_sse('token', {'content': t})
                yield _format_sse('references', {'count': len(results), 'summary': '联网搜索'})
                suggested = rag.generate_suggested_questions(question, ''.join(full_answer))
                if suggested:
                    yield _format_sse('suggested', suggested)
                yield _format_sse('done', {'message_id': msg.id})
            except Exception as e:
                logger.error(f'搜索SSE异常: {e}')
                yield _format_sse('error', {'message': '搜索失败'})

        r = StreamingHttpResponse(_s(), content_type='text/event-stream')
        r['Cache-Control'] = 'no-cache'; r['X-Accel-Buffering'] = 'no'; r['Access-Control-Allow-Origin'] = '*'
        return r


class FeedbackView(generics.CreateAPIView):
    """
    问答反馈接口（兼容旧接口）

    POST /api/chat/feedback/
    功能：用户根据点赞/点踩，写入 query_log.user_feedback
    参数：
        - message_id (int, required): 消息ID
        - feedback (int, required): 1=赞 / 0=踩
    返回：{"detail": "反馈已记录"}
    """
    serializer_class = FeedbackSerializer
    permission_classes = [permissions.IsAuthenticated]

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)

        message_id = serializer.validated_data['message_id']
        feedback = serializer.validated_data['feedback']
        user = request.user

        # 找到消息，验证所有权
        msg = get_object_or_404(
            ChatMessage, id=message_id, conversation__user=user,
        )

        # 找到该会话最近一条 QueryLog，回填 user_feedback
        updated = QueryLog.objects.filter(
            conversation=msg.conversation,
            user=user,
        ).order_by('-created_at').update(user_feedback=feedback)

        if not updated:
            logger.warning('FeedbackView: 未找到对应 QueryLog msg_id=%d user_id=%d', message_id, user.id)

        return Response(
            {'detail': '反馈已记录'},
            status=status.HTTP_200_OK,
        )


class VoiceAskView(APIView):
    """
    语音问答接口

    POST /api/chat/voice-ask/
    功能：接收音频文件 → FunASR 语音转文字 → RAG 检索 → LLM 流式 SSE 回答
    请求参数（form-data）：
        - audio_file (file, required): 音频文件，支持 WAV/MP3/PCM，最大 10MB
        - conversation_id (int, optional): 会话 ID，不传则新建
    返回：SSE 流式响应（text/event-stream）
    错误：
        - 400: 文件无效
        - 500: 语音识别失败
    """
    permission_classes = [permissions.IsAuthenticated]
    parser_classes = [parsers.MultiPartParser, parsers.FormParser]

    def post(self, request):
        """处理语音问答"""
        from utils.asr import speech_to_text

        serializer = VoiceAskSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        # 读取音频文件
        audio_file = data['audio_file']
        if audio_file.size > 10 * 1024 * 1024:
            return Response(
                {'detail': '音频文件不能超过 10MB', 'code': ErrorCode.FILE_TOO_LARGE.value},
                status=status.HTTP_400_BAD_REQUEST,
            )
        audio_data = audio_file.read()

        # 从 MIME type 提取格式（如 "audio/webm;codecs=opus" → "webm"）
        # 备选：从文件名扩展名（如 "recording.webm" → "webm"）
        # 最终由 asr.speech_to_text() 内部魔数检测兜底
        mime_type = getattr(audio_file, 'content_type', '') or ''
        if mime_type:
            # 取 "audio/webm;codecs=opus" → "webm"
            audio_fmt = mime_type.split(';')[0].split('/')[-1].strip()
        elif '.' in audio_file.name:
            audio_fmt = audio_file.name.rsplit('.', 1)[-1]
        else:
            audio_fmt = 'wav'

        text, asr_error = speech_to_text(audio_data, audio_fmt)
        if not text:
            # 映射 asr_error.error_type → 对应 ErrorCode
            asr_code_map = {
                'PYDUB_NOT_INSTALLED': ErrorCode.ASR_PYDUB_NOT_INSTALLED,
                'FFMPEG_NOT_FOUND': ErrorCode.ASR_FFMPEG_NOT_FOUND,
                'FORMAT_CONVERT_FAILED': ErrorCode.ASR_FORMAT_CONVERT_FAILED,
                'AUDIO_TOO_SMALL': ErrorCode.ASR_AUDIO_TOO_SMALL,
                'AUDIO_TOO_LARGE': ErrorCode.ASR_AUDIO_TOO_LARGE,
                'AUDIO_CONVERT_FAILED': ErrorCode.ASR_AUDIO_CONVERT_FAILED,
                'ASR_MODEL_NOT_LOADED': ErrorCode.ASR_MODEL_NOT_LOADED,
                'ASR_EMPTY_RESULT': ErrorCode.ASR_EMPTY_RESULT,
                'ASR_NO_TEXT_EXTRACTED': ErrorCode.ASR_NO_TEXT_EXTRACTED,
                'ASR_UNKNOWN_ERROR': ErrorCode.ASR_UNKNOWN_ERROR,
            }
            error_code = asr_code_map.get(
                asr_error.get('error_type'), ErrorCode.ASR_FAILED,
            ) if asr_error else ErrorCode.ASR_FAILED

            # 构建详细错误响应（含错误阶段、类型、建议、完整处理日志）
            error_response = {
                'detail': asr_error['detail'] if asr_error else '语音识别失败，请确认音频清晰且包含中文语音',
                'code': error_code.value,
            }
            if asr_error:
                error_response['asr_error'] = {
                    'stage': asr_error.get('stage'),
                    'error_type': asr_error.get('error_type'),
                    'suggestion': asr_error.get('suggestion'),
                    'error_log': asr_error.get('error_log', []),
                }
            logger.warning(
                '语音识别失败: stage=%s type=%s detail=%s',
                asr_error.get('stage') if asr_error else 'unknown',
                asr_error.get('error_type') if asr_error else 'unknown',
                asr_error.get('detail') if asr_error else 'unknown',
            )
            return Response(
                error_response,
                status=status.HTTP_500_INTERNAL_SERVER_ERROR,
            )

        # 复用 AskView 的 RAG 检索 + LLM 流式逻辑
        return self._stream_answer(text, request.user, data.get('conversation_id'))

    def _stream_answer(self, question: str, user, conversation_id):
        """RAG 检索 + LLM 流式 SSE，复用 AskView 核心逻辑"""
        from django.http import StreamingHttpResponse
        from utils.sse import _format_sse, build_references_events

        # 敏感内容拦截：与文本通道 AskView 一致，防止经语音通道绕过
        sensitive_result = check_sensitive(question)
        if sensitive_result.is_sensitive:
            SensitiveLog.objects.create(
                user=user,
                question=question,
                matched_rules=sensitive_result.matched_rules,
                matched_texts=sensitive_result.matched_texts,
                refuse_message=sensitive_result.refuse_message,
            )
            return Response(
                {
                    'detail': sensitive_result.refuse_message,
                    'code': ErrorCode.SENSITIVE_CONTENT.value,
                    'matched_rules': sensitive_result.matched_rules,
                },
                status=status.HTTP_400_BAD_REQUEST,
            )

        # 语音通道与文本通道复用同一套意图路由：时间/文件管理问题走确定性数据库查询，
        # 不交给 RAG 或模型猜时间。
        from utils.query_router import route_question
        from utils.data_query import execute_query, build_data_query_prompt
        route = route_question(question, user)
        is_data_query = route['type'] == 'data_query'

        user_context = {
            'user_id': user.id, 'role': user.role,
            'college_id': user.college_id, 'department_id': user.department_id,
        }
        # 语音通道与文本通道一致：教师/领导走证据严谨模式
        strict_evidence = rag.requires_evidence_answer(user.role)
        parsed = {} if is_data_query else parse_query(question, user_context)

        # 处理或创建会话
        if conversation_id:
            conv = get_object_or_404(Conversation, id=conversation_id, user=user)
        else:
            conv = Conversation.objects.create(user=user, title=question[:50])
        ChatMessage.objects.create(conversation=conv, role='user', content=question)

        # 写查询日志（先创建，hits 在 generate() 内 RAG 检索后回填）
        log = QueryLog.objects.create(
            user=user, question=question, parsed_filters=parsed,
            hit_count=0, top_doc_ids=[],
            conversation=conv,
        )

        ai_msg_ref = [None]  # mutable holder, set after stream

        def generate():
            full_answer = ''
            first_ts = None  # 思考时长终点：首个 token 到达时刻
            t0 = time.time()
            try:
                # 1. 推送 ASR 识别结果（语音转文字）
                yield _format_sse('asr_text', {'text': question})

                # 1.1 文件管理/时间类问题：确定性数据库查询，不走向量检索
                if is_data_query:
                    query_result = execute_query(route, user)
                    messages = build_data_query_prompt(question, query_result)
                    collected = []
                    for token in llm_client.chat_stream(
                        messages, temperature=0.3, max_tokens=1024,
                    ):
                        if token and first_ts is None:
                            first_ts = time.time()
                        if token:
                            collected.append(token)
                            yield _format_sse('token', {'content': token})
                    full_answer = ''.join(collected)
                    ai_msg = ChatMessage.objects.create(
                        conversation=conv, role='assistant', content=full_answer,
                    )
                    ai_msg_ref[0] = ai_msg
                    log.hit_count = 0
                    log.response_ms = int((first_ts - t0) * 1000) if first_ts else 0
                    log.save()
                    yield _format_sse('done', {'message_id': ai_msg.id})
                    return

                # 2. RAG 检索（在 asr_text 推送之后执行）
                hits = rag.retrieve(
                    question=question, user_context=user_context,
                    parsed_filters=parsed, top_k=rag.RAG_TOP_K,
                )
                # 标签穷举：命中唯一标签且含列举意图时给出全量文件清单
                tag_list_name = None
                tag_listing, tag_list_name = rag.try_expand_tag_listing(
                    question, user_context,
                )
                if tag_listing is not None:
                    listed_ids = {r['doc_id'] for r in tag_listing}
                    hits = tag_listing + [
                        h for h in hits if h.get('doc_id') not in listed_ids
                    ]

                # 穷举类问题扩展：名单类查询拉取目标文档全部分块，避免名单被截断
                enum_doc_title = None
                if hits and tag_list_name is None:
                    hits, enum_doc_title = rag.try_expand_enumeration(
                        question, hits, user_context,
                    )

                # 证据严谨模式：知识库无可靠命中时直接拒答，不调用 LLM 猜测
                if strict_evidence:
                    top_score = max((h.get('score', 0) for h in hits), default=0.0)
                    if not hits or top_score < rag.active_admin_min_score():
                        full_answer = '知识库暂无相关资料，无法给出可靠回答。'
                        first_ts = time.time()
                        yield _format_sse('token', {'content': full_answer})
                        ai_msg = ChatMessage.objects.create(
                            conversation=conv, role='assistant', content=full_answer,
                        )
                        ai_msg_ref[0] = ai_msg
                        log.response_ms = int((first_ts - t0) * 1000) if first_ts else 0
                        log.save()
                        yield _format_sse('done', {'message_id': ai_msg.id})
                        return

                llm_q = question
                if tag_list_name:
                    llm_q = (
                        f'{question}\n\n（系统已按标签「{tag_list_name}」检索到该标签下的'
                        f'全部文档（共{len(tag_listing)}份，参考资料每份一条）。'
                        f'请完整罗列所有文件的名称，不得省略，不得用"等"字概括；'
                        f'并提示用户可在参考来源中查看或下载对应文件。）'
                    )
                messages = rag.build_rag_prompt(
                    llm_q, hits,
                    max_chars=rag.ENUM_CONTEXT_MAX_CHARS if (enum_doc_title or tag_list_name) else rag.CONTEXT_MAX_CHARS,
                    strict_evidence=strict_evidence,
                )

                # 更新查询日志的 hits 信息
                log.hit_count = len(hits)
                log.top_doc_ids = [h['doc_id'] for h in hits]

                # 检索无结果时检查未索引文档（与文本通道 AskView 行为一致）
                pending_docs = []
                if not hits and not rag._is_time_question(question):
                    pending_docs = rag.find_pending_index_docs(question, user_context)

                # 3. LLM 流式输出（穷举类问题放宽输出上限防止名单尾部截断）
                for chunk in llm_client.chat_stream(
                    messages,
                    temperature=0.1 if strict_evidence else 0.3,
                    max_tokens=4096 if (enum_doc_title or tag_list_name) else 2048,
                ):
                    if chunk and first_ts is None:
                        first_ts = time.time()  # 思考时长终点：首字到达
                    full_answer += chunk
                    yield _format_sse('token', {'content': chunk})

                # 依据核验：语音回答同样要求有原文支持，未通过时追加提示
                grounding = None
                if strict_evidence:
                    grounding = rag.validate_answer_grounding(full_answer, hits)
                    notice = rag.build_grounding_notice(grounding)
                    if notice:
                        full_answer += notice
                        yield _format_sse('token', {'content': notice})

                references = build_references_events(
                    hits, user.role, user.id, user_context=user_context,
                    include_detail=strict_evidence,
                )
                persisted_refs = references.get('references_detail', [])
                ai_msg = ChatMessage.objects.create(
                    conversation=conv, role='assistant', content=full_answer,
                    references=persisted_refs,
                )
                ai_msg_ref[0] = ai_msg
                # 思考时长口径：首 token 到达耗时；未收到任何 token 回填 0（统计端 >0 过滤）
                log.response_ms = int((first_ts - t0) * 1000) if first_ts else 0
                log.save()
                if 'references' in references:
                    yield _format_sse('references', references['references'])
                if 'references_detail' in references and (
                    user.role in ('admin', 'super_admin', 'reviewer') or strict_evidence
                ):
                    yield _format_sse('references_detail', references['references_detail'])
                # 未索引文档提示（知识库有匹配文件但暂不可检索，不作为 LLM 来源）
                if pending_docs:
                    yield _format_sse('pending_docs', {
                        'count': len(pending_docs),
                        'summary': (
                            '已找到相关知识库文件，但尚未完成索引，'
                            '暂时无法基于正文回答'
                        ),
                        'docs': pending_docs,
                    })
                if grounding is not None:
                    yield _format_sse('grounding', {
                        'verified': grounding['verified'],
                        'issues': grounding['issues'][:5],
                        'citation_count': len(grounding.get('citation_indices') or []),
                    })
                yield _format_sse('done', {'message_id': ai_msg.id})
            except GeneratorExit:
                raise
            except Exception as e:
                logger.error(f'LLM 流式输出失败: {e}')
                log.response_ms = int((first_ts - t0) * 1000) if first_ts else 0
                try:
                    log.save()
                except Exception:
                    pass
                yield _format_sse('error', {'message': '回答生成失败，请重试', 'code': ErrorCode.SSE_ERROR.value})

        response = StreamingHttpResponse(generate(), content_type='text/event-stream')
        response['Cache-Control'] = 'no-cache'
        response['X-Accel-Buffering'] = 'no'
        response['X-Message-Id'] = str(log.id)
        return response
class HotQuestionsView(APIView):
    """
    热点问题广场 — "大家都在问"

    GET /api/chat/hot-questions/?days=7&top_k=10

    ⚠ 安全修复：
        1. 仅对已登录用户开放（不再 AllowAny），避免匿名爬取原始提问
        2. days / top_k 均有上限，防止扩大查询范围拖垮数据库
        3. 仅展示出现 ≥ 3 次的问题，降低单次提问泄露概率

    TODO（上线后重构）：
        直接聚合 ChatMessage 原文仍有 PII 泄露风险。应改为：
        - 仅展示人工审核后的 FAQ 条目（可由管理员从热点面板标记）
        - 或对问题做聚类+脱敏后只返回摘要
    """
    permission_classes = [permissions.IsAuthenticated]

    # 排除关键词（不区分大小写）：包含这些关键词的内容将被过滤掉
    EXCLUDE_KEYWORDS = [
        # 无意义闲聊/问候
        '你好', '早上好', '下午好', '晚上好', '大家好',
        '哈哈哈', '呵呵', '嘿嘿', '嘻嘻', '嘿嘿嘿',
        '再见', '拜拜', '88',
        # 垃圾/测试内容
        '测试', 'test', 'ceshi', 'asdf', 'qwerty',
        # 无意义数字/符号
        '111', '222', '333', '123', '1234', '12345',
        '999', '000',
        # 无关话题
        '一加一', '1+1', '2+2', '3+3',
        '生日快乐', 'happy birthday', '新年快乐', '节日快乐',
        '天气', '天气预报',
        # 身份询问
        '你是谁', '你叫什么', '谁是你',
        # 无意义重复字符序列
        '一二三', '一二三四五',
    ]

    # 仅当内容长度超过此值时计入热点（单位：字符）
    MIN_CONTENT_LENGTH = 4
    MIN_OCCURRENCES = 3  # 至少出现 3 次才进热点，降低单次提问泄露概率

    @staticmethod
    def _is_noise(content: str) -> bool:
        """Python 层二次过滤：检测 SQL 层面难以表达的噪音模式"""
        import re
        stripped = content.strip()
        # 去掉常见标点后检查是否全是非中文字符
        no_punct = re.sub(r'[，。！？、；：""''（）\-\s\d\w]', '', stripped)
        if no_punct and all('一' <= c <= '鿿' for c in no_punct):
            # 有中文，检查是否重复模式：去重后字符太少 → 反复重复几个字
            unique_chars = set(no_punct)
            if len(unique_chars) <= 2 and len(no_punct) >= 4:
                return True
        return False

    def get(self, request, *args, **kwargs):
        # 参数边界，防止滥查
        try:
            days = max(1, min(int(request.query_params.get('days', 7)), 30))
            top_k = max(1, min(int(request.query_params.get('top_k', 10)), 20))
        except (TypeError, ValueError):
            days, top_k = 7, 10

        since = timezone.now() - timezone.timedelta(days=days)

        from django.db.models import Count, Q

        # 构建排除条件：内容包含任一排除关键词
        exclude_q = Q()
        for keyword in self.EXCLUDE_KEYWORDS:
            exclude_q |= Q(content__icontains=keyword)

        # 构建长度过滤条件：太短的文本（纯表情、单个词）视为无意义
        from django.db.models.functions import Length

        questions_qs = (
            ChatMessage.objects
            .filter(role='user', created_at__gte=since)
            .annotate(content_len=Length('content'))
            .filter(content_len__gte=self.MIN_CONTENT_LENGTH)
            .exclude(exclude_q)
            .values('content')
            .annotate(count=Count('id'))
            .filter(count__gte=self.MIN_OCCURRENCES)
            .order_by('-count')[:top_k * 2]  # 多取一些，留给 Python 层二次过滤
        )

        results = []
        for item in questions_qs:
            if len(results) >= top_k:
                break
            if self._is_noise(item['content']):
                continue
            results.append({
                'question': item['content'],
                'count': item['count'],
            })

        return Response(results)
