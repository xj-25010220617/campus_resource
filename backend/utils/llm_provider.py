"""
LLM Provider 抽象 — 聊天/视觉模型可插拔。

设计目标：问答智能体模型后期很可能切换为本地部署（vLLM / Ollama 等），
把「对话/视觉」这一层抽成 Provider，业务代码只依赖 `llm_client.chat*` 接口，
切换后端只需改 `LLM_PROVIDER` 环境变量，不改任何调用方。

当前实现：
- QwenProvider：OpenAI 兼容接口（现状实际走 DeepSeek，经 QWEN_* 变量回退）
- LocalProvider：本地模型占位，后期接入
"""
import asyncio
import json as _json
import logging
import threading
import time
from typing import AsyncGenerator, Generator, List, Optional

import requests
from django.conf import settings

from .http_client import ExternalClient

logger = logging.getLogger(__name__)

# 重试配置
MAX_RETRIES = 3
RETRY_BACKOFF_BASE = 2  # 指数退避基数（秒）


class LLMTimeoutError(Exception):
    """LLM 请求超时或最终失败（重试次数由 LLM_MAX_RETRIES/LLM_STREAM_MAX_RETRIES 控制）。"""


def _retry_sleep(attempt: int):
    """指数退避等待"""
    delay = RETRY_BACKOFF_BASE ** attempt
    time.sleep(delay)


# ------------------------------------------------------------------
# 出站并发闸门
# 学校 vLLM 端点实测有效并发仅约 2 路，超出后请求互相排队、首字延迟
# 骤增甚至超时。所有出站 LLM 调用统一在此排队，由应用层控制并发，
# 避免把压力直接打给模型（同步用 BoundedSemaphore，异步按事件循环隔离）。
# ------------------------------------------------------------------
_sync_sem = None
_sync_sem_lock = threading.Lock()
_async_sems: dict = {}
_async_sems_lock = threading.Lock()


def _max_concurrency() -> int:
    try:
        return max(1, int(getattr(settings, 'LLM_MAX_CONCURRENCY', 2)))
    except (TypeError, ValueError):
        return 2


def _queue_timeout() -> float:
    try:
        return max(1.0, float(getattr(settings, 'LLM_QUEUE_TIMEOUT', 30.0)))
    except (TypeError, ValueError):
        return 30.0


def _get_sync_semaphore() -> threading.BoundedSemaphore:
    global _sync_sem
    if _sync_sem is None:
        with _sync_sem_lock:
            if _sync_sem is None:
                _sync_sem = threading.BoundedSemaphore(_max_concurrency())
    return _sync_sem


def _get_async_semaphore(loop) -> asyncio.Semaphore:
    """按事件循环惰性创建异步信号量。

    asyncio.Semaphore 绑定事件循环，不能跨 loop 复用（测试会反复新建 loop）。
    """
    key = id(loop)
    with _async_sems_lock:
        sem = _async_sems.get(key)
        if sem is None:
            sem = asyncio.Semaphore(_max_concurrency())
            _async_sems[key] = sem
        return sem


def _acquire_sync_slot() -> bool:
    """抢占一个同步出站槽位，超时返回 False。"""
    return _get_sync_semaphore().acquire(timeout=_queue_timeout())


def _release_sync_slot() -> None:
    try:
        _get_sync_semaphore().release()
    except ValueError:  # 释放次数超过占用（理论上不会发生）
        logger.warning('LLM 并发信号量释放异常')


def _normalize_base_url(base_url: str) -> str:
    """归一化 base_url：容忍末尾斜杠与已带 /v1 的写法。

    代码统一拼接 `{base}/v1/chat/completions`，因此传入
    `https://token.nsu.edu.cn/v1/` 时必须先去掉 /v1，否则会拼出
    `/v1/v1/chat/completions` 直接 404。
    """
    base = (base_url or '').strip().rstrip('/')
    if base.endswith('/v1'):
        base = base[:-3]
    return base


def _resolve_thinking_mode(base_url: str) -> str:
    """决定关思考参数风格。auto 时按 base_url 判断后端类型。"""
    mode = (getattr(settings, 'LLM_THINKING_MODE', 'auto') or 'auto').strip().lower()
    if mode in ('chat_template', 'thinking', 'off'):
        return mode
    low = (base_url or '').lower()
    if 'deepseek' in low:
        return 'thinking'
    if 'nsu.edu.cn' in low or 'vllm' in low:
        return 'chat_template'
    return 'off'


def _check_ascii(name: str, value: str) -> bool:
    """检查 API Key / Base URL 是否为纯 ASCII。

    urllib3 用 latin-1 编码 HTTP 请求头，值里一旦混入非 ASCII 字符（中文、
    emoji、不可见字符，通常是复制粘贴带入），请求会在发送前直接抛
    `UnicodeEncodeError: 'latin-1' codec can't encode characters ...`。
    这里提前校验，把"3 次重试后静默降级 Mock"变成一行可定位的错误日志。
    """
    if value and any(ord(ch) > 127 for ch in value):
        logger.error(
            f'{name} 含非 ASCII 字符: {value[:24]!r}。'
            '通常是复制粘贴带入的中文/emoji/隐藏字符，请重新从控制台复制。'
        )
        return False
    return True


class LLMProvider:
    """聊天/视觉模型 Provider 抽象基类。"""

    def chat(self, messages: List[dict], model: str = None, temperature: float = 0.7, max_tokens: int = 2048,
             timeout: float = None, max_retries: int = None) -> Optional[str]:
        raise NotImplementedError

    def chat_stream(self, messages: List[dict], model: str = None, temperature: float = 0.3, max_tokens: int = 2048) -> Generator[str, None, None]:
        raise NotImplementedError

    async def chat_stream_async(self, messages: List[dict], model: str = None, temperature: float = 0.3, max_tokens: int = 2048) -> AsyncGenerator[str, None]:
        raise NotImplementedError

    def chat_vision(self, text: str, image_data_urls: List[str], model: str = None, temperature: float = 0.0, max_tokens: int = 800) -> Optional[str]:
        raise NotImplementedError


class QwenProvider(LLMProvider):
    """OpenAI 兼容接口的聊天实现（当前实际走 DeepSeek，经 QWEN_* 变量回退）。"""

    def __init__(self, api_key=None, base_url=None, chat_model=None, vl_model=None):
        """可选参数用于构造独立的视觉 Provider（不与主对话模型共用端点）。"""
        self.api_key = getattr(settings, 'QWEN_API_KEY', '') if api_key is None else api_key
        self.base_url = _normalize_base_url(
            (getattr(settings, 'QWEN_BASE_URL', 'https://dashscope.aliyuncs.com/compatible-mode')
             if base_url is None else base_url)
        )
        self.chat_model = chat_model if chat_model is not None else getattr(settings, 'QWEN_CHAT_MODEL', 'qwen-flash')
        self.vl_model = vl_model if vl_model is not None else getattr(settings, 'QWEN_VL_MODEL', 'qwen-vl-plus')
        # 关思考参数风格按后端自动选择，避免把 DeepSeek 的 thinking 参数
        # 发给 vLLM（会被忽略，导致推理模型吃满 max_tokens 返回空内容）。
        self.thinking_mode = _resolve_thinking_mode(self.base_url)

    @property
    def headers(self):
        return {
            'Authorization': f'Bearer {self.api_key}',
            'Content-Type': 'application/json',
        }

    @property
    def thinking_off_body(self) -> dict:
        if self.thinking_mode == 'chat_template':
            return {'chat_template_kwargs': {'enable_thinking': False}}
        if self.thinking_mode == 'thinking':
            return {'thinking': {'type': 'disabled'}}
        return {}

    def chat(self, messages, model=None, temperature=0.7, max_tokens=2048,
             timeout=None, max_retries=None):
        if not self.api_key:
            return self._mock_chat(messages)

        # 意图分类等内部短调用可传入更短超时与更少重试次数，避免继承
        # 通用对话的长超时/多次指数退避（最长可能阻塞数分钟）。
        retries = (
            max(1, int(getattr(settings, 'LLM_MAX_RETRIES', MAX_RETRIES)))
            if max_retries is None else max(1, int(max_retries))
        )
        allow_timeout_retry = bool(getattr(settings, 'LLM_RETRY_ON_TIMEOUT', True))
        request_kwargs = {}
        if timeout is not None:
            request_kwargs['timeout'] = timeout

        if not _acquire_sync_slot():
            logger.warning('Chat 并发队列等待超时（LLM_MAX_CONCURRENCY=%d）', _max_concurrency())
            return None
        try:
            last_error = None
            for attempt in range(retries):
                try:
                    # 学校推理模型偶尔不遵守关思考参数，会在正文前先思考；
                    # 小 max_tokens 会被思考吃满，导致空 content 或半截 JSON。
                    # 对 ≤512 的小任务调用，被 length 截断时自动放大预算重试。
                    call_max_tokens = max_tokens
                    for _escalate in range(3):
                        body = {
                            'model': model or self.chat_model,
                            'messages': messages,
                            'temperature': temperature,
                            'max_tokens': call_max_tokens,
                            'stream': False,
                        }
                        body.update(self.thinking_off_body)
                        resp = ExternalClient.post(
                            'llm_chat',
                            f'{self.base_url}/v1/chat/completions',
                            headers=self.headers,
                            json=body,
                            **request_kwargs,
                        )
                        resp.raise_for_status()
                        data = resp.json()
                        choices = data.get('choices') or []
                        msg = (choices[0].get('message') or {}) if choices else {}
                        finish_reason = choices[0].get('finish_reason') if choices else None
                        content = msg.get('content')

                        if (finish_reason == 'length' and call_max_tokens <= 512
                                and call_max_tokens < 1024):
                            call_max_tokens = min(call_max_tokens * 4, 1024)
                            logger.info(
                                'Chat 输出被截断(finish_reason=length)，max_tokens 放大至 %d 重试',
                                call_max_tokens,
                            )
                            continue
                        if not content:
                            logger.warning(
                                'Chat 返回空内容 finish_reason=%s usage=%s',
                                finish_reason, data.get('usage'),
                            )
                            last_error = 'empty content'
                            break
                        return content
                    else:
                        last_error = 'truncated output'
                        break
                except requests.HTTPError as e:
                    # 4xx/5xx 重试只会放大排队压力，直接失败交给上层降级
                    last_error = e
                    logger.warning(f'Chat HTTP 错误 (attempt {attempt+1}/{retries}): {e}')
                    break
                except requests.Timeout as e:
                    last_error = e
                    logger.warning(f'Chat 超时 (attempt {attempt+1}/{retries})')
                    if not allow_timeout_retry:
                        break
                except requests.RequestException as e:
                    last_error = e
                    logger.warning(f'Chat 请求失败 (attempt {attempt+1}/{retries}): {e}')

                if attempt < retries - 1:
                    _retry_sleep(attempt + 1)

            logger.error(f'Chat 最终失败: {last_error}')
            return None
        finally:
            _release_sync_slot()

    def chat_vision(self, text, image_data_urls, model=None, temperature=0.0, max_tokens=800):
        if not image_data_urls:
            return None
        if not self.api_key:
            return self._mock_chat([{'role': 'user', 'content': text}])

        content = [{'type': 'text', 'text': text}]
        for data_url in image_data_urls:
            content.append({'type': 'image_url', 'image_url': {'url': data_url}})

        if not _acquire_sync_slot():
            logger.warning('Vision 并发队列等待超时（LLM_MAX_CONCURRENCY=%d）', _max_concurrency())
            return None
        try:
            last_error = None
            retries = max(1, int(getattr(settings, 'LLM_MAX_RETRIES', MAX_RETRIES)))
            for attempt in range(retries):
                try:
                    body = {
                        'model': model or self.vl_model,
                        'messages': [{'role': 'user', 'content': content}],
                        'temperature': temperature,
                        'max_tokens': max_tokens,
                        'stream': False,
                    }
                    body.update(self.thinking_off_body)
                    resp = ExternalClient.post(
                        'llm_vision',
                        f'{self.base_url}/v1/chat/completions',
                        headers=self.headers,
                        json=body,
                    )
                    resp.raise_for_status()
                    data = resp.json()
                    content = ((data.get('choices') or [{}])[0].get('message') or {}).get('content')
                    if not content:
                        logger.warning('Vision 返回空内容')
                        last_error = 'empty content'
                        break
                    return content
                except requests.HTTPError as e:
                    last_error = e
                    logger.warning(f'Vision HTTP 错误 (attempt {attempt+1}/{retries}): {e}')
                    break
                except requests.Timeout as e:
                    last_error = e
                    logger.warning(f'Vision 超时 (attempt {attempt+1}/{retries})')
                except requests.RequestException as e:
                    last_error = e
                    logger.warning(f'Vision 请求失败 (attempt {attempt+1}/{retries}): {e}')

                if attempt < retries - 1:
                    _retry_sleep(attempt + 1)

            logger.error(f'Vision 最终失败: {last_error}')
            return None
        finally:
            _release_sync_slot()

    def chat_stream(self, messages, model=None, temperature=0.3, max_tokens=2048):
        if not self.api_key:
            yield from self._mock_stream(messages)
            return

        if not _check_ascii('QWEN_API_KEY', self.api_key):
            raise LLMTimeoutError('QWEN_API_KEY 含非 ASCII 字符，请检查配置后重试')

        if not _acquire_sync_slot():
            raise LLMTimeoutError('AI 服务繁忙，请稍后重试')

        try:
            stream_encoding = getattr(settings, 'LLM_STREAM_ENCODING', 'utf-8') or 'utf-8'
            retries = max(1, int(getattr(settings, 'LLM_STREAM_MAX_RETRIES', 1)))
            last_error = None
            yielded_any = False
            for attempt in range(retries):
                try:
                    body = {
                        'model': model or self.chat_model,
                        'messages': messages,
                        'temperature': temperature,
                        'max_tokens': max_tokens,
                        'stream': True,
                    }
                    body.update(self.thinking_off_body)
                    resp = ExternalClient.post(
                        'llm_stream',
                        f'{self.base_url}/v1/chat/completions',
                        headers=self.headers,
                        json=body,
                        stream=True,
                    )
                    resp.raise_for_status()
                    # vLLM/学校网关的 SSE 响应头常不带 charset，requests 会按
                    # ISO-8859-1 解码导致中文乱码，这里强制使用 UTF-8。
                    resp.encoding = stream_encoding

                    for line in resp.iter_lines(decode_unicode=True):
                        if not line or line.startswith(':'):
                            continue
                        if line.startswith('data: '):
                            data_str = line[6:]
                            if data_str.strip() == '[DONE]':
                                return
                            try:
                                chunk = _json.loads(data_str)
                                delta = chunk.get('choices', [{}])[0].get('delta', {})
                                content = delta.get('content', '')
                                if content:
                                    yielded_any = True
                                    yield content
                            except (_json.JSONDecodeError, KeyError, IndexError):
                                continue
                    return  # 正常结束
                except requests.HTTPError as e:
                    last_error = e
                    logger.warning(f'Stream HTTP 错误 (attempt {attempt+1}/{retries}): {e}')
                    break
                except requests.Timeout as e:
                    last_error = e
                    logger.warning(f'Stream 超时 (attempt {attempt+1}/{retries})')
                    # 流式超时不重试：已输出的内容会重复，且学校端点并发有限
                    break
                except requests.RequestException as e:
                    last_error = e
                    logger.warning(f'Stream 请求失败 (attempt {attempt+1}/{retries}): {e}')
                    if yielded_any:
                        break

                if attempt < retries - 1:
                    _retry_sleep(attempt + 1)

            logger.error(f'Stream 最终失败: {last_error}')
            raise LLMTimeoutError(f'AI 回答超时：{last_error}')
        finally:
            # 生成器提前关闭（客户端断连）时也会走到这里，确保槽位归还
            _release_sync_slot()

    async def chat_stream_async(self, messages, model=None, temperature=0.3, max_tokens=2048):
        if not self.api_key:
            for char in self._mock_chat(messages):
                yield char
            return

        try:
            import httpx
        except ImportError:
            logger.error('httpx 未安装，回退到同步 mock')
            for char in self._mock_chat(messages):
                yield char
            return

        loop = asyncio.get_running_loop()
        sem = _get_async_semaphore(loop)
        try:
            await asyncio.wait_for(sem.acquire(), timeout=_queue_timeout())
        except asyncio.TimeoutError:
            raise LLMTimeoutError('AI 服务繁忙，请稍后重试')

        try:
            stream_encoding = getattr(settings, 'LLM_STREAM_ENCODING', 'utf-8') or 'utf-8'
            retries = max(1, int(getattr(settings, 'LLM_STREAM_MAX_RETRIES', 1)))
            last_error = None
            yielded_any = False
            for attempt in range(retries):
                try:
                    async with httpx.AsyncClient(timeout=120.0) as client:
                        async with client.stream(
                            'POST',
                            f'{self.base_url}/v1/chat/completions',
                            headers=self.headers,
                            json={
                                'model': model or self.chat_model,
                                'messages': messages,
                                'temperature': temperature,
                                'max_tokens': max_tokens,
                                'stream': True,
                                **self.thinking_off_body,
                            },
                        ) as resp:
                            resp.raise_for_status()
                            resp.encoding = stream_encoding
                            async for line in resp.aiter_lines():
                                if not line or line.startswith(':'):
                                    continue
                                if line.startswith('data: '):
                                    data_str = line[6:]
                                    if data_str.strip() == '[DONE]':
                                        return
                                    try:
                                        chunk = _json.loads(data_str)
                                        delta = chunk.get('choices', [{}])[0].get('delta', {})
                                        content = delta.get('content', '')
                                        if content:
                                            yielded_any = True
                                            yield content
                                    except (_json.JSONDecodeError, KeyError, IndexError):
                                        continue
                    return
                except Exception as e:
                    last_error = e
                    logger.warning(f'Async stream 失败 (attempt {attempt+1}/{retries}): {e}')
                    if yielded_any:
                        break

                if attempt < retries - 1:
                    _retry_sleep(attempt + 1)

            logger.error(f'Async stream 最终失败: {last_error}')
            for char in self._mock_chat(messages):
                yield char
        finally:
            # 异步生成器提前关闭（客户端断连）时同样归还槽位
            sem.release()

    @staticmethod
    def _mock_chat(messages):
        """开发阶段 Mock 对话"""
        last_msg = messages[-1]['content'] if messages else ''
        return f'[Mock LLM Response] 您的问题是：「{last_msg[:50]}...」。当前为开发模式，请配置 QWEN_API_KEY 后获取真实回答。'

    @staticmethod
    def _mock_stream(messages):
        """开发阶段 Mock 流式对话"""
        text = QwenProvider._mock_chat(messages)
        for char in text:
            yield char


class LocalProvider(LLMProvider):
    """本地模型占位 — 后期接入 vLLM / Ollama 等，当前未实现。"""

    def _not_ready(self):
        raise NotImplementedError('本地 LLM 尚未接入，请在 .env 设置 LLM_PROVIDER=qwen 使用云端模型')

    def chat(self, messages, model=None, temperature=0.7, max_tokens=2048,
             timeout=None, max_retries=None):
        self._not_ready()

    def chat_stream(self, messages, model=None, temperature=0.3, max_tokens=2048):
        self._not_ready()

    async def chat_stream_async(self, messages, model=None, temperature=0.3, max_tokens=2048):
        self._not_ready()

    def chat_vision(self, text, image_data_urls, model=None, temperature=0.0, max_tokens=800):
        self._not_ready()


def build_provider() -> LLMProvider:
    """按 LLM_PROVIDER 配置实例化 provider。"""
    provider_name = getattr(settings, 'LLM_PROVIDER', 'qwen')
    if provider_name == 'local':
        return LocalProvider()
    return QwenProvider()
