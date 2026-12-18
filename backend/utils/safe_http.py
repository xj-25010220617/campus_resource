"""统一的出站 HTTP 安全工具（SSRF 防护）。

所有访问外部 URL 的链路（网页分析、官网爬虫、Playwright 渲染）都应使用这里：
- validate_target_url：协议/端口/凭据校验 + DNS 全量解析校验（拒绝内网、保留地址）；
- make_safe_session：禁用环境代理；自定义连接池在建立连接时解析并固定 IP
  （socket 直连已校验的 IP，TLS 仍按原域名做 SNI 与证书校验），避免 DNS rebinding；
- 重定向由 requests 逐跳重新进入同一适配器，每一跳都会重新校验，无需调用方手动跟随。
"""
import ipaddress
import logging
import socket
from typing import Optional, Tuple
from urllib.parse import urlsplit

import requests
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError, NewConnectionError
from urllib3.util import connection as urllib3_connection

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
    ipaddress.ip_network('::1/128'),
    ipaddress.ip_network('::/128'),
    ipaddress.ip_network('fc00::/7'),
    ipaddress.ip_network('fe80::/10'),
    ipaddress.ip_network('ff00::/8'),
]

ALLOWED_PORTS = {None, 80, 443}


class SSRFBlockedError(requests.exceptions.ConnectionError):
    """请求因 SSRF 防护被拒绝。"""


class _SSRFBlockError(Exception):
    """内部信号：连接阶段解析到禁止访问的地址。"""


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


def _resolve_host(host: str) -> list:
    """解析主机名为 IP 列表；IP 字面量直接返回自身。"""
    try:
        ipaddress.ip_address(host)
    except ValueError:
        pass
    else:
        return [host]

    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except OSError as e:
        raise _SSRFBlockError(f'域名解析失败: {host} ({e})') from e

    ips = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if ip not in ips:
            ips.append(ip)
    if not ips:
        raise _SSRFBlockError(f'域名无法解析: {host}')
    return ips


def validate_target_url(url: str) -> Tuple[bool, str]:
    """SSRF 防护：校验待抓取 URL 是否允许访问。

    Returns:
        (是否允许, 拒绝原因或空串)
    """
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        return False, f'URL 格式非法: {e}'

    if parts.scheme not in ('http', 'https'):
        return False, f'仅支持 http/https 协议，收到: {parts.scheme or "(空)"}'
    if not parts.hostname:
        return False, 'URL 缺少主机名'
    if parts.username or parts.password:
        return False, 'URL 不允许包含用户凭据'
    if port not in ALLOWED_PORTS:
        return False, f'仅允许访问 80/443 端口，收到: {port}'

    host = parts.hostname

    try:
        ips = _resolve_host(host)
    except _SSRFBlockError as e:
        return False, str(e)

    for ip_str in sorted(ips):
        if _is_blocked_ip(ip_str):
            return False, f'域名 {host} 解析到禁止访问的地址: {ip_str}'

    return True, ''


def validate_target_url_or_raise(url: str) -> None:
    """校验 URL 安全，不通过则抛 ValueError。"""
    ok, reason = validate_target_url(url)
    if not ok:
        raise ValueError(reason)


def _resolve_pinned_ip(host: str, port: Optional[int]) -> str:
    """连接阶段解析并固定 IP：任一解析结果被禁止则整体拒绝。"""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if _is_blocked_ip(host):
            raise _SSRFBlockError(f'禁止访问内网/保留地址: {host}')
        return host

    try:
        infos = socket.getaddrinfo(host, port or 80, type=socket.SOCK_STREAM)
    except OSError as e:
        raise _SSRFBlockError(f'域名解析失败: {host} ({e})') from e

    candidates = []
    for family, _type, _proto, _canon, sockaddr in infos:
        ip = sockaddr[0]
        if _is_blocked_ip(ip):
            raise _SSRFBlockError(f'域名 {host} 解析到禁止访问的地址: {ip}')
        candidates.append((family, ip))
    if not candidates:
        raise _SSRFBlockError(f'域名无法解析: {host}')

    # 优先 IPv4，保持行为可预期
    for family, ip in candidates:
        if family == socket.AF_INET:
            return ip
    return candidates[0][1]


def _connect_pinned(conn, host: str, port: Optional[int]) -> socket.socket:
    """用固定 IP 建连（Host/SNI 仍使用原域名）。"""
    ip = _resolve_pinned_ip(host, port)
    try:
        return urllib3_connection.create_connection(
            (ip, port or (443 if conn.scheme == 'https' else 80)),
            conn.timeout,
            source_address=conn.source_address,
            socket_options=conn.socket_options,
        )
    except socket.timeout as e:
        raise ConnectTimeoutError(
            conn, f'Connection to {host} timed out. (connect timeout={conn.timeout})',
        ) from e
    except OSError as e:
        raise NewConnectionError(
            conn, f'Failed to establish a new connection: {e}',
        ) from e


class _PinnedHTTPConnection(HTTPConnection):
    def _new_conn(self):
        return _connect_pinned(self, self.host, self.port)


class _PinnedHTTPSConnection(HTTPSConnection):
    def _new_conn(self):
        return _connect_pinned(self, self.host, self.port)


class _PinnedHTTPConnectionPool(HTTPConnectionPool):
    ConnectionCls = _PinnedHTTPConnection


class _PinnedHTTPSConnectionPool(HTTPSConnectionPool):
    ConnectionCls = _PinnedHTTPSConnection


class _PinnedHTTPAdapter(HTTPAdapter):
    """在连接池层固定 DNS 解析结果，并忽略任何代理设置。"""

    def init_poolmanager(self, connections, maxsize, block=False, **pool_kwargs):
        super().init_poolmanager(connections, maxsize, block=block, **pool_kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            'http': _PinnedHTTPConnectionPool,
            'https': _PinnedHTTPSConnectionPool,
        }

    def send(self, request, stream=False, timeout=None, verify=True, cert=None, proxies=None):
        ok, reason = validate_target_url(request.url)
        if not ok:
            logger.warning('SSRF 拦截: %s - %s', request.url, reason)
            raise SSRFBlockedError(f'SSRF 拦截: {reason}')
        try:
            return super().send(
                request, stream=stream, timeout=timeout, verify=verify,
                cert=cert, proxies={},
            )
        except _SSRFBlockError as exc:
            logger.warning('SSRF 拦截（连接阶段）: %s - %s', request.url, exc)
            raise SSRFBlockedError(f'SSRF 拦截: {exc}') from exc


def make_safe_session(headers: Optional[dict] = None) -> requests.Session:
    """创建带 SSRF 防护的 requests.Session（固定 IP、禁用环境代理、逐跳校验重定向）。"""
    session = requests.Session()
    session.trust_env = False  # 不读取系统/环境变量中的代理配置
    adapter = _PinnedHTTPAdapter()
    session.mount('http://', adapter)
    session.mount('https://', adapter)
    if headers:
        session.headers.update(headers)
    return session
