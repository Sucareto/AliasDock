"""代理内核适配：sing-box / Xray。仅标准库。

每个浏览器的代理容器提供 :1080 socks5 入站，经绑定的代理出去（未绑定时拒绝，直连时拒绝内网地址）。
检测时在 manager 里临时起一个内核进程（127.0.0.1 随机端口），再经它查出口。
"""
import ipaddress
import re
import json
import os
import socket
import subprocess
import tempfile
import threading
import time

SINGBOX_IMAGE = os.environ.get("SINGBOX_IMAGE") or "ghcr.io/sagernet/sing-box:v1.14.8"
XRAY_IMAGE = os.environ.get("XRAY_IMAGE") or "ghcr.io/xtls/xray-core:26.11.9"
ENGINES = ("sing-box", "xray")
ENGINE_NAMES = {"sing-box": "sing-box", "xray": "Xray"}
DOH_IP = "1.1.1.1"
CONF = "/etc/aliasdock/config.json"
BIN = {"sing-box": os.environ.get("SINGBOX_BIN") or "sing-box", "xray": os.environ.get("XRAY_BIN") or "xray"}


# ================================================================ 支持矩阵
DIRECT = {"type": "direct"}     # 直连：不走代理，从宿主机网络出去


def unsupported(engine, spec):
    """该内核不支持此代理时返回原因，否则 None"""
    if spec is None or spec["type"] == "direct":
        return None
    t, net = spec["type"], spec.get("network", "tcp")
    if engine == "sing-box":
        if net in ("xhttp", "kcp"):
            return f"sing-box 不支持 {net} 传输，请用 Xray"
    elif engine == "xray":
        if t in ("hysteria2", "tuic", "anytls"):
            return f"Xray 不支持 {t}，请用 sing-box"
        if net == "h2":
            return "Xray 已移除 h2 传输，请用 sing-box"
        if spec.get("insecure"):
            return "Xray 已不支持跳过证书校验（allowInsecure），请用 sing-box"
        if t == "vless" and spec.get("security", "none") == "none" and not _is_private(spec["server"]):
            return "Xray 禁止连接公网上无加密的 VLESS，请用 sing-box"
    else:
        return f"未知内核 {engine}"
    return None


def pick(spec, pref="auto"):
    """返回 (内核, 错误)。auto：优先 sing-box，它不支持的（xhttp、kcp）用 Xray。"""
    if pref in ENGINES:
        return pref, unsupported(pref, spec)
    for e in ENGINES:
        if not unsupported(e, spec):
            return e, None
    return ENGINES[0], unsupported(ENGINES[0], spec)


def _is_private(s):
    try:
        return ipaddress.ip_address(s).is_private
    except ValueError:
        return "." not in s           # 容器名等内网主机名


def _is_ip(s):
    try:
        ipaddress.ip_address(s)
        return True
    except ValueError:
        return False


# ================================================================ sing-box
def _sb_tls(spec):
    sec = spec.get("security", "none")
    if spec["type"] == "http":
        return {"enabled": True, "insecure": True, "server_name": spec["server"]} if spec.get("tls") else None
    if sec == "none":
        return None
    tls = {"enabled": True, "server_name": spec.get("sni") or ("" if _is_ip(spec["server"]) else spec["server"]),
           "insecure": bool(spec.get("insecure"))}
    if spec.get("alpn"):
        tls["alpn"] = spec["alpn"]
    if spec.get("fp"):
        tls["utls"] = {"enabled": True, "fingerprint": spec["fp"]}
    if sec == "reality":
        tls["reality"] = {"enabled": True, "public_key": spec["pbk"], "short_id": spec.get("sid", "")}
    if not tls["server_name"]:
        del tls["server_name"]
    return tls


def _sb_transport(spec):
    net = spec.get("network", "tcp")
    if net == "ws":
        path, host = spec.get("path") or "/", spec.get("host")
        t = {"type": "ws", "path": path}
        if "?ed=" in path:                 # v2rayN 风格的 0-RTT：/path?ed=2048
            p, _, ed = path.partition("?ed=")
            t.update(path=p or "/", max_early_data=int(ed.split("&")[0] or 0),
                     early_data_header_name="Sec-WebSocket-Protocol")
        if host:
            t["headers"] = {"Host": host}
        return t
    if net == "grpc":
        return {"type": "grpc", "service_name": spec.get("service_name", "")}
    if net == "httpupgrade":
        t = {"type": "httpupgrade", "path": spec.get("path") or "/"}
        if spec.get("host"):
            t["host"] = spec["host"]
        return t
    if net == "h2":
        t = {"type": "http", "path": spec.get("path") or "/"}
        if spec.get("host"):
            t["host"] = [h for h in spec["host"].split(",") if h]
        return t
    return None


def sb_outbound(spec):
    t = spec["type"]
    ob = {"server": spec["server"], "server_port": spec["port"]}
    if t == "socks5":
        ob.update(type="socks", version="5")
        if spec.get("username") is not None:
            ob.update(username=spec["username"], password=spec.get("password") or "")
    elif t == "http":
        ob["type"] = "http"
        if spec.get("username") is not None:
            ob.update(username=spec["username"], password=spec.get("password") or "")
    elif t == "ss":
        ob.update(type="shadowsocks", method=spec["method"], password=spec.get("password", ""))
    elif t == "vmess":
        ob.update(type="vmess", uuid=spec["uuid"], alter_id=spec.get("alter_id", 0),
                  security=spec.get("cipher") or "auto")
    elif t == "vless":
        ob.update(type="vless", uuid=spec["uuid"])
        if spec.get("flow"):
            ob["flow"] = "xtls-rprx-vision"
    elif t == "trojan":
        ob.update(type="trojan", password=spec["password"])
    elif t == "hysteria2":
        ob.update(type="hysteria2", password=spec["password"])
        if spec.get("obfs"):
            ob["obfs"] = {"type": "salamander", "password": spec.get("obfs_password", "")}
    elif t == "tuic":
        ob.update(type="tuic", uuid=spec["uuid"], password=spec.get("password", ""),
                  congestion_control=spec.get("congestion") or "bbr",
                  udp_relay_mode=spec.get("udp_relay_mode") or "native")
    elif t == "anytls":
        ob.update(type="anytls", password=spec["password"])
    tls = _sb_tls(spec)
    if tls:
        if t in ("hysteria2", "tuic") and not tls.get("alpn"):
            tls["alpn"] = ["h3"]
        ob["tls"] = tls
    tr = _sb_transport(spec) if t in ("vmess", "vless", "trojan") else None
    if tr:
        ob["transport"] = tr
    return ob


def sb_config(spec, dns, listen="0.0.0.0", port=1080):
    inbounds = [{"type": "socks", "tag": "socks", "listen": listen, "listen_port": port}]
    outbounds, rules = [], []
    servers = [{"type": "local", "tag": "local"}]       # 只用于解析代理服务器自身的地址
    if spec is None:
        rules.append({"inbound": "socks", "action": "reject"})
    elif spec["type"] == "direct":
        # 先解析域名再拒绝内网地址：网页无法经代理容器访问 Docker 内部网络和局域网（DNS 重绑定也不行）
        rules += [{"inbound": "socks", "action": "resolve"},
                  {"inbound": "socks", "ip_is_private": True, "action": "reject"},
                  {"inbound": "socks", "outbound": "direct"}]
    else:
        outbounds.append({**sb_outbound(spec), "tag": "proxy"})
        if dns == "tunnel":
            servers.append({"type": "https", "tag": "doh", "server": DOH_IP, "detour": "proxy"})
            rules.append({"inbound": "socks", "action": "resolve", "server": "doh", "strategy": "prefer_ipv4"})
        rules.append({"inbound": "socks", "outbound": "proxy"})
    outbounds.append({"type": "direct", "tag": "direct"})
    return {"log": {"level": "warn", "timestamp": True},
            "dns": {"servers": servers, "final": "local"},
            "inbounds": inbounds, "outbounds": outbounds,
            "route": {"rules": rules, "final": "proxy" if outbounds[0]["tag"] == "proxy" else "direct",
                      "default_domain_resolver": "local"}}


# ================================================================ Xray
def _xr_stream(spec):
    t, sec = spec["type"], spec.get("security", "none")
    net = spec.get("network", "tcp")
    st = {"network": {"tcp": "raw"}.get(net, net)}
    if t == "http" and spec.get("tls"):
        st.update(security="tls", tlsSettings={"serverName": spec["server"]})   # Xray 会校验证书
    elif sec == "tls":
        tls = {"serverName": spec.get("sni") or ("" if _is_ip(spec["server"]) else spec["server"])}
        if spec.get("alpn"):
            tls["alpn"] = spec["alpn"]
        if spec.get("fp"):
            tls["fingerprint"] = spec["fp"]
        st.update(security="tls", tlsSettings={k: v for k, v in tls.items() if v != ""})
    elif sec == "reality":
        st.update(security="reality", realitySettings={
            "serverName": spec.get("sni") or "", "fingerprint": spec.get("fp") or "chrome",
            "publicKey": spec["pbk"], "shortId": spec.get("sid", ""), "spiderX": spec.get("spx", "")})
    if net == "ws":
        st["wsSettings"] = {"path": spec.get("path") or "/", **({"host": spec["host"]} if spec.get("host") else {})}
    elif net == "grpc":
        st["grpcSettings"] = {"serviceName": spec.get("service_name", "")}
    elif net == "httpupgrade":
        st["httpupgradeSettings"] = {"path": spec.get("path") or "/", **({"host": spec["host"]} if spec.get("host") else {})}
    elif net == "xhttp":
        x = {"path": spec.get("path") or "/", "mode": spec.get("mode") or "auto"}
        if spec.get("host"):
            x["host"] = spec["host"]
        if spec.get("extra"):
            x["extra"] = spec["extra"]
        st["xhttpSettings"] = x
    elif net == "kcp":
        k = {}
        if spec.get("seed"):
            k["seed"] = spec["seed"]
        if spec.get("header"):
            k["header"] = {"type": spec["header"]}
        st["kcpSettings"] = k
    return st


def xr_outbound(spec):
    t = spec["type"]
    srv = {"address": spec["server"], "port": spec["port"]}
    if t in ("socks5", "http"):
        if spec.get("username") is not None:
            srv["users"] = [{"user": spec["username"], "pass": spec.get("password") or ""}]
        ob = {"protocol": "socks" if t == "socks5" else "http", "settings": {"servers": [srv]}}
    elif t == "ss":
        ob = {"protocol": "shadowsocks", "settings": {"servers": [{**srv, "method": spec["method"],
                                                                   "password": spec.get("password", "")}]}}
    elif t == "vmess":
        ob = {"protocol": "vmess", "settings": {"vnext": [{**srv, "users": [{
            "id": spec["uuid"], "alterId": spec.get("alter_id", 0), "security": spec.get("cipher") or "auto"}]}]}}
    elif t == "vless":
        user = {"id": spec["uuid"], "encryption": "none"}
        if spec.get("flow"):
            user["flow"] = "xtls-rprx-vision"
        ob = {"protocol": "vless", "settings": {"vnext": [{**srv, "users": [user]}]}}
    elif t == "trojan":
        ob = {"protocol": "trojan", "settings": {"servers": [{**srv, "password": spec["password"]}]}}
    else:
        raise ValueError(unsupported("xray", spec))
    st = _xr_stream(spec)
    if st != {"network": "raw"}:
        ob["streamSettings"] = st
    return ob


def xr_config(spec, dns, listen="0.0.0.0", port=1080):
    inbounds = [{"tag": "socks", "listen": listen, "port": port, "protocol": "socks",
                 "settings": {"auth": "noauth", "udp": False}}]
    outbounds, rules = [], []
    cfg = {"log": {"loglevel": "warning", "access": "none"}}   # 不记录访问日志（不留浏览记录）
    if spec is None:
        outbounds.append({"protocol": "blackhole", "tag": "block"})
        rules.append({"type": "field", "inboundTag": ["socks"], "outboundTag": "block"})
    elif spec["type"] == "direct":
        raise ValueError("直连只用 sing-box（需要它拒绝内网地址）")
    else:
        ob = {**xr_outbound(spec), "tag": "proxy"}
        if dns == "tunnel":
            ob["targetStrategy"] = "UseIPv4v6"         # 先用内置 DNS（下面的 DoH，经代理）解析目标域名
            cfg["dns"] = {"servers": [f"https://{DOH_IP}/dns-query"], "tag": "dns-out", "queryStrategy": "UseIP"}
            rules.append({"type": "field", "inboundTag": ["dns-out"], "outboundTag": "proxy"})
        outbounds.append(ob)
        rules.append({"type": "field", "inboundTag": ["socks"], "outboundTag": "proxy"})
    outbounds.append({"protocol": "freedom", "tag": "direct"})
    cfg.update(inbounds=inbounds, outbounds=outbounds, routing={"rules": rules})
    return cfg


# ================================================================ 容器 / 检测
def config(engine, spec, dns, listen="0.0.0.0", port=1080):
    return (sb_config if engine == "sing-box" else xr_config)(spec, dns, listen, port)


def desk_config(host, port=3000):
    """网页桌面转发容器 desk-<key>：:3000 转发到浏览器容器。与代理容器分开，改绑时不会打断网页桌面"""
    return {"log": {"level": "warn", "timestamp": True},
            "dns": {"servers": [{"type": "local", "tag": "local"}], "final": "local"},
            "inbounds": [{"type": "direct", "tag": "desk", "listen": "0.0.0.0", "listen_port": port,
                          "override_address": host, "override_port": port}],
            "outbounds": [{"type": "direct", "tag": "direct"}],
            "route": {"final": "direct", "default_domain_resolver": "local"}}


def service(engine):
    """compose 服务的镜像、命令、配置文件属主（Xray 镜像以 65532 运行）"""
    if engine == "sing-box":
        return {"image": SINGBOX_IMAGE, "command": ["run", "-c", CONF]}, "0"
    return {"image": XRAY_IMAGE, "command": ["run", "-c", CONF]}, "65532"


def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _last_error(lines):
    keys = ("error", "ERROR", "failed", "FATAL", "rejected", "invalid")
    for line in reversed(lines):
        line = re.sub(r"\x1b\[[0-9;]*m", "", line).strip()
        if any(k in line for k in keys):
            # 去掉时间戳、级别和连接编号等前缀，只留原因；Xray 的错误链（a > b > c）只留最后两段
            line = re.sub(r"^[+\d: ./-]*(ERROR|FATAL|WARN|\[Warning\]|\[Error\])?\s*(\[\d+ [\d.]+m?s\]\s*|\[\d+\]\s*)?", "", line)
            line = re.sub(r"^\S+\[\d+\]\s*", "", line)
            if " > " in line:
                line = " > ".join(line.split(" > ")[-2:])
            return line[-300:]
    return ""


def _hint(why, dns):
    w = why.lower()
    if "dns: lookup failed" in w and dns == "tunnel":
        return "（经代理查询 DNS 就失败了：多为密码/UUID 不对，或代理不可用）"
    if any(k in w for k in ("eof", "connection reset", "authentication", "handshake", "reality verification")):
        return "（多为密码/UUID、Reality 公钥或传输参数与服务器不一致）"
    if any(k in w for k in ("i/o timeout", "context deadline", "no route", "connection refused")):
        return "（服务器地址或端口不通）"
    return ""


def check(spec, dns, engine, checker, timeout=15):
    """经临时内核进程检测；checker 即 netcheck.check"""
    from netcheck import Proxy   # noqa: PLC0415
    port = _free_port()
    cfg = config(engine, spec, dns, listen="127.0.0.1", port=port)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(cfg, f)
        path = f.name
    os.chmod(path, 0o600)
    lines = []
    try:
        p = subprocess.Popen([BIN[engine], "run", "-c", path], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, errors="replace")
    except OSError as e:
        os.unlink(path)
        return {"ok": False, "kind": "engine", "error": f"无法启动 {ENGINE_NAMES[engine]}：{e}"}
    threading.Thread(target=lambda: lines.extend(p.stdout), daemon=True).start()
    try:
        deadline = time.time() + 5
        while time.time() < deadline:
            if p.poll() is not None:
                time.sleep(0.1)
                return {"ok": False, "kind": "config",
                        "error": f"{ENGINE_NAMES[engine]} 拒绝了该配置：{_last_error(lines) or '未知原因'}"}
            try:
                socket.create_connection(("127.0.0.1", port), timeout=0.3).close()
                break
            except OSError:
                time.sleep(0.1)
        r = checker(Proxy("socks5h", "127.0.0.1", port), timeout)
        if not r["ok"] and r.get("kind") in ("protocol", "refused", "timeout", "http"):
            time.sleep(0.3)
            why = _last_error(lines)
            if why:
                r["error"] = f"经 {ENGINE_NAMES[engine]} 连接失败：{why}{_hint(why, dns)}"
        r["engine"] = engine
        return r
    finally:
        p.terminate()
        try:
            p.wait(3)
        except subprocess.TimeoutExpired:
            p.kill()
        os.unlink(path)
