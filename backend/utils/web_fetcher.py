"""
实时网页抓取工具（轻量，不存储，不分块，不索引）

用于智能体在对话中按需获取网页内容并分析。
区别于爬虫（crawler.py）：不存储到知识库，不索引到向量库，用完即弃。
"""
import ipaddress
import logging
import re
import socket
from typing import Optional
from urllib.parse import urlsplit, urlunsplit

import requests
from bs4 import BeautifulSoup
from requests.adapters import HTTPAdapter

logger = logging.getLogger(__name__)

# SSRF 防护：禁止访问的 IP 段（回环/私网/链路本地/保留/组播/广播/未指定/云元数据）
_BLOCKED_IP_NETWORKS = [
    ipaddress.ip_network('0.0.0.0/8'),
    ipaddress.ip_network('10.0.0.0/8'),
    ipaddress.ip_network('100.64.0.0/10'),
    ipaddress.ip_network('127.0.0.0/8'),
    ipaddress.ip_network('169.254.0.0/16'),
    ipaddress.ip_network('172.16.0.0/12'),
    ipaddress.ip_network('192.0.0.0/24'),
    ipaddress.ip_network('192.0.2.0/24'),
    ipaddress.ip_network('192.168.0.0/16'),
    ipaddress.ip_network('198.18.0.0/15'),
    ipaddress.ip_network('198.51.100.0/24'),
    ipaddress.ip_network('203.0.113.0/24'),
    ipaddress.ip_network('224.0.0.0/4'),
    ipaddress.ip_network('240.0.0.0/4'),
    ipaddress.ip_network('255.255.255.255/32'),
]
_BLOCKED_IP_NETWORKS += [
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('::/128'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('ff00::/8'),
]


def _normalize_ip(ip_str: str):
    """解析 IP；IPv4-mapped IPv6（如 ::ffff:127.0.0.1）还原为 IPv4。"""
    try:
        ip = ipaddress.ip_address(ip_str.split('%')[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip


def _is_blocked_ip(ip_str: str) -> bool:
    """判断单个 IP 是否落入禁止访问段。"""
    ip = _normalize_ip(ip_str)
    if ip is None:
        return True  # 无法解析的 IP 一律拦截
    if not ip.is_global:
        return True
    return any(ip in net for net in _BLOCKED_IP_NETWORKS)


def _resolve_safe_target(url: str):
    """校验 URL 并固定本次请求使用的 IP。

    Returns:
        (ok, reason, parts, ip_str)
    """
    try:
        parts = urlsplit(url)
    except ValueError as e:
        return False, f'URL 格式非法: {e}', None, None

    if parts.scheme not in ('http', 'https'):
        return False, f'仅支持 http/https 协议，收到: {parts.scheme or "(空)"}', None, None
    if not parts.hostname:
        return False, 'URL 缺少主机名', None, None
    if parts.username or parts.password:
        return False, 'URL 不允许包含用户凭据', None, None

    try:
        port = parts.port
    except ValueError:
        return False, 'URL 端口不合法', None, None
    if port is not None and port not in (80, 443):
        return False, f'仅允许 80/443 端口，收到: {port}', None, None

    host = parts.hostname

    # 主机名是 IP 字面量 → 直接校验
    try:
        literal_ip = ipaddress.ip_address(host)
    except ValueError:
        literal_ip = None

    if literal_ip is not None:
        if _is_blocked_ip(host):
            return False, f'禁止访问内网/保留地址: {host}', None, None
        return True, '', parts, str(literal_ip)

    # 域名 → 解析全部 IP 并逐一校验，随后固定使用其中一个地址连接
    try:
        addrinfos = socket.getaddrinfo(
            host,
            port or (443 if parts.scheme == 'https' else 80),
            type=socket.SOCK_STREAM,
        )
    except OSError as e:
        return False, f'域名解析失败: {e}', None, None
    resolved = sorted({ai[4][0] for ai in addrinfos})
    if not resolved:
        return False, f'域名无法解析: {host}', None, None
    for ip_str in resolved:
        if _is_blocked_ip(ip_str):
            return False, f'域名 {host} 解析到禁止访问的地址: {ip_str}', None, None

    return True, '', parts, resolved[0]


def validate_target_url(url: str) -> tuple[bool, str]:
    """SSRF 防护：校验待抓取 URL 是否允许访问。

    Returns:
        (是否允许, 拒绝原因或空串)
    """
    ok, reason, _parts, _ip = _resolve_safe_target(url)
    return ok, reason


class _PinnedHTTPSAdapter(HTTPAdapter):
    """把 HTTPS 连接固定到已校验 IP，同时保留原域名的 SNI 与证书校验。"""

    def __init__(self, server_hostname: str, **kwargs):
        self._server_hostname = server_hostname
        super().__init__(**kwargs)

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        pool_kwargs['server_hostname'] = self._server_hostname
        pool_kwargs['assert_hostname'] = self._server_hostname
        return super().init_poolmanager(connections, maxsize, block, **pool_kwargs)


def _request_once(url: str, timeout: int):
    """对已校验并固定 IP 的目标发起一次不跟随重定向的 GET 请求。"""
    ok, reason, parts, ip = _resolve_safe_target(url)
    if not ok:
        raise ValueError(reason)

    ip_host = f'[{ip}]' if ':' in ip else ip
    netloc = f'{ip_host}:{parts.port}' if parts.port is not None else ip_host
    ip_url = urlunsplit((parts.scheme, netloc, parts.path or '/', parts.query, ''))

    headers = dict(HEADERS)
    host_header = parts.hostname
    if parts.port is not None:
        host_header = f'{host_header}:{parts.port}'
    headers['Host'] = host_header

    session = requests.Session()
    session.trust_env = False  # 不读取环境代理，避免代理绕过 SSRF 校验
    if parts.scheme == 'https':
        session.mount('https://', _PinnedHTTPSAdapter(parts.hostname))
    else:
        session.mount('http://', HTTPAdapter())
    try:
        return session.get(
            ip_url,
            headers=headers,
            timeout=timeout,
            allow_redirects=False,
        )
    finally:
        session.close()


def _assert_safe_url(url: str) -> None:
    """校验 URL 安全，不通过则抛 ValueError（调用方应捕获）。"""
    ok, reason = validate_target_url(url)
    if not ok:
        raise ValueError(reason)

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "zh-CN,zh;q=0.9",
}

REQUEST_TIMEOUT = 15
MAX_CONTENT_CHARS = 6000  # 单页最多取前 6000 字


def fetch_page(url: str, allow_playwright: bool = True) -> Optional[str]:
    """抓取单页并提取正文（纯文本），供 LLM 实时分析。

    Args:
        url: 目标网页 URL
        allow_playwright: 是否允许 Playwright 兜底渲染。用户问题触发的抓取应传 False，
            避免浏览器再次解析域名绕过 SSRF 校验。

    Returns:
        提取的正文文本，失败返回 None
    """
    # SSRF 防护：禁止内网/保留地址
    ok, reason = validate_target_url(url)
    if not ok:
        logger.warning(f'SSRF 拦截: {url} - {reason}')
        return None

    try:
        resp = _request_once(url, REQUEST_TIMEOUT)
        resp.raise_for_status()
        resp.encoding = resp.apparent_encoding or 'utf-8'
    except Exception as e:
        logger.warning(f'网页抓取失败: {url} - {e}')
        return None

    # 手动跟随最多 3 次重定向，每次均做 SSRF 校验并固定目标 IP
    for _ in range(3):
        location = resp.headers.get('Location')
        if not location or resp.status_code not in (301, 302, 303, 307, 308):
            break
        next_url = requests.compat.urljoin(url, location)
        ok, reason = validate_target_url(next_url)
        if not ok:
            logger.warning(f'SSRF 拦截（重定向）: {next_url} - {reason}')
            return None
        try:
            resp = _request_once(next_url, REQUEST_TIMEOUT)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or 'utf-8'
        except Exception as e:
            logger.warning(f'网页抓取失败（重定向）: {next_url} - {e}')
            return None
        url = next_url

    html = resp.text

    # 检测 JS 渲染页面，尝试 Playwright 兜底
    from utils.js_renderer import is_js_rendered, render_page
    if is_js_rendered(html):
        if allow_playwright:
            logger.info('检测到 JS 渲染页面，尝试 Playwright: %s', url)
            rendered = render_page(url)
            if rendered:
                html = rendered
        else:
            logger.info('检测到 JS 渲染页面，但用户触发抓取已禁用 Playwright: %s', url)

    soup = BeautifulSoup(html, 'lxml')

    # 提取标题
    title = ''
    h1 = soup.find('h1')
    if h1:
        title = h1.get_text(strip=True)
    elif soup.title:
        title = soup.title.get_text(strip=True)

    # 提取正文：尝试常见的内容容器
    content_selectors = [
        {'class_': 'content'},
        {'class_': 'article'},
        {'class_': 'detail'},
        {'class_': 'main'},
        {'class_': re.compile(r'article|content|detail|main', re.I)},
        {'id': re.compile(r'article|content|detail|main', re.I)},
    ]
    content_div = None
    for sel in content_selectors:
        content_div = soup.find('div', **sel)
        if content_div and len(content_div.get_text(strip=True)) > 100:
            break

    if content_div:
        for tag in content_div.find_all(['script', 'style', 'nav', 'footer', 'header']):
            tag.decompose()
        body = content_div.get_text(separator='\n', strip=True)
    else:
        # 兜底：取 body 所有段落
        body_tag = soup.find('body')
        if body_tag:
            for tag in body_tag.find_all(['script', 'style', 'nav', 'footer', 'header']):
                tag.decompose()
            paras = body_tag.find_all('p')
            texts = [p.get_text(strip=True) for p in paras if p.get_text(strip=True)]
            body = '\n\n'.join(texts)
        else:
            body = ''

    # 拼接结果
    result = ''
    if title:
        result += f'标题：{title}\n\n'
    result += body[:MAX_CONTENT_CHARS]

    if len(body) > MAX_CONTENT_CHARS:
        result += '\n\n...（内容过长，仅展示前 {MAX_CONTENT_CHARS} 字）'

    return result if len(result) > 50 else None
