#!/usr/bin/env python3
"""记事板服务（仅标准库，无特权）。各浏览器经 http://hub:8080 直连；
宿主机上的面板(manager)把 /n/、/api/notes/、/api/meta/、/api/totp/ 与 /notes.js 转发到这里。

GET  /n/<board>                记事板页面（各浏览器的主页/新标签页）
GET  /api/meta/<board>         记事板所属浏览器的名字与备注
GET  /api/notes/<board>        记事列表
POST /api/notes/<board>        新建
PATCH/DELETE /api/notes/<board>/<id>
GET  /api/totp/<board>         两步验证码（只返回当前/下一个验证码，不返回密钥）
POST /api/totp/<board>         添加：{"text": "otpauth://…（可多行）"} 或 {"secret", "label", "issuer", …}
PATCH/DELETE /api/totp/<board>/<id>
GET  /api/totp/<board>/<id>/secret   查看密钥与 otpauth 链接（用于迁移）

<board> 是浏览器的 key（不随改名变化）或 shared。
验证码在服务端计算：浏览器访问的 http://hub:8080 不是安全上下文，页面里用不了 WebCrypto。
"""
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, unquote, urlsplit


DATA = os.environ.get("HUB_DATA", "/data")
INSTANCES_FILE = os.environ.get("HUB_INSTANCES", "/etc/hub/instances.json")
STATIC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
NOTES_DIR = os.path.join(DATA, "notes")
TOTP_DIR = os.path.join(DATA, "totp")
BOARD = r"([a-z0-9][a-z0-9_-]{0,35})"
SHARED_BOARD = "shared"
COLORS = {"default", "red", "orange", "yellow", "green", "teal", "blue", "purple", "pink", "gray"}
MAX_NOTE = 100_000                     # 标题、正文各自的字符数上限
MAX_BODY = 2 * MAX_NOTE * 4 + 4096     # 请求体字节数上限：UTF-8 每字符最多 4 字节，加上 JSON 开销
LOCK = threading.Lock()


def load_instances():
    """manager 写入的浏览器列表；缺失或损坏时视为空"""
    try:
        with open(INSTANCES_FILE, encoding="utf-8") as f:
            return json.load(f)["instances"]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def instance(board):
    return next((i for i in load_instances() if i["key"] == board), None)


def board_ok(board):
    return board == SHARED_BOARD or instance(board) is not None


def read_list(d, board):
    try:
        with open(os.path.join(d, f"{board}.json"), encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return []


def write_list(d, board, items, mode=0o644):
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, f"{board}.json")
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(items, f, ensure_ascii=False, indent=1)
        f.flush()
        os.fsync(f.fileno())
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def read_notes(board):
    return read_list(NOTES_DIR, board)


def write_notes(board, notes):
    write_list(NOTES_DIR, board, notes)


# ================================================================ TOTP（RFC 6238）
ALGOS = {"SHA1": hashlib.sha1, "SHA256": hashlib.sha256, "SHA512": hashlib.sha512}


def b32decode(secret):
    s = re.sub(r"[\s-]+", "", secret).upper().rstrip("=")
    if not s or not re.fullmatch(r"[A-Z2-7]+", s):
        raise ValueError("密钥不是有效的 Base32（只能包含 A–Z 和 2–7）")
    try:
        key = base64.b32decode(s + "=" * (-len(s) % 8))
    except ValueError:       # binascii.Error：长度不对（漏抄或多抄了字符）
        raise ValueError("密钥长度不对，请检查是否漏抄或多抄了字符") from None
    if len(key) < 10:
        raise ValueError("密钥太短")
    return s, key


def totp(item, t):
    _, key = b32decode(item["secret"])
    counter = int(t // item["period"])
    mac = hmac.new(key, counter.to_bytes(8, "big"), ALGOS[item["algo"]]).digest()
    off = mac[-1] & 0x0F
    code = (int.from_bytes(mac[off:off + 4], "big") & 0x7FFFFFFF) % 10 ** item["digits"]
    return str(code).zfill(item["digits"])


def parse_otpauth(uri):
    u = urlsplit(uri.strip())
    if u.scheme != "otpauth":
        raise ValueError("不是 otpauth:// 链接")
    if u.netloc.lower() != "totp":
        raise ValueError("只支持基于时间的验证码（TOTP），不支持 HOTP")
    q = {k.lower(): v[0] for k, v in parse_qs(u.query).items()}
    label = unquote(u.path.lstrip("/"))
    issuer = q.get("issuer", "")
    if ":" in label:
        pre, label = label.split(":", 1)
        issuer = issuer or pre
    return {"secret": q.get("secret", ""), "label": label.strip(), "issuer": issuer.strip(),
            "algo": q.get("algorithm", "SHA1"), "digits": q.get("digits", 6), "period": q.get("period", 30)}


def clean_totp(d):
    secret, _ = b32decode(str(d.get("secret") or ""))
    algo = str(d.get("algo") or "SHA1").upper().replace("-", "")
    if algo not in ALGOS:
        raise ValueError("算法只支持 SHA1、SHA256、SHA512")
    try:
        digits, period = int(d.get("digits") or 6), int(d.get("period") or 30)
    except (TypeError, ValueError):
        raise ValueError("位数或周期不是数字") from None
    if not 6 <= digits <= 8 or not 10 <= period <= 300:
        raise ValueError("位数应为 6–8，周期 10–300 秒")
    label = str(d.get("label") or "").strip()[:80]
    issuer = str(d.get("issuer") or "").strip()[:80]
    if not label and not issuer:
        raise ValueError("请填写名称（账号或网站）")
    return {"label": label, "issuer": issuer, "secret": secret, "algo": algo, "digits": digits, "period": period}


def totp_view(item, now):
    rem = item["period"] - now % item["period"]
    return {"id": item["id"], "label": item["label"], "issuer": item["issuer"], "digits": item["digits"],
            "period": item["period"], "algo": item["algo"], "code": totp(item, now),
            "next": totp(item, now + item["period"]), "remaining": rem}


def otpauth_uri(item):
    label = quote(f"{item['issuer']}:{item['label']}" if item["issuer"] else item["label"], safe=":")
    q = f"secret={item['secret']}&algorithm={item['algo']}&digits={item['digits']}&period={item['period']}"
    return f"otpauth://totp/{label}?{q}" + (f"&issuer={quote(item['issuer'], safe='')}" if item["issuer"] else "")


def clean_fields(body, partial):
    out = {}
    for key in ("title", "text"):
        if key in body:
            if not isinstance(body[key], str) or len(body[key]) > MAX_NOTE:
                raise ValueError(key)
            out[key] = body[key]
    if "color" in body:
        if body["color"] not in COLORS:
            raise ValueError("color")
        out["color"] = body["color"]
    if "pinned" in body:
        out["pinned"] = bool(body["pinned"])
    if not partial:
        out = {"title": "", "text": "", "color": "default", "pinned": False, **out}
    return out


class Handler(BaseHTTPRequestHandler):
    server_version = "hub"
    timeout = 30            # 防止慢速连接长期占用线程

    def log_message(self, fmt, *args):
        pass

    def send(self, code, body, ctype="application/json; charset=utf-8"):
        if not isinstance(body, bytes):
            body = json.dumps(body, ensure_ascii=False).encode()
        self.send_response(code)
        if code != 204:          # 204 不能带正文相关的头
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "SAMEORIGIN")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def static(self, name):
        with open(os.path.join(STATIC, name), "rb") as f:
            data = f.read()
        ctype = {"html": "text/html", "css": "text/css", "js": "text/javascript"}[name.rsplit(".", 1)[1]]
        self.send(200, data, ctype + "; charset=utf-8")

    def write_allowed(self):
        # 网站无法跨站写入：必须带自定义头（会触发 CORS 预检，而本服务不响应预检），且 Origin 同源
        if self.headers.get("X-Hub") != "1":
            return False
        origin = self.headers.get("Origin")
        return origin is None or urlsplit(origin).netloc == self.headers.get("Host")

    def body_json(self):
        raw = (self.headers.get("Content-Length") or "0").strip()
        if not raw.isdigit():
            raise ValueError("Content-Length 不合法")
        if int(raw) > MAX_BODY:
            raise ValueError("内容太长")
        data = json.loads(self.rfile.read(int(raw)) or b"{}")
        if not isinstance(data, dict):
            raise ValueError("请求体应为 JSON 对象")
        return data

    def do_GET(self):
        path = urlsplit(self.path).path
        if path == "/":
            self.send_response(302)
            self.send_header("Location", "/n/shared")
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        if path in ("/app.css", "/notes.js"):
            return self.static(path[1:])
        if m := re.fullmatch(rf"/n/{BOARD}", path):
            return self.static("notes.html") if board_ok(m[1]) else self.send(404, {"error": "没有这个记事板"})
        if m := re.fullmatch(rf"/api/meta/{BOARD}", path):
            if m[1] == SHARED_BOARD:
                return self.send(200, {"name": "共享", "note": "", "shared": True})
            i = instance(m[1])
            return self.send(200, {"name": i["name"], "note": i.get("note", "")}) if i else self.send(404, {})
        if m := re.fullmatch(rf"/api/totp/{BOARD}", path):
            if not board_ok(m[1]):
                return self.send(404, {"error": "没有这个记事板"})
            now = time.time()
            with LOCK:
                items = read_list(TOTP_DIR, m[1])
            return self.send(200, {"now": int(now * 1000), "items": [totp_view(x, int(now)) for x in items]})
        if m := re.fullmatch(rf"/api/totp/{BOARD}/([0-9a-f]{{12}})/secret", path):
            # 需带自定义头：别的网站即使能发请求也读不到（无 CORS）且会被预检拦下
            if not board_ok(m[1]) or not self.write_allowed():
                return self.send(403, {"error": "禁止访问"})
            with LOCK:
                x = next((x for x in read_list(TOTP_DIR, m[1]) if x["id"] == m[2]), None)
            return self.send(200, {"secret": x["secret"], "uri": otpauth_uri(x)}) if x else self.send(404, {})
        if m := re.fullmatch(rf"/api/notes/{BOARD}", path):
            if not board_ok(m[1]):
                return self.send(404, {"error": "没有这个记事板"})
            with LOCK:
                return self.send(200, read_notes(m[1]))
        self.send(404, {"error": "不存在"})

    def do_POST(self):
        if m := re.fullmatch(rf"/api/totp/{BOARD}", urlsplit(self.path).path):
            return self.totp_add(m[1])
        m = re.fullmatch(rf"/api/notes/{BOARD}", urlsplit(self.path).path)
        if not m or not board_ok(m[1]):
            return self.send(404, {"error": "不存在"})
        if not self.write_allowed():
            return self.send(403, {"error": "禁止访问"})
        try:
            note = clean_fields(self.body_json(), partial=False)
        except (ValueError, json.JSONDecodeError):
            return self.send(400, {"error": "请求格式不对"})
        now = int(time.time() * 1000)
        note.update(id=secrets.token_hex(6), created=now, updated=now)
        with LOCK:
            notes = read_notes(m[1])
            notes.append(note)
            write_notes(m[1], notes)
        self.send(201, note)

    def totp_add(self, board):
        if not board_ok(board):
            return self.send(404, {"error": "不存在"})
        if not self.write_allowed():
            return self.send(403, {"error": "禁止访问"})
        try:
            body = self.body_json()
            text = str(body.get("text") or "").strip()
            if text:      # 一行一个 otpauth:// 链接
                raw = [parse_otpauth(line) for line in text.splitlines() if line.strip()]
            else:
                raw = [body]
            items = [clean_totp(d) for d in raw]
        except (ValueError, json.JSONDecodeError) as e:
            return self.send(400, {"error": str(e)})
        now = int(time.time() * 1000)
        for x in items:
            x.update(id=secrets.token_hex(6), created=now)
        with LOCK:
            cur = read_list(TOTP_DIR, board)
            have = {(x["secret"], x["label"], x["issuer"]) for x in cur}
            new = [x for x in items if (x["secret"], x["label"], x["issuer"]) not in have]
            write_list(TOTP_DIR, board, cur + new, 0o600)
        self.send(201, {"added": len(new), "skipped": len(items) - len(new)})

    def _one(self):
        m = re.fullmatch(rf"/api/(notes|totp)/{BOARD}/([0-9a-f]{{12}})", urlsplit(self.path).path)
        if not m or not board_ok(m[2]):
            self.send(404, {"error": "不存在"})
            return None
        if not self.write_allowed():
            self.send(403, {"error": "禁止访问"})
            return None
        return m[2], m[3], m[1]

    def do_PATCH(self):
        if not (r := self._one()):
            return
        if r[2] == "totp":
            try:
                body = self.body_json()
            except (ValueError, json.JSONDecodeError):
                return self.send(400, {"error": "请求格式不对"})
            with LOCK:
                items = read_list(TOTP_DIR, r[0])
                x = next((x for x in items if x["id"] == r[1]), None)
                if not x:
                    return self.send(404, {"error": "不存在"})
                for k in ("label", "issuer"):
                    if k in body:
                        x[k] = str(body[k] or "").strip()[:80]
                if not x["label"] and not x["issuer"]:
                    return self.send(400, {"error": "请填写名称（账号或网站）"})
                write_list(TOTP_DIR, r[0], items, 0o600)
            return self.send(200, {"id": x["id"], "label": x["label"], "issuer": x["issuer"]})
        try:
            fields = clean_fields(self.body_json(), partial=True)
        except (ValueError, json.JSONDecodeError):
            return self.send(400, {"error": "请求格式不对"})
        with LOCK:
            notes = read_notes(r[0])
            for n in notes:
                if n["id"] == r[1]:
                    n.update(fields, updated=int(time.time() * 1000))
                    write_notes(r[0], notes)
                    return self.send(200, n)
        self.send(404, {"error": "没有这条记事"})

    def do_DELETE(self):
        if not (r := self._one()):
            return
        if r[2] == "totp":
            with LOCK:
                items = read_list(TOTP_DIR, r[0])
                kept = [x for x in items if x["id"] != r[1]]
                if len(kept) == len(items):
                    return self.send(404, {"error": "不存在"})
                write_list(TOTP_DIR, r[0], kept, 0o600)
            return self.send(204, b"")
        with LOCK:
            notes = read_notes(r[0])
            kept = [n for n in notes if n["id"] != r[1]]
            if len(kept) == len(notes):
                return self.send(404, {"error": "没有这条记事"})
            write_notes(r[0], kept)
        self.send(204, b"")


if __name__ == "__main__":
    os.makedirs(NOTES_DIR, exist_ok=True)
    os.makedirs(TOTP_DIR, exist_ok=True)
    print("hub listening on :8080", flush=True)
    ThreadingHTTPServer(("0.0.0.0", 8080), Handler).serve_forever()
