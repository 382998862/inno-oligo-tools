# -*- coding: utf-8 -*-
"""
engine.net — 统一 HTTP 层：自动重试 + 公共 DNS 兜底解析。

为什么需要
----------
国内网络环境下访问 NCBI，运营商 DNS 会**间歇性**解析失败：
    socket.gaierror: [Errno 11002] getaddrinfo failed
这类抖动通常几秒内自愈，但足以让一次 BLAST 提交直接失败、整个 job 被标 error。
更糟的是：提交和轮询是长流程，中途抖动会让已完成的工作白费。

本模块提供两层加固
------------------
1) **重试**：对 DNS / 连接 / 超时 / TLS / 5xx 类错误按指数退避重试；
   HTTP 4xx（请求本身有问题）不重试，直接抛出。
2) **DNS 兜底**：系统解析失败时，直接用公共 DNS（阿里 223.5.5.5 /
   腾讯 119.29.29.29 / Google 8.8.8.8）以 UDP 自行查询 A 记录，
   再用解析出的 IP 做「IP 直连 + 正确 SNI/Host 头」的 HTTPS 请求。

用法
----
    from .net import fetch
    body = fetch(url, data=b"...", headers={...}, timeout=60, retries=4)

任何异常统一为 NetError（带 retryable 标志），调用方无需关心底层细节。
"""
from __future__ import annotations

import http.client
import os
import socket
import ssl
import time
import urllib.parse

UA = "Mozilla/5.0 (CrossRx-assessment/1.0; python-urllib)"
DEFAULT_TIMEOUT = 60

# 公共 DNS（按优先级）；国内优先阿里/腾讯，Google 兜底
FALLBACK_DNS = ("223.5.5.5", "119.29.29.29", "8.8.8.8")
_DNS_TIMEOUT = 3.0

_RETRYABLE_KINDS = {"dns", "timeout", "conn", "tls", "server"}


class NetError(Exception):
    """统一网络异常。retryable=False 表示重试无意义（如 HTTP 4xx）。"""

    def __init__(self, message: str, kind: str = "conn", retryable: bool | None = None):
        super().__init__(message)
        self.kind = kind
        self.retryable = (kind in _RETRYABLE_KINDS) if retryable is None else retryable


class _PinnedHTTPS(http.client.HTTPSConnection):
    """把连接目标钉到某个 IP，但 SNI 与 Host 头仍用原域名（保证证书校验通过）。"""

    def __init__(self, host: str, ip: str, port: int, timeout: float):
        super().__init__(host, port, timeout=timeout)
        self._pin_ip = ip

    def connect(self):  # noqa: D102
        sock = socket.create_connection((self._pin_ip, self.port), self.timeout)
        self.sock = self._context.wrap_socket(sock, server_hostname=self.host)


# ---------------------------------------------------------------- 对外入口


def fetch(url: str, data: bytes | None = None, headers: dict | None = None,
          timeout: float = DEFAULT_TIMEOUT, retries: int = 4,
          backoff: float = 2.0, verbose: bool = False) -> str:
    """GET(或 POST) 一个 URL，带重试与 DNS 兜底。失败抛 NetError。"""
    parsed = urllib.parse.urlsplit(url)
    host = parsed.hostname or ""
    hdr = {"User-Agent": UA}
    if headers:
        hdr.update(headers)

    last: NetError | None = None
    delay = backoff
    for attempt in range(retries + 1):
        # a) 先走系统解析（正常路径，最快）
        try:
            return _once(url, data, hdr, timeout, ip=None)
        except NetError as e:
            last = e
            if not e.retryable:
                raise
            if verbose:
                print(f"  [net] attempt{attempt + 1} 系统解析失败({e.kind})，尝试 DNS 兜底…")

        # b) DNS 兜底：公共 DNS 自行解析 + IP 直连
        ips = fallback_resolve(host, verbose=verbose)
        for ip in ips:
            try:
                return _once(url, data, hdr, timeout, ip=ip)
            except NetError as e:
                last = e
                if not e.retryable:
                    raise
        if attempt < retries:
            time.sleep(delay)
            delay = min(delay * 2, 20.0)
    raise last or NetError("未知网络错误")


def fallback_resolve(host: str, verbose: bool = False) -> list[str]:
    """用公共 DNS 解析 A 记录；全部失败返回 []。"""
    if not host:
        return []
    ips: list[str] = []
    for srv in FALLBACK_DNS:
        try:
            got = _dns_a_query(host, srv)
            for ip in got:
                if ip not in ips:
                    ips.append(ip)
            if ips:
                if verbose:
                    print(f"  [net] 公共 DNS {srv} 解析 {host} -> {ips}")
                return ips
        except Exception:
            continue
    return ips


def probe(host: str) -> dict:
    """诊断用：返回系统解析与公共 DNS 解析结果。"""
    out: dict = {"host": host, "system": [], "fallback": {}}
    try:
        out["system"] = sorted({i[4][0] for i in socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)})
    except Exception as e:
        out["system_error"] = f"{type(e).__name__}: {e}"
    for srv in FALLBACK_DNS:
        try:
            out["fallback"][srv] = _dns_a_query(host, srv)
        except Exception as e:
            out["fallback"][srv] = f"ERR {type(e).__name__}"
    return out


# ---------------------------------------------------------------- 内部实现


def _once(url: str, data: bytes | None, headers: dict, timeout: float, ip: str | None) -> str:
    p = urllib.parse.urlsplit(url)
    host = p.hostname or ""
    port = p.port or (443 if p.scheme == "https" else 80)
    target = (p.path or "/") + (("?" + p.query) if p.query else "")
    method = "GET" if data is None else "POST"

    conn = None
    try:
        if p.scheme == "https":
            conn = (_PinnedHTTPS(host, ip, port, timeout) if ip
                    else http.client.HTTPSConnection(host, port, timeout=timeout))
        else:
            conn = http.client.HTTPConnection(ip or host, port, timeout=timeout)
        conn.request(method, target, body=data, headers=headers)
        resp = conn.getresponse()
        body = resp.read()
        status = resp.status
    except socket.gaierror as e:
        raise NetError(f"DNS 解析失败: {e}", kind="dns") from e
    except (socket.timeout, TimeoutError) as e:
        raise NetError(f"连接/读取超时: {e}", kind="timeout") from e
    except ssl.SSLError as e:
        raise NetError(f"TLS 握手失败: {e}", kind="tls") from e
    except (ConnectionError, OSError, http.client.HTTPException) as e:
        raise NetError(f"连接错误: {e}", kind="conn") from e
    finally:
        try:
            if conn is not None:
                conn.close()
        except Exception:
            pass

    if status >= 500:
        raise NetError(f"服务端错误 HTTP {status}", kind="server")
    if status >= 400:
        raise NetError(f"HTTP {status}（请求被拒，不重试）", kind="client", retryable=False)
    return body.decode("utf-8", errors="replace")


def _dns_a_query(host: str, server: str, timeout: float = _DNS_TIMEOUT) -> list[str]:
    """极简 DNS A 记录查询（UDP，纯 stdlib）。"""
    tid = os.urandom(2)
    pkt = tid + b"\x01\x00" + b"\x00\x01" + b"\x00\x00\x00\x00\x00\x00"
    for label in host.rstrip(".").split("."):
        b = label.encode("idna")
        pkt += bytes([len(b)]) + b
    pkt += b"\x00" + b"\x00\x01" + b"\x00\x01"   # QTYPE=A, QCLASS=IN

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        s.settimeout(timeout)
        s.sendto(pkt, (server, 53))
        data, _ = s.recvfrom(1024)

    if len(data) < 12:
        return []
    qd = int.from_bytes(data[4:6], "big")
    an = int.from_bytes(data[6:8], "big")
    idx = 12
    for _ in range(qd):                        # 跳过 Question 段
        while idx < len(data) and data[idx] != 0:
            if data[idx] & 0xC0:               # 压缩指针
                idx += 2
                break
            idx += 1 + data[idx]
        else:
            idx += 1
        idx += 4

    ips: list[str] = []
    for _ in range(an):                        # 解析 Answer 段
        if idx >= len(data):
            break
        if data[idx] & 0xC0 == 0xC0:           # NAME: 压缩指针
            idx += 2
        else:
            while idx < len(data) and data[idx] != 0:
                idx += 1 + data[idx]
            idx += 1
        if idx + 10 > len(data):
            break
        rtype = int.from_bytes(data[idx:idx + 2], "big")
        rdlen = int.from_bytes(data[idx + 8:idx + 10], "big")
        idx += 10
        if rtype == 1 and rdlen == 4 and idx + 4 <= len(data):
            ips.append(".".join(str(b) for b in data[idx:idx + 4]))
        idx += rdlen
    return ips
