#!/usr/bin/env python3
"""AliasDock 面板（仅标准库）。经挂载的 docker.sock 管理浏览器所在的 compose 项目 aliasdock-browsers。
登录用随机会话令牌（HttpOnly Cookie，服务端可吊销）；写操作要求 X-Hub 头且同源，防 CSRF。
/n/ /api/notes/ /api/meta/ /api/totp/ /notes.js 转发给 hub（记事板）。
"""
import html
import http.client
import io
import json
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlsplit

APP = os.environ.get("ALIASDOCK_APP") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(APP, "tools"))
import core  # noqa: E402

STATIC = os.path.join(APP, "manager", "static")
HUB_STATIC = os.path.join(APP, "hub", "static")
COOKIE = "aliasdock_session"
BATCH_TTL = 1800
MAX_UPLOAD = 50 * 1024 ** 3
MAX_BODY = 2_000_000
UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
HOP_HEADERS = {"connection", "keep-alive", "proxy-connection", "cookie", "upgrade", "te", "trailer"}


# ================================================================ 后台任务：生成配置并应用到 docker
class Job:
    def __init__(self):
        self.lock = threading.Lock()
        self.cv = threading.Condition(self.lock)
        self.queue = []          # [(标题, 函数, quiet)]
        self.state = {"id": 0, "running": False, "quiet": False, "title": "", "log": [], "ok": None,
                      "finished_at": None}
        threading.Thread(target=self._worker, daemon=True).start()

    def submit(self, title, fn, quiet=False):
        """quiet：成功后面板只弹提示，不保留日志条"""
        with self.cv:
            # 连续多次“应用”只需跑最后一次
            if fn is apply_all:
                self.queue = [q for q in self.queue if q[1] is not apply_all]
            self.queue.append((title, fn, quiet))
            self.cv.notify()

    def log(self, line):
        with self.lock:
            self.state["log"].append(line.rstrip())
            del self.state["log"][:-400]

    def snapshot(self):
        with self.lock:
            return {**self.state, "log": self.state["log"][-80:], "queued": len(self.queue)}

    def _worker(self):
        while True:
            with self.cv:
                while not self.queue:
                    self.cv.wait()
                title, fn, quiet = self.queue.pop(0)
                self.state.update(id=self.state["id"] + 1, quiet=quiet,
                                  running=True, title=title, log=[], ok=None, finished_at=None)
            try:
                fn(self.log)
                ok = True
            except Exception as e:   # noqa: BLE001 — 任务失败要显示给用户
                self.log(f"✗ {e}")
                ok = False
            with self.lock:
                self.state.update(running=False, ok=ok, finished_at=int(time.time()))
            STATUS.invalidate()


PURGE = set()                 # 已删除、需连同数据卷一起清理的浏览器 key
PURGE_LOCK = threading.Lock()


def apply_all(log):
    with PURGE_LOCK:
        purge = set(PURGE)
    core.apply(log, purge)
    with PURGE_LOCK:
        PURGE.difference_update(purge)


JOB = Job()


# ================================================================ 容器状态
class Status:
    def __init__(self):
        self.at, self.data, self.image, self.lock = 0, {}, False, threading.Lock()

    def invalidate(self):
        self.at = 0

    def get(self):
        with self.lock:
            if time.time() - self.at > 3:
                self.data = core.project_status()
                self.image = core.image_exists(core.BROWSER_IMAGE)
                self.at = time.time()
            return dict(self.data), self.image


STATUS = Status()


def _count(kind, board):
    try:
        with open(os.path.join(core.HUBDATA, kind, f"{board}.json"), encoding="utf-8") as f:
            return len(json.load(f))
    except (OSError, ValueError):
        return 0


def notes_count(board):
    return _count("notes", board)


def totp_count(board):
    return _count("totp", board)


def proxy_view(st, p):
    return p.public(st.users(p.id))


def browser_view(st, b, status):
    v = {"id": b.id, "key": b.key, "name": b.name, "note": b.note, "created": b.created, "url": f"/b/{b.id}/",
         "board": b.key, "opts": b.opts, "effective": b.effective(), "stopped": b.stopped, "proxy_id": b.proxy_id,
         "browser": status.get(f"browser-{b.key}", "未创建"), "proxy_state": status.get(f"proxy-{b.key}", "未创建"),
         "notes": notes_count(b.key), "totp": totp_count(b.key), "volume": core.data_volume(b.key)}
    p = st.proxy(b.proxy_id) if b.proxy_id not in (None, core.DIRECT) else None
    if p:
        eng, err = p.pick()
        v["proxy"] = {"id": p.id, "name": p.name, **core.links.display(p.spec), "engine_eff": eng,
                      "engine_err": err, "dns": p.eff_dns()}
        # 共用代理 = 同一出口 IP，网站可能关联这些浏览器
        v["shared_with"] = _refs(x for x in st.users(p.id) if x.id != b.id)
    check = st.exit_check(b)
    v.update(check=check, mismatch=core.mismatch(b, check))
    return v


def load_state():
    with core.locked():
        return core.load_state()


def _refs(bs):
    """[{id, name}]：给页面显示用的浏览器列表"""
    return [{"id": x.id, "name": x.name} for x in bs]


# ================================================================ 启动 / 停止 / 重启
def power(bid, action):
    """停止状态写入 state.json，之后 apply 和重启都不会把它拉起"""
    with core.locked():
        st = core.load_state()
        b = st.browser(bid)
        if not b:
            raise LookupError(bid)
        if action == "restart" and b.stopped:
            action = "start"
        if action in ("stop", "start"):
            b.stopped = action == "stop"
            core.save_state(st)
    services = core.node_services(b.key)
    if action == "stop":
        cmd = ["stop", *services]                 # 30 秒宽限期，让浏览器把 Cookie 等写盘
    elif action == "start":
        cmd = ["up", "-d", *services]             # 用 up：停止期间改过的配置会在此时生效
    else:
        cmd = ["restart", f"browser-{b.key}"]
    verb = {"restart": "重启", "stop": "停止", "start": "启动"}[action]

    def fn(log):
        if action == "start":                     # 停止期间可能改过绑定等：先重新生成配置
            with core.locked():
                core.generate(core.load_state())
        core.run(core.COMPOSE + cmd, log)
        if action == "start":                     # 容器可能被重建：补写共享书签
            core.sync_bookmarks(load_state(), keys=[b.key])
    JOB.submit(f"{verb} {b.name}", fn, quiet=True)
    STATUS.invalidate()
    return {"stopped": b.stopped}


# ================================================================ 导入预检批次（服务端暂存，密码不回传给页面）
BATCHES = {}
BATCH_LOCK = threading.Lock()


def preview(text):
    cands, errs = core.parse_text(text, "输入")
    st = load_state()
    core.plan(st, cands)
    todo = [c for c in cands if c["action"] in ("new", "update", "inactive")]
    by_id = {p.id: p for p in st.proxies}
    items = []
    for c in todo:
        old = by_id.get(c["target"])
        items.append((c["spec"], old.eff_dns() if old else None, old.engine if old else "auto"))
    for c, r in zip(todo, core.check_many(items)):
        c["check"] = r
    core.plan(st, cands)          # 自动识别出协议后重新比较
    taken = {p.name.lower() for p in st.proxies}
    rows = []
    for i, c in enumerate(cands):
        name = None
        if c["action"] in ("new", "inactive"):
            name = core.suggest_name(c.get("name"), c.get("check"), taken)
            taken.add(name.lower())
        target = by_id.get(c["target"])
        eng, err = core.engines.pick(c["spec"])
        rows.append({"i": i, **core.links.display(c["spec"]), "type": c["spec"]["type"],
                     "action": c["action"], "reason": c["reason"], "target": target.name if target else None,
                     "bound": "、".join(x.name for x in st.users(target.id)) if target else None,
                     "check": c.get("check"), "name": name, "note": c.get("note", ""),
                     "engine_eff": eng, "engine_err": err})
    bid = secrets.token_hex(8)
    now = time.time()
    with BATCH_LOCK:
        for k in [k for k, x in BATCHES.items() if now - x["t"] > BATCH_TTL]:
            del BATCHES[k]
        BATCHES[bid] = {"t": now, "cands": cands}
    return {"batch": bid, "rows": rows, "errors": errs}


def commit(bid, picks, platform, brand):
    """picks：[{i, name, note, browser: 是否同时新建浏览器并绑定}]"""
    with BATCH_LOCK:
        batch = BATCHES.get(bid)
    if not batch:
        raise ValueError("预检结果已过期，请重新检测")
    with core.locked():
        st = core.load_state()
        ptaken = {p.name.lower() for p in st.proxies}
        btaken = {x.name.lower() for x in st.browsers}
        fresh = core.plan(st, [dict(c, spec=dict(c["spec"])) for c in batch["cands"]])   # 期间可能有变化，重新判断
        added, updated, created = [], [], []
        for pk in picks:
            if not isinstance(pk, dict):
                raise ValueError("rows 格式不对")
            i = int(pk["i"])
            if not 0 <= i < len(fresh):
                continue
            c, orig = fresh[i], batch["cands"][i]
            check = orig.get("check")
            if c["action"] == "update":
                p = st.proxy(c["target"])
                p.spec = c["spec"]
                p.last_check = core.stamp(check) if check else p.last_check
                updated.append(p.name)
            elif c["action"] in ("new", "inactive"):
                name = core.clean_name(pk.get("name"))
                err = core.validate_name(name, ptaken)
                if err:
                    raise ValueError(f"{core.links.display(c['spec'])['endpoint']}：{err}")
                if c["spec"]["type"] in ("socks5", "http") and not c["spec"].get("scheme"):
                    raise ValueError(f"{core.links.display(c['spec'])['endpoint']}：无法确定协议，请写明协议后重新检测")
                ptaken.add(name.lower())
                p = core.ProxyItem(name, c["spec"], core.clean_note(pk.get("note")), last_check=core.stamp(check))
                st.proxies.append(p)
                added.append(name)
                if pk.get("browser"):
                    bname = core.suggest_name(name, None, btaken)
                    btaken.add(bname.lower())
                    st.browsers.append(core.Browser(bname, core.opts_from_check(check, platform, brand),
                                                    p.note, proxy_id=p.id))
                    created.append(bname)
        if not added and not updated:
            raise ValueError("没有选中任何可添加或更新的条目")
        core.save_state(st)
    with BATCH_LOCK:
        BATCHES.pop(bid, None)
    return added, updated, created


# ================================================================ 修改代理 / 浏览器
def edit_proxy(pid, body):
    with core.locked():
        st = core.load_state()
        p = st.proxy(pid)
        if not p:
            raise LookupError(pid)
        users = st.users(pid)
        changed = False
        if "name" in body:
            name = core.clean_name(body["name"])
            err = core.validate_name(name, {x.name.lower() for x in st.proxies if x is not p})
            if err:
                raise ValueError(err)
            p.name = name
        if "note" in body:
            p.note = core.clean_note(body["note"])
        spec = p.spec
        if str(body.get("link") or "").strip():
            cands, errs = core.parse_text(str(body["link"]))
            if errs or len(cands) != 1:
                raise ValueError(errs[0] if errs else "请只填写一个代理")
            spec = cands[0]["spec"]
            if spec["type"] in ("socks5", "http") and not spec.get("scheme") and p.spec["type"] in ("socks5", "http"):
                spec.update(scheme=p.spec.get("scheme"), type=p.spec["type"], tls=p.spec.get("tls"))
            ident = core.links.identity(spec)
            if any(x is not p and core.links.identity(x.spec) == ident for x in st.proxies):
                raise ValueError("目录中已有同一账号的代理")
        engine = body.get("engine", p.engine)
        if engine not in core.ENGINE_PREFS:
            raise ValueError("内核不合法")
        dns = body.get("dns", p.dns)
        dns = dns if dns in core.DNS_MODES else None
        err = core.engines.pick(spec, engine)[1]
        if err:
            raise ValueError(err)
        conn_changed = not core.links.same(spec, p.spec) or engine != p.engine or dns != p.dns
        check = None
        if conn_changed and body.get("verify", True):
            check = core.check_spec(spec, dns, engine)
            if not check["ok"]:
                raise ValueError(f"检测不通过：{check['error']}（取消“保存前检测”可强制保存）")
        if conn_changed:
            spec["name"] = spec.get("name", "")
            p.spec, p.engine, p.dns, changed = spec, engine, dns, True
            if check:
                p.last_check = core.stamp(check)
        core.save_state(st)
    names = "、".join(b.name for b in users)
    if changed and users:
        JOB.submit(f"更新代理 {p.name}（{names}）", apply_all)
    mm = {b.name: m for b in users if (m := core.mismatch(b, p.last_check))}
    return {"proxy": proxy_view(st, p), "applied": bool(changed and users), "mismatch": mm,
            "bound": _refs(users)}


def edit_browser(bid, body):
    with core.locked():
        st = core.load_state()
        b = st.browser(bid)
        if not b:
            raise LookupError(bid)
        if "name" in body:          # 改名不重建容器
            name = core.clean_name(body["name"])
            err = core.validate_name(name, {x.name.lower() for x in st.browsers if x is not b})
            if err:
                raise ValueError(err)
            b.name = name
        if "note" in body:
            b.note = core.clean_note(body["note"])
        opts = dict(b.opts)
        for k in ("tz", "lang", "platform", "brand", "screen"):
            if k in body:
                v = str(body[k]).strip()
                if k == "screen" and v == "pick":
                    v = core.pick_screen(opts["seed"], opts.get("platform") or core.DEFAULTS["platform"])
                if v and v != b.effective()[k]:
                    opts[k] = v
        err = core.validate_opts(opts)
        if err:
            raise ValueError(err)
        needs_apply = opts != b.opts
        b.opts = opts
        core.save_state(st)
        core.write_instances(st)
    if needs_apply:
        JOB.submit(f"更新浏览器 {b.name}", apply_all)
    return b, needs_apply


class Confirm(Exception):
    """需要用户确认（代理已被其他浏览器使用 / 出口地区与浏览器时区不一致）"""

    def __init__(self, info):
        super().__init__("需要确认")
        self.info = info


def _exit_for(st, target):
    """绑定目标的出口检测结果；从未检测过就现在检测一次"""
    if target == core.DIRECT:
        if not st.direct.get("last_check"):
            st.direct["last_check"] = core.stamp(core.check_direct())
        return st.direct["last_check"]
    p = st.proxy(target)
    if not p:
        raise ValueError("没有这个代理（可能已删除）")
    if not p.last_check:
        p.last_check = core.stamp(core.check_spec(p.spec, p.eff_dns(), p.engine))
    return p.last_check


def _resolve_target(st, target, bid, body):
    """校验绑定目标。代理已被其他浏览器使用时：
    share=True 共用（同一出口 IP）；move=True 从那些浏览器解绑后改绑过来；都没有 → 返回它们，要求确认"""
    if target in (None, core.DIRECT):
        return []
    p = st.proxy(target)
    if not p:
        raise ValueError("没有这个代理（可能已删除）")
    err = p.pick()[1]
    if err:
        raise ValueError(err)
    others = [x for x in st.users(target) if x.id != bid]
    if not others or body.get("share"):
        return []
    if body.get("move"):
        for x in others:
            x.proxy_id = None
        return []
    return others


def bind(bid, body):
    """body：{proxy: 代理id / "direct" / null, fix: true/false（出口地区不一致时是否修正时区语言）, move: bool}"""
    target = body.get("proxy") or None
    with core.locked():
        st = core.load_state()
        b = st.browser(bid)
        if not b:
            raise LookupError(bid)
        check = _exit_for(st, target) if target else None
        core.save_state(st)          # 保存刚做的检测
        before = {x.id for x in st.users(target)} if target not in (None, core.DIRECT) else set()
        busy = _resolve_target(st, target, bid, body)
        mm = core.mismatch(b, check)
        if busy or (mm and body.get("fix") is None):
            raise Confirm({"shared_with": _refs(busy), "mismatch": mm, "exit": check,
                           "current": {k: b.effective()[k] for k in ("tz", "lang")}})
        moved = [x.name for x in st.browsers if x.id in before and x.id != bid and x.proxy_id != target]
        b.proxy_id = target
        restart = bool(mm and body.get("fix"))
        if restart:
            b.opts.update(mm)
        core.save_state(st)
    JOB.submit(f"{b.name} 改绑代理" + ("并修正时区" if restart else ""), apply_all)
    shared = [x.name for x in st.users(target) if x.id != bid] if target not in (None, core.DIRECT) else []
    return {"restart": restart, "mismatch": {} if restart else mm, "shared_with": shared, "moved": moved}


def create_browser(body):
    target = body.get("proxy") or None
    with core.locked():
        st = core.load_state()
        name = core.clean_name(body.get("name"))
        err = core.validate_name(name, {x.name.lower() for x in st.browsers})
        if err:
            raise ValueError(err)
        platform, brand = str(body.get("platform") or ""), str(body.get("brand") or "")
        if platform and not core.OPT_RE["platform"].match(platform) or brand and not core.OPT_RE["brand"].match(brand):
            raise ValueError("系统或品牌不合法")
        check = _exit_for(st, target) if target else None
        busy = _resolve_target(st, target, None, body)
        if busy:
            core.save_state(st)
            raise Confirm({"shared_with": _refs(busy), "mismatch": {}, "exit": check})
        opts = core.opts_from_check(check, platform, brand)
        screen = str(body.get("screen") or "pick")
        if screen != "pick":
            opts["screen"] = screen
            err = core.validate_opts(opts)
            if err:
                raise ValueError(err)
        b = core.Browser(name, opts, core.clean_note(body.get("note")),
                         proxy_id=target)
        st.browsers.append(b)
        core.save_state(st)
    JOB.submit(f"新建浏览器 {b.name}", apply_all)
    return {"id": b.id, "effective": b.effective()}


def check_now(proxy_ids, direct=False):
    """立即检测指定代理（及直连出口），保存并返回 ({代理id: 结果}, 直连结果)"""
    st = load_state()
    todo = [p for p in st.proxies if p.id in proxy_ids]
    results = core.check_many([(p.spec, p.eff_dns(), p.engine) for p in todo])
    res = {p.id: r for p, r in zip(todo, results)}
    d = core.check_direct() if direct else None
    with core.locked():
        st = core.load_state()
        for p in st.proxies:
            if p.id in res:
                p.last_check = core.stamp(res[p.id])
        if d:
            st.direct["last_check"] = core.stamp(d)
        core.save_state(st)
    return res, d


class Checks:
    """后台批量检测：每检测完一个立即保存，面板轮询时逐行看到结果。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.running = set()          # 正在检测/排队的代理 id（"direct" 表示直连）
        self.total = self.done = self.bad = 0
        self.pool = ThreadPoolExecutor(max_workers=8)

    def start(self, ids, direct=False):
        ids = list(dict.fromkeys(ids)) + (["direct"] if direct else [])
        with self.lock:
            if not self.running:          # 上一批已结束：重新计数
                self.total = self.done = self.bad = 0
            ids = [i for i in ids if i not in self.running]
            self.running.update(ids)
            self.total += len(ids)
        st = load_state()
        for i in ids:
            p = st.proxy(i)
            if i == "direct":
                fut = self.pool.submit(core.check_direct)
            elif p:
                fut = self.pool.submit(core.check_spec, p.spec, p.eff_dns(), p.engine)
            else:
                self._finish(i, None)
                continue
            fut.add_done_callback(lambda f, i=i: self._done(i, f))
        return len(ids)

    def _done(self, i, fut):
        try:
            r = fut.result()
        except Exception as e:   # noqa: BLE001
            r = {"ok": False, "kind": "internal", "error": f"检测出错：{e}"}
        self._finish(i, r)

    def _finish(self, i, r):
        if r is not None:
            with core.locked():
                st = core.load_state()
                if i == "direct":
                    st.direct["last_check"] = core.stamp(r)
                elif st.proxy(i):
                    st.proxy(i).last_check = core.stamp(r)
                core.save_state(st)
        with self.lock:
            self.running.discard(i)
            self.done += 1
            self.bad += bool(r is not None and not r.get("ok"))

    def snapshot(self):
        with self.lock:
            return {"running": sorted(self.running), "total": self.total, "done": self.done, "bad": self.bad}


CHECKS = Checks()


def delete_proxies(ids, force):
    with core.locked():
        st = core.load_state()
        gone = [p for p in st.proxies if p.id in ids]
        users = [b for p in gone for b in st.users(p.id)]
        if users and not force:
            raise Confirm({"bound": _refs(users)})
        for b in users:
            b.proxy_id = None
        st.proxies = [p for p in st.proxies if p.id not in ids]
        core.save_state(st)
    if users:
        JOB.submit(f"删除 {len(gone)} 个代理（{'、'.join(b.name for b in users)} 已断网）", apply_all)
    return {"deleted": len(gone), "offline": [b.name for b in users]}


def delete_browser(bid, purge):
    """purge：连同数据卷一起删除"""
    with core.locked():
        st = core.load_state()
        b = st.browser(bid)
        if not b:
            raise LookupError(bid)
        st.browsers = [x for x in st.browsers if x.id != bid]
        core.save_state(st)
        core.write_instances(st)
    if purge:
        with PURGE_LOCK:
            PURGE.add(b.key)
    JOB.submit(f"删除浏览器 {b.name}" + ("（含数据）" if purge else ""), apply_all)


def save_bookmarks(body):
    bm, errs = core.clean_bookmarks(body if isinstance(body, dict) else {})
    if errs:
        raise ValueError("；".join(errs[:5]))
    with core.locked():
        st = core.load_state()
        st.bookmarks = bm
        core.save_state(st)
    ok, failed = core.sync_bookmarks(st)
    return {"bookmarks": bm, "synced": ok, "failed": failed}


# ================================================================ 备份 / 恢复
HUB_DIRS = ("notes", "totp")        # 记事板、两步验证，按 key 存放


def _add_bytes(tar, name, data):
    info = tarfile.TarInfo(name)
    info.size, info.mtime, info.mode = len(data), int(time.time()), 0o600
    tar.addfile(info, io.BytesIO(data))


def write_backup(out, with_data):
    """把代理池与浏览器配置、记事板、两步验证（可选：各浏览器数据卷）打成 tar.gz 写入 out。"""
    with core.locked():
        st = core.load_state()
        state = {}
        if os.path.exists(core.STATE_FILE):
            with open(core.STATE_FILE, "rb") as f:
                state["state.json"] = f.read()
    with tarfile.open(fileobj=out, mode="w|gz") as tar:
        _add_bytes(tar, "manifest.json", json.dumps({
            "app": "aliasdock", "version": 1, "created": time.strftime("%Y-%m-%d %H:%M:%S"),
            "browsers": [b.name for b in st.browsers], "proxies": len(st.proxies),
            "with_data": with_data}, ensure_ascii=False).encode())
        for f, data in state.items():
            _add_bytes(tar, f"state/{f}", data)
        for d in HUB_DIRS:
            src = os.path.join(core.HUBDATA, d)
            for f in sorted(os.listdir(src)) if os.path.isdir(src) else []:
                if f.endswith(".json"):
                    tar.add(os.path.join(src, f), arcname=f"{d}/{f}")
        if with_data:
            for b in st.browsers:
                with tempfile.NamedTemporaryFile(dir="/tmp", suffix=".tar") as tmp:
                    # 用本镜像起一个临时容器读取数据卷；跳过可再生的缓存
                    r = subprocess.run(["docker", "run", "--rm", "-v", f"{core.data_volume(b.key)}:/d:ro",
                                        "--entrypoint", "tar", core.APP_IMAGE, "-C", "/d",
                                        "--exclude=./.cache", "-cf", "-", "."], stdout=tmp, stderr=subprocess.PIPE)
                    # GNU tar 退出码 1 = 读取时有文件被改动（浏览器运行中），内容仍可用；更大的值是真失败
                    if r.returncode not in (0, 1):
                        raise RuntimeError(f"导出 {b.name} 的数据失败：{r.stderr.decode(errors='replace').strip()}")
                    tmp.flush()
                    tar.add(tmp.name, arcname=f"data/{b.key}.tar")


BACKUP_STATE = "state/state.json"


def restore_job(path):
    def fn(log):
        try:
            with tarfile.open(path, "r:gz") as tar:
                members = {m.name: m for m in tar.getmembers() if m.isfile()}
                if BACKUP_STATE not in members:
                    raise RuntimeError(f"不是有效的备份文件（缺少 {BACKUP_STATE}）")
                st = core.State.from_json(json.load(tar.extractfile(members[BACKUP_STATE])))
                core.check_state(st)
                for p in st.proxies:
                    core.links.validate(p.spec)
                log(f"备份中有 {len(st.browsers)} 个浏览器、{len(st.proxies)} 个代理")
                if os.path.exists(core.COMPOSE_FILE):
                    core.run(core.COMPOSE + ["down"], log)        # 停掉现有容器（数据卷保留）
                for name, m in members.items():
                    mm = re.fullmatch(r"data/(.+)\.tar", name)
                    if mm and core.KEY_RE.match(mm[1]):
                        log(f"恢复 {mm[1]} 的浏览器数据…")
                        vol = core.data_volume(mm[1])
                        # 带上 compose 的标签，compose 才会把它当作自己的卷
                        subprocess.run(["docker", "volume", "create",
                                        "--label", f"com.docker.compose.project={core.PROJECT}",
                                        "--label", f"com.docker.compose.volume={vol}", vol],
                                       capture_output=True)
                        p = subprocess.Popen(["docker", "run", "--rm", "-i", "-v", f"{vol}:/d",
                                              "--entrypoint", "sh", core.APP_IMAGE, "-c",
                                              "find /d -mindepth 1 -delete && tar -xf - -C /d"],
                                             stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
                        shutil.copyfileobj(tar.extractfile(m), p.stdin)
                        p.stdin.close()
                        if p.wait() != 0:
                            raise RuntimeError(f"恢复 {mm[1]} 失败：{p.stderr.read().decode(errors='replace')}")
                for name, m in members.items():
                    mm = re.fullmatch(r"(notes|totp)/(.+)\.json", name)
                    if mm and core.KEY_RE.match(mm[2]):
                        os.makedirs(os.path.join(core.HUBDATA, mm[1]), exist_ok=True)
                        with open(os.path.join(core.HUBDATA, mm[1], f"{mm[2]}.json"), "wb") as f:
                            shutil.copyfileobj(tar.extractfile(m), f)
                with core.locked():
                    core.save_state(st)
            log("配置与数据已恢复，开始启动…")
        finally:
            os.unlink(path)
        core.apply(log)
    return fn


# ================================================================ HTTP
class ChunkedWriter:
    """HTTP/1.1 分块传输编码"""

    def __init__(self, w):
        self.w = w

    def write(self, data):
        if data:
            self.w.write(b"%x\r\n%s\r\n" % (len(data), bytes(data)))
        return len(data)

    def flush(self):
        self.w.flush()

    def end(self):
        self.w.write(b"0\r\n\r\n")


class LoginGate:
    """密码校验串行进行，失败后在锁内等待：并发请求也无法加快暴力尝试"""
    DELAY = 1.5

    def __init__(self):
        self.lock = threading.Lock()

    def check(self, password):
        with self.lock:
            if core.auth_check(password):
                return True
            time.sleep(self.DELAY)
            return False


LOGIN = LoginGate()
AUTH_LOCK = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    server_version = "aliasdock"
    timeout = 120           # 防止慢速连接长期占用线程；转发 WebSocket 时取消

    def log_message(self, fmt, *args):
        pass

    def send_response(self, code, message=None):
        self.responded = True
        super().send_response(code, message)

    def send(self, code, body=b"", ctype="application/json; charset=utf-8", headers=()):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        if code != 204:          # 204 不能带正文相关的头
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def file(self, path):
        with open(path, "rb") as f:
            data = f.read()
        ext = path.rsplit(".", 1)[-1]
        self.send(200, data, {"html": "text/html", "css": "text/css", "js": "text/javascript"}[ext] + "; charset=utf-8")

    def cookie_token(self):
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def authed(self):
        return core.auth_load() is not None and core.session_valid(self.cookie_token())

    def _cookie(self, value, max_age):
        # 经 HTTPS 反向代理访问时加 Secure（伪造该头只会让 Cookie 更严格）
        secure = "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""
        return ("Set-Cookie", f"{COOKIE}={value}; HttpOnly; SameSite=Strict; Path=/; Max-Age={max_age}{secure}")

    def login_cookie(self):
        return self._cookie(core.session_create(), core.SESSION_TTL)

    def logout_cookie(self):
        return self._cookie("", 0)

    def write_ok(self):
        origin = self.headers.get("Origin")
        return self.headers.get("X-Hub") == "1" and (origin is None or urlsplit(origin).netloc == self.headers.get("Host"))

    def content_length(self, limit):
        raw = (self.headers.get("Content-Length") or "0").strip()
        if not raw.isdigit():
            raise ValueError("Content-Length 不合法")
        if int(raw) > limit:
            raise ValueError("请求太大")
        return int(raw)

    def body(self):
        n = self.content_length(MAX_BODY)
        data = json.loads(self.rfile.read(n) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("请求体应为 JSON 对象")
        return data

    # ---------------- 转发到 hub（记事板）
    def forward_hub(self):
        try:
            n = self.content_length(MAX_BODY)
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        data = self.rfile.read(n) if n else None
        headers = {k: v for k, v in self.headers.items()
                   if k.lower() in ("content-type", "x-hub", "origin", "host")}
        try:
            c = http.client.HTTPConnection("hub", 8080, timeout=15)
            c.request(self.command, self.path, body=data, headers=headers)
            r = c.getresponse()
            body = r.read()
        except OSError:
            return self.send(502, {"error": "记事板服务(hub)未运行"})
        self.send(r.status, body, r.getheader("Content-Type") or "application/octet-stream")

    # ---------------- 登录 / 首次设置
    def auth_route(self, path):
        if path == "/api/auth/state" and self.command == "GET":
            return self.send(200, {"setup": core.auth_load() is None, "authed": self.authed()})
        if self.command != "POST" or not self.write_ok():
            return self.send(403, {"error": "禁止访问"})
        b = self.body()
        pw = str(b.get("password") or "")
        if path == "/api/auth/setup":
            with AUTH_LOCK:
                if core.auth_load() is not None:
                    return self.send(409, {"error": "已经设置过密码，请直接登录"})
                core.auth_set(pw)
            return self.send(200, {}, headers=[self.login_cookie()])
        if path == "/api/auth/login":
            if LOGIN.check(pw):
                return self.send(200, {}, headers=[self.login_cookie()])
            return self.send(403, {"error": "密码不对"})
        if path == "/api/auth/logout":
            core.session_drop(self.cookie_token())
            return self.send(200, {}, headers=[self.logout_cookie()])
        return self.send(404, {"error": "不存在"})

    def backup(self, q):
        """分块传输：中途失败时不发结束块，下载会被标为失败，不会留下残缺的备份"""
        with_data = q.get("data", ["0"])[0] == "1"
        fname = time.strftime("aliasdock-%Y%m%d-%H%M%S") + ("-full" if with_data else "") + ".tar.gz"
        self.protocol_version = "HTTP/1.1"
        self.send_response(200)
        self.send_header("Content-Type", "application/gzip")
        self.send_header("Content-Disposition", f'attachment; filename="{fname}"')
        self.send_header("Cache-Control", "no-store")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        out = ChunkedWriter(self.wfile)
        try:
            write_backup(out, with_data)
            out.end()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def restore(self):
        n = self.content_length(MAX_UPLOAD)
        if not n:
            raise ValueError("没有收到文件")
        if JOB.snapshot()["running"]:
            raise ValueError("有任务正在进行，请稍后再试")
        fd, tmp = tempfile.mkstemp(dir="/tmp", suffix=".tar.gz")
        try:
            with os.fdopen(fd, "wb") as f:
                left = n
                while left:
                    chunk = self.rfile.read(min(left, 1 << 20))
                    if not chunk:
                        raise ValueError("上传中断")
                    f.write(chunk)
                    left -= len(chunk)
            with tarfile.open(tmp, "r:gz") as tar:
                if BACKUP_STATE not in tar.getnames():
                    raise ValueError("不是有效的备份文件")
        except (ValueError, tarfile.TarError, OSError, EOFError) as e:
            os.unlink(tmp)
            raise ValueError(f"备份文件无效：{e}") from None
        JOB.submit("从备份恢复", restore_job(tmp))
        return self.send(202, {})

    # ---------------- 浏览器网页桌面：/b/<id>/… → desk-<key>:3000（转发容器再转给浏览器容器）
    def forward_desktop(self, bid, rest):
        b = load_state().browser(bid)
        if not b:
            return self.send(404, "没有这个浏览器（可能已删除）".encode(), "text/plain; charset=utf-8")
        if rest == "":
            return self.send(301, headers=[("Location", f"/b/{bid}/")])
        if rest == "/manifest.json" and self.command == "GET":
            # 网页桌面从这里取标签页标题：用当前名字，改名无需重建容器
            return self.send(200, {"name": b.name, "short_name": b.name, "manifest_version": 2,
                                   "version": "1.0.0", "display": "fullscreen", "background_color": "#000000",
                                   "theme_color": "#000000", "start_url": f"/b/{bid}/",
                                   "icons": [{"src": "icon.png", "type": "image/png", "sizes": "180x180"}]})
        if self.headers.get("Transfer-Encoding"):
            return self.send(411, {"error": "不支持分块传输的请求体"})
        try:
            left = self.content_length(MAX_UPLOAD)
        except ValueError as e:
            return self.send(400, {"error": str(e)})
        try:
            up = socket.create_connection((f"desk-{b.key}", 3000), timeout=10)
        except OSError:
            return self.unavailable(b)
        upgrade = "upgrade" in (self.headers.get("Connection") or "").lower() and self.headers.get("Upgrade")
        lines = [f"{self.command} {self.path} HTTP/1.1"]
        lines += [f"{k}: {v}" for k, v in self.headers.items() if k.lower() not in HOP_HEADERS]
        lines += [f"Upgrade: {upgrade}", "Connection: Upgrade"] if upgrade else ["Connection: close"]
        self.close_connection = True
        try:
            up.sendall(("\r\n".join(lines) + "\r\n\r\n").encode("latin-1"))
            while left > 0:
                chunk = self.rfile.read(min(left, 1 << 16))
                if not chunk:
                    break
                up.sendall(chunk)
                left -= len(chunk)
            up.settimeout(None)
            if upgrade:      # WebSocket：长连接，取消超时，双向转发直到任一方关闭
                self.connection.settimeout(None)
                def client_to_up():
                    try:
                        while data := self.rfile.read1(1 << 16):
                            up.sendall(data)
                    except OSError:
                        pass
                    try:
                        up.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass
                threading.Thread(target=client_to_up, daemon=True).start()
            sent = 0
            while data := up.recv(1 << 16):
                self.wfile.write(data)
                sent += len(data)
            if not sent and not upgrade:
                return self.unavailable(b)
        except OSError:
            pass
        finally:
            up.close()

    def unavailable(self, b):
        name = html.escape(b.name)
        if b.stopped:
            body = (f"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=30>"
                    f"<title>{name}（已停止）</title><body style='font:15px system-ui;padding:40px'>"
                    f"<h2>{name}：已停止</h2><p>请回到面板，在该浏览器的 ⋯ 菜单中点“启动”。"
                    f"启动后本页会自动连上（每 30 秒检查一次）。</p>")
            return self.send(503, body.encode(), "text/html; charset=utf-8")
        body = (f"<!doctype html><meta charset=utf-8><meta http-equiv=refresh content=5>"
                f"<title>{name}</title><body style='font:15px system-ui;padding:40px'>"
                f"<h2>{name}：浏览器未运行或正在启动</h2><p>5 秒后自动重试。若一直如此，请回到面板查看状态。</p>")
        return self.send(502, body.encode(), "text/html; charset=utf-8")

    def route(self):
        self.responded = False
        try:
            self._route()
        except Exception:   # noqa: BLE001 — 意外错误也要给页面一个回应，而不是直接断开
            traceback.print_exc()
            self.close_connection = True
            if not self.responded:
                try:
                    self.send(500, {"error": "内部错误，详见 manager 容器日志"})
                except OSError:
                    pass

    def _route(self):
        url = urlsplit(self.path)
        path, q = url.path, parse_qs(url.query)
        try:
            if path.startswith("/api/auth/"):
                return self.auth_route(path)
            if not self.authed():
                if path in ("/", "/login") and self.command == "GET":
                    return self.file(os.path.join(STATIC, "login.html"))
                if path == "/app.css":
                    return self.file(os.path.join(HUB_STATIC, "app.css"))
                if path.startswith("/b/"):
                    return self.send(302, headers=[("Location", "/")])
                return self.send(401, {"error": "未登录"})
            m_desk = re.fullmatch(rf"/b/({UUID})(/.*)?", path)
            if m_desk:      # 网页桌面自身的请求（含 WebSocket）；Cookie 为 SameSite=Strict，跨站请求带不上它
                return self.forward_desktop(m_desk[1], m_desk[2] or "")
            if self.command != "GET" and not self.write_ok():
                return self.send(403, {"error": "禁止访问"})
        except (ValueError, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e)})

        if path.startswith(("/n/", "/api/notes/", "/api/meta/", "/api/totp/")) or path == "/notes.js":
            return self.forward_hub()
        if self.command == "GET":
            if path == "/":
                return self.file(os.path.join(STATIC, "index.html"))
            if path == "/panel.js":
                return self.file(os.path.join(STATIC, "panel.js"))
            if path == "/app.css":
                return self.file(os.path.join(HUB_STATIC, "app.css"))
            if path == "/api/m/state":
                st = load_state()
                status, image = STATUS.get()
                return self.send(200, {
                    "browsers": [browser_view(st, b, status) for b in st.browsers],
                    "proxies": [proxy_view(st, p) for p in st.proxies],
                    "direct": st.direct, "checks": CHECKS.snapshot(),
                    "bookmarks": len(st.bookmarks["items"]),
                    "hub": status.get("hub", "未创建"), "shared_notes": notes_count("shared"),
                    "engines": list(core.engines.ENGINES),
                    "version": {"version": core.BUILD_VERSION, "revision": core.BUILD_REVISION},
                    "image": image, "job": JOB.snapshot(), "defaults": core.DEFAULTS,
                    "screens": {k: list(dict.fromkeys(v)) for k, v in core.SCREENS.items()}})
            if path == "/api/m/job":
                return self.send(200, JOB.snapshot())
            if path == "/api/m/bookmarks":
                return self.send(200, load_state().bookmarks)
            if path == "/api/m/backup":
                return self.backup(q)
            return self.send(404, {"error": "不存在"})

        m_proxy = re.fullmatch(rf"/api/m/proxies/({UUID})(?:/(check|link))?", path)
        m_browser = re.fullmatch(rf"/api/m/browsers/({UUID})(?:/(bind|check|fix|restart|stop|start))?", path)
        try:
            if path == "/api/m/preview" and self.command == "POST":
                text = str(self.body().get("text") or "")
                if not text.strip():
                    raise ValueError("请先粘贴代理或选择文件")
                return self.send(200, preview(text))
            if path == "/api/m/commit" and self.command == "POST":
                body = self.body()
                platform = str(body.get("platform") or core.DEFAULTS["platform"])
                brand = str(body.get("brand") or core.DEFAULTS["brand"])
                if not core.OPT_RE["platform"].match(platform) or not core.OPT_RE["brand"].match(brand):
                    raise ValueError("系统或品牌不合法")
                rows = body.get("rows") or []
                if not isinstance(rows, list):
                    raise ValueError("rows 格式不对")
                added, updated, created = commit(str(body.get("batch")), rows, platform, brand)
                JOB.submit(f"添加 {len(added)} 个 / 更新 {len(updated)} 个代理"
                           + (f"，新建 {len(created)} 个浏览器" if created else ""), apply_all)
                return self.send(200, {"added": added, "updated": updated, "browsers": created})
            if path == "/api/m/check" and self.command == "POST":
                # ids 不写则检测全部；direct 默认在有直连浏览器时检测
                body, st = self.body(), load_state()
                ids = body.get("ids")
                ids = [p.id for p in st.proxies] if ids is None else [str(x) for x in ids]
                direct = body.get("direct")
                if direct is None:
                    direct = body.get("ids") is None and any(x.proxy_id == core.DIRECT for x in st.browsers)
                return self.send(202, {"queued": CHECKS.start(ids, bool(direct)), "checks": CHECKS.snapshot()})
            if path == "/api/m/proxies/delete" and self.command == "POST":
                body = self.body()
                return self.send(200, delete_proxies(set(map(str, body.get("ids") or [])), bool(body.get("force"))))
            if path == "/api/m/bookmarks" and self.command == "PUT":
                return self.send(200, save_bookmarks(self.body()))
            if path == "/api/m/direct/check" and self.command == "POST":
                return self.send(200, check_now([], direct=True)[1])
            if path == "/api/m/browsers" and self.command == "POST":
                return self.send(200, create_browser(self.body()))
            if path == "/api/m/apply" and self.command == "POST":
                JOB.submit("应用配置", apply_all)
                return self.send(202, {})
            if path == "/api/m/image" and self.command == "POST":
                def update(log):
                    core.update_browser_image(log)
                    apply_all(log)          # 让各浏览器换用新镜像
                JOB.submit("更新浏览器镜像", update)
                return self.send(202, {})
            if path == "/api/m/restore" and self.command == "POST":
                return self.restore()
            if path == "/api/m/password" and self.command == "POST":
                body = self.body()
                if not LOGIN.check(str(body.get("old") or "")):
                    raise ValueError("原密码不对")
                core.auth_set(str(body.get("new") or ""))      # 所有会话失效，当前页面换发新会话
                return self.send(200, {}, headers=[self.login_cookie()])
            if m_proxy:
                pid, action = m_proxy[1], m_proxy[2]
                st = load_state()
                p = st.proxy(pid)
                if not p:
                    return self.send(404, {"error": "没有这个代理（可能已删除）"})
                if self.command == "PATCH" and not action:
                    return self.send(200, edit_proxy(pid, self.body()))
                if self.command == "POST" and action == "check":
                    res, _ = check_now([pid])
                    return self.send(200, {"check": res[pid]})
                if self.command == "POST" and action == "link":      # 导出含密钥的链接（POST：需同源 + X-Hub）
                    return self.send(200, {"link": core.links.to_link({**p.spec, "name": p.name})})
                if self.command == "DELETE" and not action:
                    try:
                        return self.send(200, delete_proxies({pid}, q.get("force", ["0"])[0] == "1"))
                    except Confirm as c:
                        names = "、".join(x["name"] for x in c.info["bound"])
                        return self.send(409, {"error": f"该代理正被浏览器“{names}”使用", "bound": c.info["bound"]})
            if m_browser:
                bid, action = m_browser[1], m_browser[2]
                st = load_state()
                b = st.browser(bid)
                if not b:
                    return self.send(404, {"error": "没有这个浏览器（可能已删除）"})
                if self.command == "PATCH" and not action:
                    _, applied = edit_browser(bid, self.body())
                    return self.send(200, {"applied": applied})
                if self.command == "DELETE" and not action:
                    delete_browser(bid, q.get("purge", ["0"])[0] == "1")
                    return self.send(202, {})
                if self.command == "POST" and action == "bind":
                    return self.send(200, bind(bid, self.body()))
                if self.command == "POST" and action == "check":
                    if b.proxy_id == core.DIRECT:
                        r = check_now([], direct=True)[1]
                    elif b.proxy_id:
                        r = check_now([b.proxy_id])[0][b.proxy_id]
                    else:
                        raise ValueError("该浏览器没有绑定代理")
                    return self.send(200, {"check": r, "mismatch": core.mismatch(b, r)})
                if self.command == "POST" and action == "fix":
                    want = core.mismatch(b, st.exit_check(b))
                    if want:
                        edit_browser(bid, want)
                    return self.send(200, {"changed": want})
                if self.command == "POST" and action in ("restart", "stop", "start"):
                    return self.send(202, power(bid, action))
            return self.send(404, {"error": "不存在"})
        except Confirm as c:
            return self.send(409, {"error": "需要确认", "confirm": c.info})
        except LookupError:
            return self.send(404, {"error": "不存在（可能已删除）"})
        except (ValueError, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e)})

    do_GET = do_POST = do_PATCH = do_DELETE = do_PUT = do_HEAD = do_OPTIONS = route


def startup():
    os.makedirs(core.STATE, exist_ok=True)
    os.chmod(core.STATE, 0o700)
    core.prepare_hubdata()
    pw = os.environ.get("PANEL_PASSWORD")
    if pw and core.auth_load() is None:
        core.auth_set(pw)
    with core.locked():
        core.load_state()          # 尽早发现损坏的 state.json
    # 镜像更新或宿主机重启后，让容器与配置对齐
    JOB.submit("启动：对齐配置", apply_all, quiet=True)


if __name__ == "__main__":
    startup()
    print("manager listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
