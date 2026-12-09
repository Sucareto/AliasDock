"""AliasDock 核心：代理池、浏览器、导入去重、生成并应用浏览器的 compose 项目。cli.py 与 manager 共用，仅标准库。

运行在 manager 容器内：
  /state    卷 aliasdock-state：state.json（含代理密码）、auth.json、sessions.json、生成的 compose 文件
  /hubdata  卷 aliasdock-notes：记事板数据与实例列表（hub 只挂这个卷，接触不到代理密码）

代理是全局目录，可绑定到零个或多个浏览器；浏览器的 proxy_id 为代理 id、"direct"（直连）或 None（不上网）。
"""
import fcntl
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import subprocess
import sys
import tarfile
import time
import uuid
import zlib
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

APP = os.environ.get("ALIASDOCK_APP") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(APP, "tools"))
import engines  # noqa: E402
import links  # noqa: E402
import netcheck  # noqa: E402

STATE = os.environ.get("ALIASDOCK_STATE", "/state")
HUBDATA = os.environ.get("ALIASDOCK_HUBDATA", "/hubdata")
STATE_FILE = os.path.join(STATE, "state.json")
LOCK = os.path.join(STATE, ".state.lock")
APPLY_LOCK = os.path.join(STATE, ".apply.lock")
COMPOSE_FILE = os.path.join(STATE, "project", "compose.yaml")
INSTANCES = os.path.join(HUBDATA, "instances.json")

PROJECT = "aliasdock-browsers"     # 不能与 manager 所在的项目 aliasdock 同名
# 镜像名不含“/”时视为本机镜像：浏览器镜像不拉取，直接在本机构建
REGISTRY = "ghcr.io/sucareto"
BUILD_VERSION = os.environ.get("ALIASDOCK_BUILD_VERSION") or "dev"     # 镜像构建时写入
BUILD_REVISION = (os.environ.get("ALIASDOCK_BUILD_REVISION") or "")[:7]
VERSION = os.environ.get("ALIASDOCK_VERSION") or "latest"
APP_IMAGE = os.environ.get("ALIASDOCK_IMAGE") or f"{REGISTRY}/aliasdock-manager:{VERSION}"
BROWSER_IMAGE = os.environ.get("BROWSER_IMAGE") or f"{REGISTRY}/aliasdock-browser:{VERSION}"
BROWSER_CONTEXT = os.path.join(APP, "docker", "browser")
NET_EGRESS = "aliasdock-egress"  # 由 compose.yaml 创建，浏览器项目以 external 引用
VOL_NOTES = "aliasdock-notes"
HUB_UID = "1000:1000"
COMPOSE = ["docker", "compose", "-p", PROJECT, "-f", COMPOSE_FILE]
DIRECT = "direct"

ENV = {k: os.environ.get(k) or d for k, d in {
    "DEFAULT_TZ": "America/New_York", "DEFAULT_LANG": "en-US", "DEFAULT_PLATFORM": "windows",
    "DEFAULT_BRAND": "Chrome", "DEFAULT_DNS": "tunnel", "BROWSER_MEM_LIMIT": "3g",
}.items()}
DEFAULTS = {"tz": ENV["DEFAULT_TZ"], "lang": ENV["DEFAULT_LANG"],
            "platform": ENV["DEFAULT_PLATFORM"], "brand": ENV["DEFAULT_BRAND"], "dns": ENV["DEFAULT_DNS"]}
KEY_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,35}$")    # 内部资源名：容器/卷/网络/记事板文件
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
MAX_NAME = 40
MAX_NOTE = 200
OPT_RE = {
    "tz": re.compile(r"^[A-Za-z_]+(/[A-Za-z0-9_+-]+){0,2}$|^UTC$"),
    "lang": re.compile(r"^[a-z]{2,3}(-[A-Za-z0-9]{2,4})?$"),
    "platform": re.compile(r"^(windows|macos|linux)$"),
    "brand": re.compile(r"^(Chrome|Edge|Opera|Vivaldi)$"),
    "seed": re.compile(r"^\d{1,10}$"),
    "cores": re.compile(r"^(2|4|6|8|10|12|16|20|24)$"),
    "screen": re.compile(r"^(auto|[1-9][0-9]{2,3}x[1-9][0-9]{2,3})$"),
}
# 像素比为 1 时常见的分辨率，重复项即权重（2560x1440 编码更耗 CPU，权重低）。screen=auto 表示跟随查看窗口
SCREENS = {
    "windows": ["1920x1080"] * 5 + ["2560x1440", "1366x768", "1600x900", "1680x1050", "1440x900"],
    "macos": ["1920x1080"] * 3 + ["2560x1440", "1680x1050", "1440x900"],
    "linux": ["1920x1080"] * 4 + ["2560x1440", "1366x768", "1600x900"],
}

# tunnel：经代理隧道 DoH 解析成 IP 再交给代理；proxy：域名交给代理远端解析
DNS_MODES = ("tunnel", "proxy")
ENGINE_PREFS = ("auto", *engines.ENGINES)
# 浏览器只需解析容器名（Docker 内置 DNS）；外部域名一律无解：192.0.2.1 是保留地址，internal 网络也发不出去
BROWSER_DNS = ["192.0.2.1"]


def pick_screen(seed, platform):
    """按指纹种子挑一个常见分辨率"""
    opts = SCREENS.get(platform) or SCREENS["windows"]
    return opts[zlib.crc32(f"screen:{seed}".encode()) % len(opts)]


def new_id():
    return str(uuid.uuid4())


def new_key(browser_id):
    return "n" + browser_id.replace("-", "")[:10]


def clean_name(s):
    return re.sub(r"[\x00-\x1f\x7f]+", " ", str(s or "")).strip()[:MAX_NAME]


def clean_note(s):
    return re.sub(r"[\r\n\t]+", " ", str(s or "")).strip()[:MAX_NOTE]


def validate_name(name, taken=()):
    """taken：同类其他条目名字的小写集合（名字不区分大小写）"""
    if not name:
        return "名字不能为空"
    if len(name) > MAX_NAME:
        return f"名字最多 {MAX_NAME} 个字符"
    if name.lower() in taken:
        return f"名字“{name}”已被使用"
    return None


def stamp(check):
    return {**check, "checked_at": check.get("checked_at") or int(time.time())} if check else None


# ================================================================ 代理
class ProxyItem:
    def __init__(self, name, spec, note="", engine="auto", dns=None, last_check=None, created=None, id=None):
        self.id = id or new_id()
        self.name, self.spec, self.note = name, spec, note or ""
        self.engine = engine if engine in ENGINE_PREFS else "auto"
        self.dns = dns if dns in DNS_MODES else None          # None = 用默认（DEFAULT_DNS）
        self.last_check = last_check
        self.created = created or time.strftime("%Y-%m-%d")

    def eff_dns(self):
        return self.dns or DEFAULTS["dns"]

    def pick(self):
        return engines.pick(self.spec, self.engine)

    def to_json(self):
        return {"id": self.id, "name": self.name, "note": self.note, "created": self.created,
                "spec": self.spec, "engine": self.engine, "dns": self.dns, "last_check": self.last_check}

    @classmethod
    def from_json(cls, d):
        return cls(d["name"], d["spec"], d.get("note"), d.get("engine", "auto"), d.get("dns"),
                   d.get("last_check"), d.get("created"), d.get("id"))

    def public(self, users=()):
        eng, err = self.pick()
        return {"id": self.id, "name": self.name, "note": self.note, "created": self.created,
                "type": self.spec["type"], **links.display(self.spec),
                "engine": self.engine, "engine_eff": eng, "engine_err": err,
                "engines_ok": [e for e in engines.ENGINES if not engines.unsupported(e, self.spec)],
                "dns": self.dns, "dns_eff": self.eff_dns(), "last_check": self.last_check,
                "bound": [{"id": b.id, "name": b.name} for b in users]}


# ================================================================ 浏览器
# id：访问地址 /b/<id>/；key：容器、卷、网络、记事板文件名；name：显示名，可随时改。三者中只有 name 会变
class Browser:
    def __init__(self, name, opts=None, note="", created=None, id=None, key=None, stopped=False, proxy_id=None):
        self.id = id or new_id()
        self.key = key or new_key(self.id)
        self.name = name
        self.opts = {k: v for k, v in dict(opts or {}).items() if k in OPT_RE}
        self.opts.setdefault("seed", str(zlib.crc32(self.key.encode()) & 0x7FFFFFFF))
        if id is None and "screen" not in self.opts:
            self.opts["screen"] = pick_screen(self.opts["seed"], self.opts.get("platform") or DEFAULTS["platform"])
        self.note = note or ""
        self.created = created or time.strftime("%Y-%m-%d")
        self.stopped = bool(stopped)   # 手动停止后，apply 和重启都不会再拉起
        self.proxy_id = proxy_id       # 代理 id / "direct" / None

    def effective(self):
        o = dict(DEFAULTS)
        o.pop("dns")
        o.update(self.opts)
        o.setdefault("cores", str([4, 6, 8, 8, 12, 16][int(o["seed"]) % 6]))
        o.setdefault("screen", "auto")
        return o

    def to_json(self):
        return {"id": self.id, "key": self.key, "name": self.name, "note": self.note, "created": self.created,
                "opts": self.opts, "stopped": self.stopped, "proxy_id": self.proxy_id}

    @classmethod
    def from_json(cls, d):
        return cls(d["name"], d.get("opts"), d.get("note"), d.get("created"), d["id"],
                   d["key"], d.get("stopped", False), d.get("proxy_id"))


def validate_opts(opts):
    for k, v in opts.items():
        if k not in OPT_RE:
            return f"未知选项 {k}"
        if not OPT_RE[k].match(str(v)):
            return f"{k} 的值不合法: {v}"
    if int(opts.get("seed", 0)) > 0x7FFFFFFF:
        return "seed 需小于 2147483648"
    if opts.get("screen", "auto") != "auto":
        w, h = map(int, opts["screen"].split("x"))
        if not (800 <= w <= 3840 and 600 <= h <= 2160):
            return "分辨率需在 800x600 到 3840x2160 之间"
    return None


def _check_defaults():
    """DEFAULT_* 会进入浏览器启动参数：启动时校验"""
    err = validate_opts({k: v for k, v in DEFAULTS.items() if k != "dns"})
    if not err and DEFAULTS["dns"] not in DNS_MODES:
        err = f"dns 的值不合法: {DEFAULTS['dns']}（可选 {' / '.join(DNS_MODES)}）"
    if err:
        raise SystemExit(f"环境变量 DEFAULT_* 设置有误：{err}")


_check_defaults()


# ================================================================ 整体状态
class State:
    def __init__(self, proxies=(), browsers=(), direct=None, bookmarks=None):
        self.proxies, self.browsers = list(proxies), list(browsers)
        self.direct = direct or {}      # {"last_check": …} 直连的出口检测结果
        self.bookmarks = clean_bookmarks(bookmarks or {})[0]   # 共享书签：{"folder": 顶层文件夹名, "items": [...]}

    def proxy(self, pid):
        return next((p for p in self.proxies if p.id == pid), None)

    def browser(self, bid):
        return next((b for b in self.browsers if b.id == bid), None)

    def users(self, pid):
        """绑定了这个代理的浏览器（可能多个：共用出口 IP）"""
        return [b for b in self.browsers if b.proxy_id == pid]

    def exit_check(self, b):
        """浏览器当前出口的检测结果"""
        if b.proxy_id == DIRECT:
            return self.direct.get("last_check")
        p = self.proxy(b.proxy_id)
        return p.last_check if p else None

    def route(self, b):
        """(spec 或 DIRECT spec 或 None, dns, 内核)"""
        if b.proxy_id == DIRECT:
            return engines.DIRECT, "proxy", "sing-box"
        p = self.proxy(b.proxy_id)
        if not p:
            return None, "proxy", "sing-box"
        eng, err = p.pick()
        if err:
            raise ValueError(f"代理 {p.name}：{err}")
        return p.spec, p.eff_dns(), eng

    def to_json(self):
        return {"version": 1, "proxies": [p.to_json() for p in self.proxies],
                "browsers": [b.to_json() for b in self.browsers], "direct": self.direct,
                "bookmarks": self.bookmarks}

    @classmethod
    def from_json(cls, data):
        if "browsers" not in data:
            raise ValueError("不是本版本的数据（缺少 browsers）")
        return cls([ProxyItem.from_json(d) for d in data.get("proxies", [])],
                   [Browser.from_json(d) for d in data.get("browsers", [])], data.get("direct"),
                   data.get("bookmarks"))


# ================================================================ 读写（带文件锁，命令行与面板可同时操作）
@contextmanager
def locked(path=LOCK):
    os.makedirs(STATE, exist_ok=True)
    with open(path, "a") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(f, fcntl.LOCK_UN)


def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return State.from_json(json.load(f))
    except FileNotFoundError:
        return State()


def check_state(st):
    """校验整体状态，不合法时抛 ValueError；顺带清掉指向已删除代理的绑定（会修改 st）。"""
    for kind, items, attrs in (("代理", st.proxies, ("id",)), ("浏览器", st.browsers, ("id", "key"))):
        for attr in attrs:
            vals = [getattr(x, attr) for x in items]
            if len(set(vals)) != len(vals):
                raise ValueError(f"{kind} {attr} 重复")
        names = [x.name.lower() for x in items]
        if len(set(names)) != len(names):
            raise ValueError(f"{kind}名字重复")
    for b in st.browsers:
        if not KEY_RE.match(b.key):
            raise ValueError(f"浏览器 key 不合法: {b.key}")
        if not UUID_RE.match(b.id):
            raise ValueError(f"浏览器 id 不合法: {b.id}")
        # opts 会拼进浏览器的启动参数：从备份恢复等途径来的数据同样要校验
        err = validate_opts(b.opts)
        if err:
            raise ValueError(f"浏览器 {b.name}：{err}")
        if b.proxy_id not in (None, DIRECT) and not st.proxy(b.proxy_id):
            b.proxy_id = None


def save_state(st):
    check_state(st)
    tmp = STATE_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(st.to_json(), f, indent=2, ensure_ascii=False)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, 0o600)
    os.replace(tmp, STATE_FILE)


def find(items, ref):
    """按 id、名字或 key 找（命令行用）"""
    return next((x for x in items if ref in (x.id, x.name, getattr(x, "key", None))), None) or \
        next((x for x in items if x.name.lower() == str(ref).lower()), None)


# ================================================================ 解析输入（分享链接 / 订阅 / socks·http 写法 / JSON 导出）
def parse_export(data, src="JSON"):
    """代理工具导出的 JSON：{"proxies": [...]} 或数组。每项：protocol host port username password
    [name status note/remark]。返回 (候选列表, 错误列表)。"""
    if isinstance(data, str):
        try:
            data = json.loads(data)
        except json.JSONDecodeError as e:
            return [], [f"{src} 不是合法的 JSON（第 {e.lineno} 行：{e.msg}）"]
    rows = data.get("proxies") if isinstance(data, dict) else data
    if not isinstance(rows, list):
        return [], [f"{src} 中没有 proxies 数组"]
    out, errs = [], []
    for i, r in enumerate(rows, 1):
        if not isinstance(r, dict):
            errs.append(f"{src} 第 {i} 条不是对象")
            continue
        get = lambda *ks: next((r[k] for k in ks if r.get(k) not in (None, "")), None)  # noqa: E731
        scheme = str(get("protocol", "scheme", "type") or "").lower() or None
        scheme = "socks5h" if scheme == "socks" else scheme
        host, port = get("host", "address", "server", "ip"), get("port")
        label = r.get("name") or host or f"第 {i} 条"
        if scheme not in (None, *netcheck.SCHEMES):
            errs.append(f"{src} {label}：不支持的协议 {scheme}")
            continue
        if not host or not str(port).isdigit() or not 0 < int(port) < 65536:
            errs.append(f"{src} {label}：缺少 host 或 port")
            continue
        user, pw = get("username", "user", "login"), get("password", "pass", "passwd")
        p = netcheck.Proxy(scheme, str(host).strip().strip("[]"), int(port),
                           None if user is None else str(user), None if user is None else str(pw or ""))
        out.append({"spec": links.from_proxy(p), "name": r.get("name"),
                    "note": clean_note(get("note", "remark", "comment", "备注")),
                    "status": str(r.get("status") or "active").lower(), "src": src})
    return out, errs


def parse_text(text, src="输入"):
    """一段文本：JSON 导出（整段）、base64 订阅（整段）或逐行（分享链接 / socks·http 写法）。"""
    t = text.strip().lstrip("﻿")
    if not t:
        return [], []
    if t[0] in "{[":
        return parse_export(t, src)
    sub = links.maybe_subscription(t)
    if sub:
        t = sub
    out, errs = [], []
    for line in t.splitlines():
        line = line.strip()
        if not line or line.startswith("#") or line.startswith("//"):
            continue
        try:
            if links.is_link(line):
                spec = links.parse_link(line)
                out.append({"spec": spec, "name": spec.pop("name", "") or None, "note": "",
                            "status": "active", "src": src})
                continue
            url, _, note = line.partition(" #")            # socks/http 行尾可带备注：代理  # 备注
            spec = links.from_proxy(netcheck.parse_proxy(url.strip()))
            out.append({"spec": spec, "name": None, "note": clean_note(note), "status": "active", "src": src})
        except ValueError as e:
            shown = line if len(line) < 60 else line[:57] + "…"
            errs.append(f"无法解析 {re.sub(r'://[^@]*@', '://…@', shown)}：{e}")
    return out, errs


def plan(st, cands):
    """去重规划。给每个候选加 action：
      new      新代理
      update   与已有代理同一身份（主机+端口+用户/ID），但连接参数不同 → 覆盖，保留名字、绑定
      same     完全相同 → 跳过
      dup      本批中重复 → 跳过
      inactive 导出文件中状态非 active → 默认跳过"""
    by_id = {links.identity(p.spec): p for p in st.proxies}
    seen = set()
    for c in cands:
        spec = c["spec"]
        k = links.identity(spec)
        c["target"] = None
        if k in seen:
            c["action"], c["reason"] = "dup", "本批中重复"
            continue
        seen.add(k)
        old = by_id.get(k)
        if c.get("status", "active") != "active":
            c["action"], c["reason"] = "inactive", f"状态为 {c['status']}"
        elif old:
            if spec.get("scheme", "x") is None:            # 没写协议：沿用原来的
                spec.update(scheme=old.spec.get("scheme"), type=old.spec["type"], tls=old.spec.get("tls"))
            c["target"] = old.id
            changed = links.diff(old.spec, spec)
            if changed:
                c["action"], c["reason"] = "update", f"与 {old.name} 同一账号，{'、'.join(changed)}不同"
            else:
                c["action"], c["reason"] = "same", f"与 {old.name} 相同"
        else:
            c["action"], c["reason"] = "new", ""
    return cands


def suggest_name(raw, check, taken):
    """优先用导入时的名字，否则按出口国家：US-1、JP-2…；taken 为小写名字集合。"""
    base = clean_name(raw)[:MAX_NAME - 4]
    if base:
        name, i = base, 2
        while name.lower() in taken:
            name, i = f"{base}-{i}", i + 1
        return name
    base = (check.get("country") or "P").upper() if check and check.get("ok") else "P"
    i = 1
    while f"{base}-{i}".lower() in taken:
        i += 1
    return f"{base}-{i}"


def opts_from_check(check, platform=None, brand=None):
    opts = {}
    if check and check.get("ok"):
        if check.get("timezone") and OPT_RE["tz"].match(check["timezone"]):
            opts["tz"] = check["timezone"]
        if check.get("country"):
            opts["lang"] = netcheck.COUNTRY_LANG.get(check["country"], "en-US")
    if platform and platform != DEFAULTS["platform"]:
        opts["platform"] = platform
    if brand and brand != DEFAULTS["brand"]:
        opts["brand"] = brand
    return opts


def mismatch(b, check):
    """出口与浏览器设置不一致之处 → {key: 建议值}"""
    if not check or not check.get("ok"):
        return {}
    o, want = b.effective(), {}
    if check.get("timezone") and check["timezone"] != o["tz"]:
        want["tz"] = check["timezone"]
    lang = netcheck.COUNTRY_LANG.get(check.get("country") or "")
    if lang and lang.split("-")[0] != o["lang"].split("-")[0]:
        want["lang"] = lang
    return want


# ================================================================ 检测
def check_spec(spec, dns=None, engine="auto", timeout=12):
    """socks/http 用纯 Python 检测（诊断更细，可识别协议并改写 spec）；其余协议及指定 Xray 的经临时内核进程检测"""
    if (spec["type"] in ("socks5", "http") and spec.get("scheme", "x") in (None, *netcheck.SCHEMES)
            and (engine != "xray" or not spec.get("scheme"))):
        p = links.to_proxy(spec) if spec.get("scheme") else netcheck.Proxy(
            None, spec["server"], spec["port"], spec.get("username"), spec.get("password"))
        if p.scheme is None:
            scheme, r = netcheck.detect_scheme(p)
            if scheme:
                spec.update(links.from_proxy(netcheck.Proxy(scheme, p.host, p.port, p.user, p.password)),
                            name=spec.get("name", ""))
            return r
        return netcheck.check(p, timeout)
    eng, err = engines.pick(spec, engine)
    if err:
        return {"ok": False, "kind": "engine", "error": err}
    return engines.check(spec, dns or DEFAULTS["dns"], eng, netcheck.check, timeout + 3)


def check_direct():
    return engines.check(engines.DIRECT, "proxy", "sing-box", netcheck.check)


def check_many(items, progress=None):
    """items：[(spec, dns, engine)]，并发检测。"""
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = [ex.submit(check_spec, *it) for it in items]
        out = []
        for i, f in enumerate(futs, 1):
            out.append(f.result())
            if progress:
                progress(i, len(items))
        return out


# ================================================================ 共享书签
# 以 ManagedBookmarks 策略下发（书签栏上的只读文件夹）。docker cp 写入策略目录后 Chromium 几秒内生效，无需重启
MAX_BOOKMARKS = 300
BOOKMARK_FOLDER = "共享书签"
POLICY_DIR = "/etc/chromium/policies/managed"
BOOKMARK_FILE = "shared-bookmarks.json"
_BAD_SCHEME = re.compile(r"^\s*(javascript|data|vbscript|file):", re.I)


def clean_url(u):
    u = str(u or "").strip()
    if not u:
        raise ValueError("网址不能为空")
    if len(u) > 2000 or re.search(r"\s", u):
        raise ValueError(f"网址不合法：{u[:60]}")
    if _BAD_SCHEME.match(u):
        raise ValueError(f"不允许的网址：{u[:60]}")
    if not re.match(r"^[a-z][a-z0-9+.-]*:", u, re.I) or re.match(r"^[^/]+:\d+(/|$)", u):
        u = "https://" + u          # example.com、example.com:8443/x 之类
    return u


def clean_bookmarks(data):
    """→ (规范化后的书签, 错误)。items：[{name, url, folder}]，folder 为空表示直接放在顶层文件夹里。"""
    folder = clean_name(data.get("folder")) or BOOKMARK_FOLDER
    items, errs = [], []
    for i, it in enumerate(data.get("items") or [], 1):
        if not isinstance(it, dict):
            continue
        try:
            url = clean_url(it.get("url"))
        except ValueError as e:
            errs.append(f"第 {i} 条：{e}")
            continue
        name = clean_name(it.get("name")) or re.sub(r"^[a-z]+://(www\.)?", "", url, flags=re.I).rstrip("/")[:MAX_NAME]
        sub = clean_name(it.get("folder"))
        if any(x["url"] == url and x["folder"] == sub for x in items):
            continue                # 同一文件夹里的重复网址只留第一条
        items.append({"name": name, "url": url, "folder": sub})
    if len(items) > MAX_BOOKMARKS:
        errs.append(f"最多 {MAX_BOOKMARKS} 条书签")
        items = items[:MAX_BOOKMARKS]
    return {"folder": folder, "items": items}, errs


def bookmark_policy(bm):
    """共享书签 → Chromium 策略。没有书签时为空策略（文件夹随之消失）。"""
    if not bm.get("items"):
        return {}
    tree, groups = [{"toplevel_name": bm.get("folder") or BOOKMARK_FOLDER}], {}
    for it in bm["items"]:
        node = {"name": it["name"], "url": it["url"]}
        if it.get("folder"):
            g = groups.get(it["folder"])
            if g is None:
                g = groups[it["folder"]] = {"name": it["folder"], "children": []}
                tree.append(g)
            g["children"].append(node)
        else:
            tree.append(node)
    # 书签栏默认只在新标签页显示，而新标签页是记事板：强制显示书签栏，共享书签才看得到
    return {"ManagedBookmarks": tree, "BookmarkBarEnabled": True}


def _tar_one(name, data, mode=0o644):
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        info = tarfile.TarInfo(name)
        info.size, info.mode, info.mtime = len(data), mode, int(time.time())
        t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


def browser_containers():
    """{key: 容器 id}，含已停止的容器"""
    try:
        out = subprocess.run(["docker", "ps", "-a", "--filter", f"label=com.docker.compose.project={PROJECT}",
                              "--format", '{{.ID}} {{.Label "com.docker.compose.service"}}'],
                             capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return {}
    rows = (line.split() for line in out.splitlines())
    return {r[1][len("browser-"):]: r[0] for r in rows if len(r) == 2 and r[1].startswith("browser-")}


def sync_bookmarks(st, log=None, keys=None):
    """把共享书签写进各浏览器容器（keys 为空则全部）。返回 (成功数, 失败的 key 列表)。"""
    data = json.dumps(bookmark_policy(st.bookmarks), ensure_ascii=False, indent=1).encode()
    blob = _tar_one(BOOKMARK_FILE, data)
    wanted = {b.key for b in st.browsers} if keys is None else set(keys)
    targets = {k: c for k, c in browser_containers().items() if k in wanted}

    def push(cid):
        try:
            return subprocess.run(["docker", "cp", "-", f"{cid}:{POLICY_DIR}"], input=blob,
                                  capture_output=True, timeout=30).returncode == 0
        except (OSError, subprocess.SubprocessError):
            return False
    with ThreadPoolExecutor(max_workers=8) as ex:
        res = dict(zip(targets, ex.map(push, targets.values())))
    failed = [k for k, ok in res.items() if not ok]
    if log and targets:
        n = len(st.bookmarks.get("items") or [])
        log(f"共享书签（{n} 条）已同步到 {len(targets) - len(failed)} 个浏览器"
            + (f"，{len(failed)} 个失败" if failed else ""))
    return len(targets) - len(failed), failed


# ================================================================ 生成配置
def write_json(path, obj, mode=0o644):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, indent=2, ensure_ascii=False)
        f.write("\n")
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def chromium_policy(key):
    notes = f"http://hub:8080/n/{key}"
    return {
        # 只有记事板(hub)直连，其余一律走本浏览器的代理容器；浏览器所在网络本身也无法直连外网
        "ProxySettings": {"ProxyMode": "fixed_servers", "ProxyServer": f"socks5://proxy-{key}:1080",
                          "ProxyBypassList": "hub"},
        "NewTabPageLocation": notes, "HomepageLocation": notes,
        "HomepageIsNewTabPage": False, "ShowHomeButton": True,
        "RestoreOnStartup": 1,
        "WebRtcIPHandlingPolicy": "disable_non_proxied_udp",
        "DnsOverHttpsMode": "off", "BrowserSignin": 0, "MetricsReportingEnabled": False,
        "PromotionsEnabled": False, "DefaultBrowserSettingEnabled": False,
    }


def confhash(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True).encode()).hexdigest()[:16]


def data_volume(key):
    return f"aliasdock-data-{key}"


def _escape(obj):
    """compose 会对字符串里的 $ 做变量替换：密码等内容中的 $ 需写成 $$。"""
    if isinstance(obj, str):
        return obj.replace("$", "$$")
    if isinstance(obj, list):
        return [_escape(x) for x in obj]
    if isinstance(obj, dict):
        return {k: _escape(v) for k, v in obj.items()}
    return obj


LOGGING = {"driver": "json-file", "options": {"max-size": "10m", "max-file": "3"}}
MEM_RE = re.compile(r"^[1-9][0-9]*[kmg]?$", re.I)


def browser_limits():
    """浏览器容器的资源上限，避免单个页面拖垮宿主机。BROWSER_MEM_LIMIT=0 表示不限内存"""
    mem = ENV["BROWSER_MEM_LIMIT"].strip()
    limits = {"pids_limit": 4096}
    if mem != "0":
        if not MEM_RE.match(mem):
            raise ValueError(f"BROWSER_MEM_LIMIT 不合法：{mem}（例如 3g、2048m，0 表示不限）")
        limits["mem_limit"] = mem.lower()
    return limits


def screen_env(screen):
    """锁定网页桌面的分辨率"""
    if screen == "auto":
        return {}
    w, h = screen.split("x")
    return {"SELKIES_MANUAL_WIDTH": w, "SELKIES_MANUAL_HEIGHT": h}


def generate(st):
    """写浏览器项目的 compose 文件和 hub 的实例列表。全部内联，不引用宿主机路径，也不映射端口"""
    browsers = st.browsers
    seeds = [b.effective()["seed"] for b in browsers]
    if len(set(seeds)) != len(seeds):
        raise ValueError("有浏览器的指纹种子(seed)相同，请修改")
    keys = [b.key for b in browsers]
    configs, volumes = {}, {VOL_NOTES: {"external": True}}
    services = {
        "hub": {   # 记事板：复用 manager 镜像但不挂 docker.sock、不挂 aliasdock-state；连接所有浏览器网络
            "image": APP_IMAGE, "pull_policy": "never", "restart": "unless-stopped", "user": HUB_UID,
            "command": ["python", "-I", "/app/hub/server.py"],
            "environment": {"HUB_DATA": "/hubdata", "HUB_INSTANCES": "/hubdata/instances.json"},
            "volumes": [f"{VOL_NOTES}:/hubdata"],
            "networks": ["egress"] + [f"net-{k}" for k in keys],
            "logging": LOGGING,
        },
    }
    for b in browsers:
        o, k = b.effective(), b.key
        spec, dns, eng = st.route(b)
        pcfg, pol, dcfg = engines.config(eng, spec, dns), chromium_policy(k), engines.desk_config(f"browser-{k}")
        svc, uid = engines.service(eng)
        configs[f"proxy-{k}"] = {"content": json.dumps(pcfg, ensure_ascii=False)}
        configs[f"desk-{k}"] = {"content": json.dumps(dcfg)}
        configs[f"policy-{k}"] = {"content": json.dumps(pol, ensure_ascii=False)}
        vol = data_volume(k)
        volumes[vol] = {"name": vol}   # 固定卷名：删浏览器（不清数据）后，从备份恢复即可找回
        cli = (f"--fingerprint={o['seed']} --fingerprint-platform={o['platform']} "
               f"--fingerprint-brand={o['brand']} --fingerprint-hardware-concurrency={o['cores']} "
               f"--timezone={o['tz']} --lang={o['lang']} --accept-lang={o['lang']} "
               # 容器里没有 GPU，不加此项 WebGL 不可用（明显破绽）；渲染器名称由 fingerprint-chromium 伪装
               "--enable-unsafe-swiftshader "
               "--no-first-run")
        services[f"proxy-{k}"] = {
            **svc, "restart": "unless-stopped",
            # 内容哈希写进标签：配置变化时一定重建容器
            "labels": {"aliasdock.config": confhash(pcfg)},
            "configs": [{"source": f"proxy-{k}", "target": engines.CONF, "uid": uid, "gid": uid, "mode": 0o400}],
            "networks": ["egress", f"net-{k}"], "logging": LOGGING,
        }
        dsvc, duid = engines.service("sing-box")
        services[f"desk-{k}"] = {      # 网页桌面转发：manager（egress）→ desk-<key>:3000 → browser-<key>:3000
            **dsvc, "restart": "unless-stopped", "labels": {"aliasdock.config": confhash(dcfg)},
            "configs": [{"source": f"desk-{k}", "target": engines.CONF, "uid": duid, "gid": duid, "mode": 0o400}],
            "networks": ["egress", f"net-{k}"], "logging": LOGGING,
        }
        services[f"browser-{k}"] = {
            "image": BROWSER_IMAGE, "pull_policy": "never", "restart": "unless-stopped",
            "shm_size": "1gb", **browser_limits(), "logging": LOGGING,
            # Chromium 沙箱要用 Docker 默认 seccomp 禁止的系统调用
            "security_opt": ["seccomp:unconfined"], "stop_grace_period": "30s",
            "labels": {"aliasdock.config": confhash(pol)},
            # 显示名不放进容器，改名不必重建
            "environment": {"PUID": "1000", "PGID": "1000", "TZ": o["tz"], "SUBFOLDER": f"/b/{b.id}/",
                            "CHROME_CLI": cli, **screen_env(o["screen"])},
            "configs": [{"source": f"policy-{k}",
                         "target": f"{POLICY_DIR}/aliasdock.json", "mode": 0o444}],
            "volumes": [f"{vol}:/config"],
            "dns": BROWSER_DNS, "dns_search": ["."],     # 不继承宿主机的 DNS 与搜索域
            "networks": [f"net-{k}"],
        }
    compose = {
        "name": PROJECT,
        "services": services,
        "networks": {"egress": {"name": NET_EGRESS, "external": True},
                     **{f"net-{k}": {"internal": True} for k in keys}},
        "volumes": volumes,
    }
    if configs:
        compose["configs"] = configs
    write_json(COMPOSE_FILE, _escape(compose), 0o600)
    write_instances(st)
    return compose


def write_instances(st):
    """hub 读取的实例列表（不含密码）。改名、改备注只需更新它，无需重启任何容器。"""
    write_json(INSTANCES, {"instances": [{"key": b.key, "id": b.id, "name": b.name, "note": b.note}
                                         for b in st.browsers]})


# ================================================================ 应用到 Docker
def run(cmd, log, stdin=None, ok_codes=(0,)):
    log("$ " + " ".join(cmd if cmd[:3] != COMPOSE[:3] else ["docker", "compose", *cmd[len(COMPOSE):]]))
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=stdin, text=True)
    for line in p.stdout:
        line = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", line).strip()
        if line:
            log(line)
    if p.wait() not in ok_codes:
        raise RuntimeError(f"命令失败（退出码 {p.returncode}）")


def image_exists(tag):
    return subprocess.run(["docker", "image", "inspect", tag], capture_output=True).returncode == 0


def build_browser_image(log):
    log("在本机构建浏览器镜像（需下载约 1.5 GB，视网络需要几分钟到十几分钟）…")
    run(["docker", "build", "--progress=plain", "-t", BROWSER_IMAGE, BROWSER_CONTEXT], log)


def update_browser_image(log):
    """拉取浏览器镜像；本机镜像名或拉取失败（离线、仓库不可达）时改为在本机构建。"""
    if "/" in BROWSER_IMAGE:
        log(f"拉取浏览器镜像 {BROWSER_IMAGE}（首次约 1.5 GB）…")
        try:
            run(["docker", "pull", BROWSER_IMAGE], log)
            return
        except RuntimeError:
            log("拉取失败，改为在本机构建")
    build_browser_image(log)


def prepare_hubdata():
    os.makedirs(os.path.join(HUBDATA, "notes"), exist_ok=True)
    for base, dirs, files in os.walk(HUBDATA):   # hub 以 HUB_UID 运行
        for x in [base] + [os.path.join(base, f) for f in files]:
            try:
                os.chown(x, *map(int, HUB_UID.split(":")))
            except OSError:
                pass


def node_services(key):
    return [f"proxy-{key}", f"desk-{key}", f"browser-{key}"]


def apply(log=print, purge=()):
    """生成配置并让 Docker 与之一致；purge 中的浏览器（已删除）连同数据卷一起删除。"""
    with locked(APPLY_LOCK):
        with locked():
            st = load_state()
            generate(st)
        prepare_hubdata()
        log(f"已生成 {len(st.browsers)} 个浏览器、{len(st.proxies)} 个代理的配置")
        if st.browsers and not image_exists(BROWSER_IMAGE):
            update_browser_image(log)
        # 手动停止的浏览器保持停止，下次启动时才应用配置变化
        run(COMPOSE + ["up", "-d", "--remove-orphans", "hub",
                       *[s for b in st.browsers if not b.stopped for s in node_services(b.key)]], log)
        stopped = [s for b in st.browsers if b.stopped for s in node_services(b.key)]
        if stopped:
            log(f"保持停止：{', '.join(b.name for b in st.browsers if b.stopped)}")
            run(COMPOSE + ["stop", *stopped], log)
        sync_bookmarks(st, log)
        keys = {b.key for b in st.browsers}
        for key in purge:
            if key not in keys:
                run(["docker", "volume", "rm", "-f", data_volume(key)], log)
        log("✓ 完成")


def project_status():
    """{服务名: 状态}"""
    try:
        out = subprocess.run(COMPOSE + ["ps", "-a", "--format", "json"], capture_output=True, text=True,
                             timeout=15).stdout.strip()
        rows = json.loads(out) if out.startswith("[") else [json.loads(x) for x in out.splitlines() if x]
        return {r["Service"]: r.get("State", "") for r in rows}
    except Exception:   # noqa: BLE001
        return {}


# ================================================================ 面板密码与会话
AUTH = os.path.join(STATE, "auth.json")
SESSIONS = os.path.join(STATE, "sessions.json")
SESSION_LOCK = os.path.join(STATE, ".sessions.lock")
SESSION_TTL = 30 * 86400          # 连续 30 天未使用的会话失效
SESSION_RENEW = 86400             # 使用中的会话最多每天续期一次（减少写盘）
SESSION_MAX = 50                  # 超出时丢弃最早过期的会话
PBKDF2_ITER = 600_000


def auth_load():
    try:
        with open(AUTH, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def auth_set(password):
    """设置/修改面板密码，并使所有已登录的会话失效。"""
    if len(password) < 8:
        raise ValueError("密码至少 8 位")
    salt = os.urandom(16)
    write_json(AUTH, {"salt": salt.hex(), "iter": PBKDF2_ITER,
                      "hash": hashlib.pbkdf2_hmac("sha256", password.encode(), salt, PBKDF2_ITER).hex()}, 0o600)
    session_drop_all()


def auth_check(password):
    a = auth_load()
    if not a:
        return False
    h = hashlib.pbkdf2_hmac("sha256", password.encode(), bytes.fromhex(a["salt"]), a["iter"]).hex()
    return hmac.compare_digest(h, a["hash"])


# 会话令牌是随机值，只把它的 SHA-256 存在服务端：{哈希: 过期时间}。
# 退出登录即删除；改密码时全部删除。
def _token_hash(token):
    return hashlib.sha256(token.encode()).hexdigest()


def _sessions_load():
    try:
        with open(SESSIONS, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (FileNotFoundError, ValueError):
        return {}


def session_create():
    token = secrets.token_urlsafe(32)
    now = int(time.time())
    with locked(SESSION_LOCK):
        live = {k: v for k, v in _sessions_load().items() if v > now}
        live[_token_hash(token)] = now + SESSION_TTL
        keep = sorted(live.items(), key=lambda kv: kv[1])[-SESSION_MAX:]
        write_json(SESSIONS, dict(keep), 0o600)
    return token


def session_valid(token):
    if not token:
        return False
    now, h = int(time.time()), _token_hash(token)
    exp = _sessions_load().get(h)
    if not exp or exp <= now:
        return False
    if exp - now < SESSION_TTL - SESSION_RENEW:
        with locked(SESSION_LOCK):
            d = _sessions_load()
            if h in d:
                d[h] = now + SESSION_TTL
                write_json(SESSIONS, d, 0o600)
    return True


def session_drop(token):
    with locked(SESSION_LOCK):
        d = _sessions_load()
        if d.pop(_token_hash(token or ""), None) is not None:
            write_json(SESSIONS, d, 0o600)


def session_drop_all():
    with locked(SESSION_LOCK):
        write_json(SESSIONS, {}, 0o600)
