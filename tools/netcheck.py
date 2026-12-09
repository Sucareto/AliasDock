"""socks/http 代理的连通性与出口检测（仅标准库）。其他协议由 engines.py 起临时内核进程，再经本模块查出口。"""
import base64
import ipaddress
import json
import re
import socket
import ssl
import struct
import time
from dataclasses import dataclass
from typing import Optional
from urllib.parse import unquote

SCHEMES = ("socks5h", "socks5", "http", "https")


class ProxyError(Exception):
    """带中文原因的检测失败；kind 用于程序判断（auth / refused / timeout / protocol / ...）。"""

    def __init__(self, kind, msg):
        super().__init__(msg)
        self.kind = kind


@dataclass
class Proxy:
    scheme: str
    host: str
    port: int
    user: Optional[str] = None
    password: Optional[str] = None


def _split_hostport(s):
    if s.startswith("["):
        host, _, port = s[1:].partition("]:")
    else:
        host, _, port = s.rpartition(":")
    if not host or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError(f"缺少主机或端口: {s}")
    return host, int(port)


def parse_proxy(text):
    """解析常见写法：
    scheme://user:pass@host:port   scheme://host:port
    user:pass@host:port            host:port:user:pass        host:port
    无 scheme 时返回 scheme=None（交给 detect_scheme）。
    密码中可含 @ : 等字符（以最后一个 @ 分隔），也可用 %XX 编码。
    """
    text = orig = text.strip()
    scheme = None
    if "://" in text:
        scheme, text = text.split("://", 1)
        scheme = scheme.lower()
        if scheme == "socks":
            scheme = "socks5h"
        if scheme not in SCHEMES:
            raise ValueError(f"不支持的协议 {scheme}（支持 {' / '.join(SCHEMES)}）")
    text = text.rstrip("/")
    user = password = None
    m = re.match(r"^([A-Za-z0-9.-]+):(\d{1,5}):([^:]*):(.*)$", text) if "://" not in orig else None
    if m and 0 < int(m[2]) < 65536:      # host:port:user:pass（user/pass 可含 @，pass 可含 :）
        return Proxy(scheme, m[1], int(m[2]), m[3], m[4])
    if "@" in text:
        cred, hostport = text.rsplit("@", 1)
        user, _, password = cred.partition(":")
        user, password = unquote(user), unquote(password)
        host, port = _split_hostport(hostport)
    else:
        host, port = _split_hostport(text)
    return Proxy(scheme, host, port, user, password)


# ---------------------------------------------------------------- 建立隧道
def _recv_exact(s, n):
    buf = b""
    while len(buf) < n:
        chunk = s.recv(n - len(buf))
        if not chunk:
            raise ProxyError("protocol", "代理提前断开连接（可能协议不对）")
        buf += chunk
    return buf


SOCKS_ERRORS = {
    1: "代理服务器内部错误", 2: "代理规则禁止该连接", 3: "代理端网络不可达", 4: "代理端目标主机不可达",
    5: "目标拒绝连接", 6: "TTL 过期", 7: "代理不支持该命令", 8: "代理不支持该地址类型",
}


def _socks5(s, p, host, port):
    methods = b"\x00\x02" if p.user is not None else b"\x00"
    s.sendall(b"\x05" + bytes([len(methods)]) + methods)
    ver, method = _recv_exact(s, 2)
    if ver != 5:
        raise ProxyError("protocol", "不是 SOCKS5 代理")
    if method == 0xFF:
        raise ProxyError("auth", "代理要求认证，但账号密码未提供或方式不被接受")
    if method == 2:
        u, pw = (p.user or "").encode(), (p.password or "").encode()
        s.sendall(b"\x01" + bytes([len(u)]) + u + bytes([len(pw)]) + pw)
        if _recv_exact(s, 2)[1] != 0:
            raise ProxyError("auth", "账号或密码错误")
    if p.scheme == "socks5":         # 本地解析 DNS（socks5h 则交给代理解析）
        try:
            ip = ipaddress.ip_address(socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)[0][4][0])
        except socket.gaierror:
            raise ProxyError("dns", f"本地无法解析 {host}")
        addr = (b"\x01" if ip.version == 4 else b"\x04") + ip.packed
    else:
        hb = host.encode()
        addr = b"\x03" + bytes([len(hb)]) + hb
    s.sendall(b"\x05\x01\x00" + addr + struct.pack(">H", port))
    head = _recv_exact(s, 4)
    if head[1] != 0:
        raise ProxyError("refused", SOCKS_ERRORS.get(head[1], f"SOCKS 错误码 {head[1]}"))
    alen = {1: 4, 4: 16}.get(head[3]) or _recv_exact(s, 1)[0]
    _recv_exact(s, alen + 2)


def _http_connect(s, p, host, port):
    req = f"CONNECT {host}:{port} HTTP/1.1\r\nHost: {host}:{port}\r\n"
    if p.user is not None:
        tok = base64.b64encode(f"{p.user}:{p.password or ''}".encode()).decode()
        req += f"Proxy-Authorization: Basic {tok}\r\n"
    s.sendall((req + "\r\n").encode())
    buf = b""
    while b"\r\n\r\n" not in buf:
        chunk = s.recv(4096)
        if not chunk:
            raise ProxyError("protocol", "代理提前断开连接（可能协议不对）")
        buf += chunk
        if len(buf) > 65536:
            raise ProxyError("protocol", "代理响应异常")
    line = buf.split(b"\r\n", 1)[0].decode(errors="replace")
    if not line.startswith("HTTP/"):
        raise ProxyError("protocol", "不是 HTTP 代理")
    code = line.split()[1] if len(line.split()) > 1 else "?"
    if code == "407":
        raise ProxyError("auth", "账号或密码错误（HTTP 407）")
    if code != "200":
        raise ProxyError("refused", f"代理拒绝 CONNECT：{line}")


def open_tunnel(p: Proxy, host, port, timeout=12):
    """经代理连到 host:port，返回已连通的 socket。"""
    try:
        s = socket.create_connection((p.host, p.port), timeout=timeout)
    except socket.timeout:
        raise ProxyError("connect_timeout", "连接代理超时（地址不通或被防火墙拦截）")
    except ConnectionRefusedError:
        raise ProxyError("unreachable", "代理端口拒绝连接（地址/端口不对或代理未运行）")
    except socket.gaierror:
        raise ProxyError("dns", f"无法解析代理地址 {p.host}")
    except OSError as e:
        raise ProxyError("unreachable", f"无法连接代理：{e.strerror or e}")
    try:
        if p.scheme == "https":   # 不校验代理服务器的证书（与 sing-box 代理容器的行为一致）
            ctx = ssl.create_default_context()
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
            try:
                s = ctx.wrap_socket(s, server_hostname=p.host)
            except ssl.SSLError as e:
                raise ProxyError("protocol", f"与代理的 TLS 握手失败（可能不是 https 代理）：{e.reason}")
        if p.scheme in ("socks5", "socks5h"):
            _socks5(s, p, host, port)
        else:
            _http_connect(s, p, host, port)
        return s
    except socket.timeout:
        s.close()
        raise ProxyError("timeout", "代理响应超时")
    except (ProxyError, OSError) as e:
        s.close()
        if isinstance(e, ProxyError):
            raise
        raise ProxyError("protocol", f"代理通信失败：{e}")


class _BioTLS:
    """基于 MemoryBIO 的 TLS：可叠在任意 socket 上，包括 https 代理的 TLS 隧道（TLS 套 TLS）。
    ssl.wrap_socket 不能这样用：它会绕过外层 TLS 直接读写底层 fd。"""

    def __init__(self, sock, hostname):
        self.sock, self.inc, self.out = sock, ssl.MemoryBIO(), ssl.MemoryBIO()
        self.obj = ssl.create_default_context().wrap_bio(self.inc, self.out, server_hostname=hostname)
        self._io(self.obj.do_handshake)

    def _io(self, fn, *args):
        while True:
            try:
                r = fn(*args)
                if data := self.out.read():
                    self.sock.sendall(data)
                return r
            except ssl.SSLWantReadError:
                if data := self.out.read():
                    self.sock.sendall(data)
                chunk = self.sock.recv(65536)
                if chunk:
                    self.inc.write(chunk)
                else:
                    self.inc.write_eof()

    def sendall(self, data):
        self._io(self.obj.write, data)

    def recv(self, n):
        try:
            return self._io(self.obj.read, n)
        except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
            return b""


def https_get_json(p: Proxy, host, path, timeout=12):
    raw = open_tunnel(p, host, 443, timeout)
    try:
        s = _BioTLS(raw, host)
        s.sendall(f"GET {path} HTTP/1.0\r\nHost: {host}\r\nUser-Agent: curl/8.0\r\n"
                  f"Accept: application/json\r\nConnection: close\r\n\r\n".encode())
        buf = b""
        while chunk := s.recv(65536):
            buf += chunk
    except ssl.SSLError as e:
        raise ProxyError("tls", f"经代理访问 {host} 的 TLS 失败（代理可能在劫持流量）：{e.reason}")
    except socket.timeout:
        raise ProxyError("timeout", f"经代理访问 {host} 超时")
    except OSError as e:
        raise ProxyError("protocol", f"经代理访问 {host} 时连接中断：{e}")
    finally:
        raw.close()
    head, _, body = buf.partition(b"\r\n\r\n")
    status = head.split(b"\r\n", 1)[0].decode(errors="replace")
    if " 200 " not in status + " ":
        raise ProxyError("http", f"{host} 返回 {status}")
    try:
        data = json.loads(body)
    except ValueError:
        data = None
    if not isinstance(data, dict):
        raise ProxyError("http", f"{host} 返回了无法解析的内容")
    return data


FATAL = ("auth", "unreachable", "dns", "protocol", "connect_timeout")


def check(p: Proxy, timeout=12):
    """检测代理，返回 dict：ok, latency_ms, ip, city, region, country, org, timezone, error, kind"""
    t0 = time.time()
    try:
        info = https_get_json(p, "ipinfo.io", "/json", timeout)
        res = {k: info.get(k) for k in ("ip", "city", "region", "country", "org", "timezone")}
    except ProxyError as e:
        if e.kind in FATAL:   # 代理本身的问题，换出口查询服务也没用
            return {"ok": False, "kind": e.kind, "error": str(e)}
        try:   # 代理本身可用但 ipinfo 不通：退而求其次，换一个服务
            info = https_get_json(p, "ipwho.is", "/", timeout)
            if not info.get("success", True):
                raise ProxyError("http", info.get("message", "ipwho.is 查询失败"))
            res = {"ip": info.get("ip"), "city": info.get("city"), "region": info.get("region"),
                   "country": info.get("country_code"),
                   "org": (info.get("connection") or {}).get("org"),
                   "timezone": (info.get("timezone") or {}).get("id")}
        except ProxyError as e2:
            return {"ok": False, "kind": e2.kind, "error": str(e2)}
    res.update(ok=True, latency_ms=int((time.time() - t0) * 1000), checked_at=int(time.time()))
    return res


def detect_scheme(p: Proxy, timeout=8):
    """未写协议时依次尝试 socks5h → http → https，返回 (scheme, check 结果)。"""
    last = None
    for scheme in ("socks5h", "http", "https"):
        q = Proxy(scheme, p.host, p.port, p.user, p.password)
        r = check(q, timeout)
        if r["ok"] or r["kind"] == "auth":     # 认证失败说明协议对了，只是密码错
            return scheme, r
        if r["kind"] in ("unreachable", "dns", "connect_timeout"):  # 端口都连不上，换协议也没用
            return None, r
        last = r
    return None, last


# 国家 → 浏览器语言（未列出的默认 en-US）
COUNTRY_LANG = {
    "US": "en-US", "GB": "en-GB", "CA": "en-CA", "AU": "en-AU", "NZ": "en-NZ", "IE": "en-IE",
    "SG": "en-SG", "IN": "en-IN", "PH": "en-PH", "ZA": "en-ZA", "NG": "en-NG",
    "CN": "zh-CN", "TW": "zh-TW", "HK": "zh-HK", "MO": "zh-HK",
    "JP": "ja-JP", "KR": "ko-KR", "VN": "vi-VN", "TH": "th-TH", "ID": "id-ID", "MY": "ms-MY",
    "DE": "de-DE", "AT": "de-AT", "CH": "de-CH", "FR": "fr-FR", "BE": "fr-BE", "LU": "fr-LU",
    "ES": "es-ES", "MX": "es-MX", "AR": "es-AR", "CO": "es-CO", "CL": "es-CL", "PE": "es-PE",
    "IT": "it-IT", "PT": "pt-PT", "BR": "pt-BR", "NL": "nl-NL", "SE": "sv-SE", "NO": "nb-NO",
    "DK": "da-DK", "FI": "fi-FI", "PL": "pl-PL", "CZ": "cs-CZ", "SK": "sk-SK", "HU": "hu-HU",
    "RO": "ro-RO", "BG": "bg-BG", "GR": "el-GR", "TR": "tr-TR", "RU": "ru-RU", "UA": "uk-UA",
    "IL": "he-IL", "AE": "ar-AE", "SA": "ar-SA", "EG": "ar-EG", "IR": "fa-IR", "PK": "ur-PK",
}
