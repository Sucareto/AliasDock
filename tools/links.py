"""代理“连接信息”的统一表示（spec）与各种写法的解析。仅标准库。

spec 是一个 dict，所有内核适配器都从它生成配置：
  type     socks5 / http / ss / vmess / vless / trojan / hysteria2 / tuic / anytls
  server, port
  name     分享链接 # 后面的名字（仅用于建议代理名，不参与比较）
  socks5 / http：scheme（socks5h/socks5/http/https，仅用于显示）、username、password、tls（https 代理）
  ss：method、password
  vmess：uuid、alter_id、cipher
  vless：uuid、flow
  trojan / hysteria2 / anytls：password；hysteria2 另有 obfs、obfs_password
  tuic：uuid、password、congestion、udp_relay_mode
  传输（vmess/vless/trojan）：network（tcp/ws/grpc/httpupgrade/h2/xhttp/kcp）、path、host、service_name、mode、extra
  TLS：security（none/tls/reality）、sni、alpn（列表）、fp（uTLS 指纹）、insecure、pbk、sid、spx
"""
import base64
import binascii
import json
import re
from urllib.parse import parse_qs, quote, unquote, urlsplit

TYPES = ("socks5", "http", "ss", "vmess", "vless", "trojan", "hysteria2", "tuic", "anytls")
LINK_SCHEMES = ("ss", "vmess", "vless", "trojan", "hysteria2", "hy2", "tuic", "anytls")
NETWORKS = ("tcp", "ws", "grpc", "httpupgrade", "h2", "xhttp", "kcp")
SS_METHODS = ("aes-128-gcm", "aes-192-gcm", "aes-256-gcm", "chacha20-ietf-poly1305", "xchacha20-ietf-poly1305",
              "2022-blake3-aes-128-gcm", "2022-blake3-aes-256-gcm", "2022-blake3-chacha20-poly1305", "none")
UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{4}-?[0-9a-fA-F]{12}$")


def is_link(text):
    return text.split("://", 1)[0].lower() in LINK_SCHEMES if "://" in text else False


def _b64(s):
    s = s.strip().replace("-", "+").replace("_", "/")
    return base64.b64decode(s + "=" * (-len(s) % 4), validate=True)


def maybe_subscription(text):
    """整段是 base64 编码的订阅内容（多行分享链接）时，返回解码后的文本，否则 None。"""
    t = "".join(text.split())
    if not t or "://" in t or len(t) < 16 or not re.fullmatch(r"[A-Za-z0-9+/=_-]+", t):
        return None
    try:
        out = _b64(t).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None
    return out if any(is_link(x.strip()) for x in out.splitlines()) else None


def _hostport(netloc):
    host, port = netloc, None
    if netloc.startswith("["):
        host, _, rest = netloc[1:].partition("]")
        port = rest[1:] if rest.startswith(":") else None
    elif ":" in netloc:
        host, port = netloc.rsplit(":", 1)
    if not host or not port or not port.isdigit() or not 0 < int(port) < 65536:
        raise ValueError("缺少主机或端口")
    return host, int(port)


def _first(q, *keys, default=""):
    for k in keys:
        if q.get(k) and q[k][0] != "":
            return q[k][0]
    return default


def _truthy(v):
    return str(v).lower() in ("1", "true", "yes")


def _transport_and_tls(spec, q, default_security="none"):
    net = _first(q, "type", "network", default="tcp").lower()
    net = {"raw": "tcp", "http": "h2", "splithttp": "xhttp", "mkcp": "kcp"}.get(net, net)
    if net not in NETWORKS:
        raise ValueError(f"不支持的传输方式 {net}")
    spec["network"] = net
    if net == "tcp" and _first(q, "headerType") == "http":
        raise ValueError("不支持 tcp 的 HTTP 伪装（headerType=http）")
    if net in ("ws", "httpupgrade", "h2", "xhttp"):
        spec["path"] = _first(q, "path", default="/")
        spec["host"] = _first(q, "host")
    if net == "grpc":
        spec["service_name"] = _first(q, "serviceName", "service_name", "path")
        if _first(q, "mode") == "multi":
            raise ValueError("不支持 gRPC multi 模式")
    if net == "xhttp":
        spec["mode"] = _first(q, "mode", default="auto")
        extra = _first(q, "extra")
        if extra:
            try:
                spec["extra"] = json.loads(extra)
            except json.JSONDecodeError:
                raise ValueError("xhttp 的 extra 参数不是合法 JSON") from None
    if net == "kcp":
        spec["seed"] = _first(q, "seed")
        if _first(q, "headerType", default="none") != "none":
            spec["header"] = _first(q, "headerType")
    sec = _first(q, "security", default=default_security).lower()
    if sec not in ("none", "tls", "reality", ""):
        raise ValueError(f"不支持的安全层 {sec}")
    spec["security"] = sec or "none"
    if spec["security"] != "none":
        spec["sni"] = _first(q, "sni", "peer", "serverName")
        spec["fp"] = _first(q, "fp", "fingerprint")
        alpn = _first(q, "alpn")
        spec["alpn"] = [a for a in alpn.split(",") if a] if alpn else []
        spec["insecure"] = _truthy(_first(q, "allowInsecure", "insecure", "allow_insecure", default="0"))
    if spec["security"] == "reality":
        spec["pbk"] = _first(q, "pbk", "publicKey")
        spec["sid"] = _first(q, "sid", "shortId")
        spec["spx"] = _first(q, "spx", "spiderX")
        if not spec["pbk"]:
            raise ValueError("reality 缺少公钥 pbk")
        spec["fp"] = spec["fp"] or "chrome"


def _parse_vmess(body, name):
    try:
        d = json.loads(_b64(body).decode("utf-8"))
    except (binascii.Error, ValueError, UnicodeDecodeError):
        raise ValueError("vmess 链接不是 base64 JSON（v2rayN 格式）") from None
    port = str(d.get("port", ""))
    if not d.get("add") or not port.isdigit():
        raise ValueError("vmess 缺少地址或端口")
    q = {"type": [d.get("net") or "tcp"], "path": [d.get("path") or ""], "host": [d.get("host") or ""],
         "security": [d.get("tls") or "none"], "sni": [d.get("sni") or ""], "alpn": [d.get("alpn") or ""],
         "fp": [d.get("fp") or ""], "headerType": [d.get("type") or ""], "allowInsecure": [str(d.get("allowInsecure", ""))]}
    if (d.get("net") or "") == "kcp":           # v2rayN 把 kcp 的 seed 放在 path
        q["seed"] = [d.get("path") or ""]
    if (d.get("net") or "") == "grpc":
        q["serviceName"] = [d.get("path") or ""]
        q["mode"] = [d.get("type") or ""]
        q["headerType"] = [""]
    spec = {"type": "vmess", "server": str(d["add"]).strip("[]"), "port": int(port), "uuid": str(d.get("id") or ""),
            "alter_id": int(d.get("aid") or 0), "cipher": d.get("scy") or "auto", "name": name or d.get("ps") or ""}
    _transport_and_tls(spec, q)
    return spec


def parse_link(text):
    """解析一条分享链接，返回 spec；不合法时抛 ValueError（中文原因）。"""
    text = text.strip()
    scheme, body = text.split("://", 1)
    scheme = scheme.lower()
    body, _, frag = body.partition("#")
    name = unquote(frag).strip()
    if scheme == "vmess":
        spec = _parse_vmess(body, name)
    else:
        u = urlsplit(f"{scheme}://{body}")
        q = parse_qs(u.query, keep_blank_values=True)
        userinfo, _, netloc = u.netloc.rpartition("@")
        if scheme == "ss":
            spec = _parse_ss(userinfo, netloc, q, body)
        else:
            if scheme in ("hysteria2", "hy2") and re.search(r":\d+[-,]", netloc):
                raise ValueError("暂不支持 hysteria2 端口跳跃")
            server, port = _hostport(netloc)
            secret = unquote(userinfo)
            if not secret:
                raise ValueError("缺少用户 ID 或密码")
            spec = {"server": server, "port": port}
            if scheme == "vless":
                if _first(q, "encryption", default="none") != "none":
                    raise ValueError("不支持 VLESS encryption（只支持 encryption=none）")
                spec.update(type="vless", uuid=secret, flow=_first(q, "flow"))
                _transport_and_tls(spec, q)
            elif scheme == "trojan":
                spec.update(type="trojan", password=secret)
                _transport_and_tls(spec, q, "tls")
            elif scheme in ("hysteria2", "hy2"):
                spec.update(type="hysteria2", password=secret, security="tls",
                            sni=_first(q, "sni", "peer"), alpn=[], fp="",
                            insecure=_truthy(_first(q, "insecure", "allowInsecure", default="0")))
                if _first(q, "mport"):
                    raise ValueError("暂不支持 hysteria2 端口跳跃")
                if _first(q, "obfs"):
                    if _first(q, "obfs") != "salamander":
                        raise ValueError("hysteria2 只支持 salamander 混淆")
                    spec.update(obfs="salamander", obfs_password=_first(q, "obfs-password", "obfs_password"))
            elif scheme == "tuic":
                uid, _, pw = secret.partition(":")
                spec.update(type="tuic", uuid=uid, password=pw, security="tls", fp="",
                            sni=_first(q, "sni"), insecure=_truthy(_first(q, "allow_insecure", "insecure", default="0")),
                            alpn=[a for a in _first(q, "alpn", default="h3").split(",") if a],
                            congestion=_first(q, "congestion_control", "congestion", default="bbr"),
                            udp_relay_mode=_first(q, "udp_relay_mode", default="native"))
            elif scheme == "anytls":
                spec.update(type="anytls", password=secret, security="tls", fp=_first(q, "fp"),
                            sni=_first(q, "sni", "peer"), alpn=[],
                            insecure=_truthy(_first(q, "insecure", "allowInsecure", default="0")))
        spec["name"] = name
    validate(spec)
    return spec


def _parse_ss(userinfo, netloc, q, body):
    if _first(q, "plugin"):
        raise ValueError("不支持带插件（plugin）的 Shadowsocks")
    if userinfo:                               # SIP002：ss://base64(method:password)@host:port 或明文 method:password
        cred = unquote(userinfo)
        if ":" not in cred:
            try:
                cred = _b64(cred).decode("utf-8")
            except (binascii.Error, ValueError, UnicodeDecodeError):
                raise ValueError("ss 链接的认证信息无法解码") from None
        server, port = _hostport(netloc)
    else:                                      # 旧格式：ss://base64(method:password@host:port)
        try:
            raw = _b64(body.split("?", 1)[0].split("/", 1)[0]).decode("utf-8")
        except (binascii.Error, ValueError, UnicodeDecodeError):
            raise ValueError("ss 链接无法解码") from None
        cred, _, hp = raw.rpartition("@")
        server, port = _hostport(hp)
    method, _, password = cred.partition(":")
    method = method.lower()
    if method not in SS_METHODS:
        raise ValueError(f"不支持的 Shadowsocks 加密方式 {method}")
    return {"type": "ss", "server": server, "port": port, "method": method, "password": password}


def from_proxy(p):
    """netcheck.Proxy（socks5h/socks5/http/https）→ spec"""
    t = "socks5" if p.scheme in ("socks5", "socks5h") else "http"
    return {"type": t, "scheme": p.scheme, "server": p.host, "port": p.port,
            "username": p.user, "password": p.password, "tls": p.scheme == "https", "name": ""}


def to_proxy(spec):
    """socks5/http 类 spec → netcheck.Proxy"""
    from netcheck import Proxy   # noqa: PLC0415
    return Proxy(spec.get("scheme") or ("https" if spec.get("tls") else spec["type"] if spec["type"] == "http"
                                        else "socks5h"),
                 spec["server"], spec["port"], spec.get("username"), spec.get("password"))


def validate(spec):
    t = spec.get("type")
    if t not in TYPES:
        raise ValueError(f"不支持的协议 {t}")
    if not spec.get("server") or not isinstance(spec.get("port"), int) or not 0 < spec["port"] < 65536:
        raise ValueError("缺少主机或端口")
    if t in ("vmess", "vless", "tuic") and not UUID_RE.match(spec.get("uuid") or ""):
        raise ValueError("用户 ID（UUID）格式不对")
    if (t in ("trojan", "hysteria2", "anytls", "tuic") or (t == "ss" and spec.get("method") != "none")) \
            and not spec.get("password"):
        raise ValueError("缺少密码")
    if spec.get("flow") and spec["flow"] not in ("xtls-rprx-vision", "xtls-rprx-vision-udp443"):
        raise ValueError(f"不支持的 flow {spec['flow']}")


def identity(spec):
    """去重用的“账号身份”：同一身份视为同一个代理（其余参数变化 → 更新）。"""
    t = spec["type"]
    who = spec.get("username") if t in ("socks5", "http") else spec.get("uuid") or spec.get("password")
    fam = "px" if t in ("socks5", "http") else t     # socks/http 协议可互换（同一账号常同时支持）
    return (fam, spec["server"].lower(), spec["port"], who)


def _changed(a, b):
    return [k for k in sorted((set(a) | set(b)) - {"name"}) if a.get(k) != b.get(k)]


def same(a, b):
    """连接信息是否完全相同（忽略名字；缺少某项与该项为 None 视为相同）"""
    return not _changed(a, b)


def diff(a, b):
    """两个 spec 的差异，给用户看的简短说明"""
    changed = _changed(a, b)
    names = {"password": "密码", "scheme": "协议", "tls": "协议", "type": "协议", "uuid": "用户ID", "flow": "flow",
             "network": "传输", "path": "路径", "host": "Host", "sni": "SNI", "security": "安全层",
             "pbk": "Reality 公钥", "sid": "Reality shortId", "method": "加密方式"}
    out = []
    for k in changed:
        w = names.get(k, k)
        if w not in out:
            out.append(w)
    return out


def label(spec):
    """简短协议描述，如 vless+reality/xhttp、socks5h、https"""
    t = spec["type"]
    if t in ("socks5", "http"):
        return spec.get("scheme") or "未写协议（自动识别）"
    s = t
    sec = spec.get("security", "none")
    if t in ("vmess", "vless", "trojan"):
        if sec == "reality" or (sec == "tls" and t != "trojan"):
            s += f"+{sec}"
        if spec.get("flow"):
            s += "+vision"
        if spec.get("network", "tcp") != "tcp":
            s += f"/{spec['network']}"
    if t == "ss":
        s += f" {spec['method']}"
    return s


def display(spec):
    """给页面看的连接信息（不含任何密钥）"""
    t = spec["type"]
    host = f"[{spec['server']}]" if ":" in spec["server"] else spec["server"]
    who = ""
    if t in ("socks5", "http") and spec.get("username"):
        who = spec["username"]
    elif spec.get("uuid"):
        who = spec["uuid"][:8] + "…"
    return {"label": label(spec), "endpoint": f"{host}:{spec['port']}", "who": who,
            "sni": spec.get("sni") or "", "network": spec.get("network") or ""}


def to_link(spec):
    """导出为分享链接（含密钥）；socks/http 导出为 scheme://user:pass@host:port。"""
    t = spec["type"]
    host = f"[{spec['server']}]" if ":" in spec["server"] else spec["server"]
    hp = f"{host}:{spec['port']}"
    frag = "#" + quote(spec["name"]) if spec.get("name") else ""
    if t in ("socks5", "http"):
        auth = f"{quote(spec['username'], safe='')}:{quote(spec.get('password') or '', safe='')}@" \
            if spec.get("username") is not None else ""
        return f"{spec.get('scheme') or t}://{auth}{hp}"
    if t == "ss":
        cred = base64.urlsafe_b64encode(f"{spec['method']}:{spec['password']}".encode()).decode().rstrip("=")
        return f"ss://{cred}@{hp}{frag}"
    q = {}
    if t in ("vmess", "vless", "trojan"):
        q["type"] = {"h2": "http"}.get(spec.get("network", "tcp"), spec.get("network", "tcp"))
        for k, qk in (("path", "path"), ("host", "host"), ("service_name", "serviceName"), ("mode", "mode")):
            if spec.get(k):
                q[qk] = spec[k]
        if spec.get("extra"):
            q["extra"] = json.dumps(spec["extra"], separators=(",", ":"))
        if spec.get("network") == "kcp":
            if spec.get("seed"):
                q["seed"] = spec["seed"]
            if spec.get("header"):
                q["headerType"] = spec["header"]
        q["security"] = spec.get("security", "none")
        if spec.get("flow"):
            q["flow"] = spec["flow"]
    for k, qk in (("sni", "sni"), ("fp", "fp"), ("pbk", "pbk"), ("sid", "sid"), ("spx", "spx")):
        if spec.get(k):
            q[qk] = spec[k]
    if spec.get("alpn"):
        q["alpn"] = ",".join(spec["alpn"])
    if spec.get("insecure"):
        q["insecure" if t in ("hysteria2", "anytls") else "allow_insecure" if t == "tuic" else "allowInsecure"] = "1"
    if t == "hysteria2" and spec.get("obfs"):
        q.update({"obfs": spec["obfs"], "obfs-password": spec.get("obfs_password", "")})
    if t == "tuic":
        q.update({"congestion_control": spec.get("congestion", "bbr"), "udp_relay_mode": spec.get("udp_relay_mode", "native")})
    qs = "&".join(f"{k}={quote(str(v), safe='')}" for k, v in q.items())
    if t == "vmess":
        d = {"v": "2", "ps": spec.get("name", ""), "add": spec["server"], "port": str(spec["port"]), "id": spec["uuid"],
             "aid": str(spec.get("alter_id", 0)), "scy": spec.get("cipher", "auto"),
             "net": q.get("type", "tcp"),
             "type": spec.get("mode", "") if spec.get("network") == "grpc" else spec.get("header") or "none",
             "host": spec.get("host", ""), "path": spec.get("service_name") or spec.get("seed") or spec.get("path", ""),
             "tls": "" if spec.get("security") == "none" else spec.get("security", ""), "sni": spec.get("sni", ""),
             "alpn": ",".join(spec.get("alpn") or []), "fp": spec.get("fp", "")}
        return "vmess://" + base64.b64encode(json.dumps(d, ensure_ascii=False).encode()).decode()
    secret = f"{spec['uuid']}:{spec['password']}" if t == "tuic" else spec.get("uuid") or spec.get("password")
    return f"{t}://{quote(secret, safe=':')}@{hp}?{qs}{frag}"
