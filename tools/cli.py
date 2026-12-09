#!/usr/bin/env python3
"""AliasDock 命令行。日常用网页面板即可；批量/脚本化时在 compose.yaml 所在目录执行：

  docker compose exec manager aliasdock <命令>

代理池
  proxies                               列出代理（含绑定的浏览器）
  add [代理/链接...] [-b] [-y]          导入代理：检测 → 去重 → 加入目录。不带参数时逐行粘贴，空行结束
                                        -b 同时为每个新代理新建一个浏览器并绑定；-y 不询问（不可用的跳过）
  import [-b] < 文件                    从标准输入导入（JSON 导出、订阅内容或逐行链接），需加 -T：
                                        docker compose exec -T manager aliasdock import -b < 文件
  check [代理...] [--fix]               检测代理；--fix 修正绑定浏览器与出口不一致的时区/语言
  link 代理                             输出含密钥的分享链接（用于迁移到其他客户端）
  rename -p 代理 新名字                 代理改名
  rmproxy 代理... [--force]             删除代理；--force 允许删除已绑定的（该浏览器将断网）

浏览器
  ls                                    列出浏览器（含绑定的代理、访问地址 /b/<id>/）
  new 名字 [代理|direct] [--share|--move] 新建浏览器；不写代理则不上网，direct 为直连（不走代理）
  bind 浏览器 代理|direct|none [--fix|--keep] [--share|--move]
                                        改绑。出口时区/语言与浏览器不一致时：--fix 修正（重启浏览器），
                                        --keep 保持不变。代理已被其他浏览器使用时：--share 共用（同一出口 IP，
                                        网站可能关联这些浏览器），--move 从那些浏览器解绑后改绑过来
  rename 浏览器 新名字 · note 浏览器 [备注] · rm 浏览器... [--purge]
  stop 浏览器... / start 浏览器...       停止（保持停止，直到 start）/ 启动

共享书签（所有浏览器书签栏上的只读文件夹，修改后几秒内生效，无需重启）
  bookmarks                             列出
  bookmark-add 网址 [名字] [--folder 子文件夹]
  bookmark-rm 序号|网址...

其他
  apply                                 重新生成配置并应用
  passwd                                重置面板密码（忘记密码时用）
（名字处也可以写 id；含空格的名字请加引号）
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import core  # noqa: E402
from core import links  # noqa: E402

TTY = sys.stdout.isatty()
def c(code, s): return f"\033[{code}m{s}\033[0m" if TTY else s
def green(s): return c("32", s)
def red(s): return c("31", s)
def yellow(s): return c("33", s)
def dim(s): return c("2", s)
def bold(s): return c("1", s)


def ask(prompt, default=None):
    try:
        v = input(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
    except EOFError:
        print()
        sys.exit(130)
    return v or (default or "")


def yes_no(prompt, default=True):
    return ask(f"{prompt} ({'Y/n' if default else 'y/N'})", "y" if default else "n").lower().startswith("y")


def describe(r):
    if not r:
        return dim("未检测")
    if not r["ok"]:
        return red(f"✗ {r['error']}")
    where = ", ".join(x for x in (r.get("city"), r.get("region"), r.get("country")) if x)
    return " · ".join(p for p in (green("✓"), f"{r.get('latency_ms', '?')} ms", bold(r.get("ip") or "?"), where,
                                  f"时区 {r.get('timezone') or '?'}") if p)


def progress(i, n):
    if n > 1 and TTY:
        print(f"\r  {i}/{n}", end="\n" if i == n else "", flush=True)


def flags(args, *names):
    return [a for a in args if a not in names], {n: n in args for n in names}


def pick(items, refs, kind):
    out, missing = [], []
    for r in refs:
        x = core.find(items, r)
        (out.append(x) if x else missing.append(r))
    if missing:
        sys.exit(red(f"没有这些{kind}: {' '.join(missing)}"))
    return out


def target_of(st, ref):
    """代理名 / direct / none / -。恰好有代理叫 direct 或 none 时以代理为准，“-”始终表示不绑定。"""
    if ref in (None, "-"):
        return None
    p = core.find(st.proxies, ref)
    if p:
        return p.id
    if ref.lower() == "none":
        return None
    if ref.lower() == "direct":
        return core.DIRECT
    return pick(st.proxies, [ref], "代理")[0].id


def apply_now():
    core.apply(print)


# ================================================================ 代理
def cmd_add(args, stdin=False):
    args, f = flags(args, "-b", "-y", "-")
    yes = f["-y"] or stdin
    text = ""
    if stdin:
        text = sys.stdin.read()
    elif args:
        text = "\n".join(args)
    elif sys.stdin.isatty():
        print(bold("粘贴代理，每行一个，空行结束。") + dim("支持分享链接（vless/vmess/trojan/ss/hy2/tuic/anytls）、"
                                                    "订阅内容、socks5h://… http(s)://… 主机:端口:用户:密码"))
        lines = []
        while True:
            try:
                v = input("> ").strip()
            except EOFError:
                break
            if not v:
                break
            lines.append(v)
        text = "\n".join(lines)
    else:
        sys.exit("请把代理作为参数传入，或用 aliasdock import < 文件")
    cands, errs = core.parse_text(text)
    for e in errs:
        print(red(f"✗ {e}"))
    with core.locked():
        st = core.load_state()
    core.plan(st, cands)
    for x in cands:
        if x["action"] in ("same", "dup", "inactive"):
            print(dim(f"跳过 {links.display(x['spec'])['endpoint']}：{x['reason']}"))
    todo = [x for x in cands if x["action"] in ("new", "update")]
    if not todo:
        print("没有需要添加或更新的代理。")
        sys.exit(3)
    print(f"检测 {len(todo)} 个代理…")
    by_id = {p.id: p for p in st.proxies}
    results = core.check_many([(x["spec"], by_id[x["target"]].eff_dns() if x["target"] else None,
                                by_id[x["target"]].engine if x["target"] else "auto") for x in todo], progress)
    core.plan(st, cands)
    taken = {p.name.lower() for p in st.proxies}
    keep = []
    for x, r in zip(todo, results):
        d = links.display(x["spec"])
        print(f"{bold(d['endpoint'])} {d['label']} {d['who']}  {describe(r)}"
              + (yellow(f"  → 更新 {x['reason']}") if x["action"] == "update" else ""))
        if not r["ok"] and (yes or not yes_no("  不可用，仍然添加？", False)):
            continue
        if x["action"] == "new" and x["spec"]["type"] in ("socks5", "http") and not x["spec"].get("scheme"):
            print(red("  无法确定协议，请写明协议（如 socks5h://、http://）后重新添加"))
            continue
        x["check"] = r
        if x["action"] == "new":
            x["name"] = core.suggest_name(x.get("name"), r, taken)
            taken.add(x["name"].lower())
        keep.append(x)
    if not keep:
        print("没有添加任何代理。")
        sys.exit(3)
    with core.locked():
        st = core.load_state()
        btaken = {b.name.lower() for b in st.browsers}
        made = []
        for x in keep:
            ok = x["check"]["ok"]
            if x["action"] == "update":
                p = st.proxy(x["target"])
                if p:
                    p.spec, p.last_check = x["spec"], core.stamp(x["check"]) if ok else p.last_check
                continue
            if x["name"].lower() in {p.name.lower() for p in st.proxies}:
                x["name"] = core.suggest_name(x["name"], None, {p.name.lower() for p in st.proxies})
            p = core.ProxyItem(x["name"], x["spec"], x.get("note"), last_check=core.stamp(x["check"]) if ok else None)
            st.proxies.append(p)
            if f["-b"]:
                bname = core.suggest_name(p.name, None, btaken)
                btaken.add(bname.lower())
                st.browsers.append(core.Browser(bname, core.opts_from_check(x["check"]), p.note,
                                                proxy_id=p.id))
                made.append(bname)
        core.save_state(st)
    print(green(f"已加入/更新 {len(keep)} 个代理") + (green(f"，新建浏览器 {len(made)} 个") if made else ""))
    if made or any(x["action"] == "update" and st.users(x["target"]) for x in keep):
        apply_now()


def cmd_proxies(_):
    with core.locked():
        st = core.load_state()
    if not st.proxies:
        print("代理池为空，在面板里添加，或运行 aliasdock add")
        return
    for p in st.proxies:
        d, us = links.display(p.spec), st.users(p.id)
        eng, err = p.pick()
        via = dim("空闲") if not us else green(f"→ {us[0].name}") if len(us) == 1 else \
            yellow(f"→ {'、'.join(b.name for b in us)}（共用 {len(us)} 个）")
        print(f"{bold(f'{p.name:<16}')} {d['label']:<24} {d['endpoint']:<28} {eng:<8} "
              + via + "  " + describe(p.last_check)
              + (red(f"  {err}") if err else "") + (dim(f"  # {p.note}") if p.note else ""))


def cmd_check(args):
    args, f = flags(args, "--fix")
    with core.locked():
        st = core.load_state()
    todo = pick(st.proxies, args, "代理") if args else st.proxies
    if not todo:
        sys.exit("代理池为空")
    print(f"检测 {len(todo)} 个代理…")
    results = core.check_many([(p.spec, p.eff_dns(), p.engine) for p in todo], progress)
    bad, fixes = 0, {}
    for p, r in zip(todo, results):
        us = st.users(p.id)
        print(f"{bold(f'{p.name:<16}')} {describe(r)}" + (dim(f"  → {'、'.join(b.name for b in us)}") if us else ""))
        if not r["ok"]:
            bad += 1
            continue
        for b in us:
            if want := core.mismatch(b, r):
                o = b.effective()
                print(yellow(f"{'':<17}⚠ 浏览器 {b.name} 与出口不一致：" + "，".join(f"{k} {o[k]} → {v}" for k, v in want.items())))
                fixes[b.id] = want
    with core.locked():
        st = core.load_state()
        res = {p.id: r for p, r in zip(todo, results)}
        for p in st.proxies:
            if p.id in res:
                p.last_check = core.stamp(res[p.id])
        if f["--fix"]:
            for b in st.browsers:
                if b.id in fixes:
                    b.opts.update(fixes[b.id])
        core.save_state(st)
    print(f"\n可用 {len(todo) - bad} / {len(todo)}" + (red(f"，{bad} 个不可用") if bad else ""))
    if f["--fix"] and fixes:
        apply_now()
    sys.exit(1 if bad else 0)


def cmd_link(args):
    if len(args) != 1:
        sys.exit("用法: aliasdock link 代理")
    with core.locked():
        p = pick(core.load_state().proxies, args, "代理")[0]
    print(links.to_link({**p.spec, "name": p.name}))


def cmd_rmproxy(args):
    args, f = flags(args, "--force")
    if not args:
        sys.exit("用法: aliasdock rmproxy 代理... [--force]")
    with core.locked():
        st = core.load_state()
        gone = pick(st.proxies, args, "代理")
        busy = [(p, b) for p in gone for b in st.users(p.id)]
        if busy and not f["--force"]:
            sys.exit(red("这些代理正被浏览器使用（加 --force 删除，浏览器将断网）：")
                     + "，".join(f"{p.name}→{b.name}" for p, b in busy))
        for _, b in busy:
            b.proxy_id = None
        ids = {p.id for p in gone}
        st.proxies = [p for p in st.proxies if p.id not in ids]
        core.save_state(st)
    print(f"已删除代理: {' '.join(p.name for p in gone)}")
    if busy:
        apply_now()


# ================================================================ 浏览器
def cmd_ls(_):
    with core.locked():
        st = core.load_state()
    if not st.browsers:
        print("还没有浏览器，在面板里新建，或运行 aliasdock new / aliasdock add -b")
        return
    for b in st.browsers:
        o = b.effective()
        p = st.proxy(b.proxy_id) if b.proxy_id not in (None, core.DIRECT) else None
        via = p.name if p else yellow("直连") if b.proxy_id == core.DIRECT else red("未绑定（不上网）")
        mates = [x.name for x in st.users(b.proxy_id) if x.id != b.id] if p else []
        mm = core.mismatch(b, st.exit_check(b))
        print(f"{bold(f'{b.name:<16}')} {via:<16} {o['platform']}/{o['brand']:<8} "
              f"{'跟随窗口' if o['screen'] == 'auto' else o['screen']:<10} {o['tz']:<20} {o['lang']:<6} "
              + dim(f"/b/{b.id}/") + (red("  [已停止]") if b.stopped else "")
              + (yellow("  ⚠ 时区/语言与出口不一致") if mm else "")
              + (yellow(f"  ⚠ 与 {'、'.join(mates)} 共用出口") if mates else "") + (f"  {b.note}" if b.note else ""))


def cmd_new(args):
    args, f = flags(args, "--move", "--share")
    if not 1 <= len(args) <= 2:
        sys.exit("用法: aliasdock new 名字 [代理|direct] [--share|--move]")
    with core.locked():
        st = core.load_state()
        name = core.clean_name(args[0])
        err = core.validate_name(name, {b.name.lower() for b in st.browsers})
        if err:
            sys.exit(red(err))
        target = target_of(st, args[1] if len(args) > 1 else None)
        if target not in (None, core.DIRECT):
            others = st.users(target)
            if others and not (f["--move"] or f["--share"]):
                sys.exit(red(f"该代理正被 {'、'.join(o.name for o in others)} 使用；"
                             "加 --share 共用（同一出口 IP，网站可能关联这些浏览器），或 --move 从那里解绑后给新浏览器"))
    check = None
    if target == core.DIRECT:
        check = core.stamp(core.check_direct())
    elif target:
        p = st.proxy(target)
        check = p.last_check or core.stamp(core.check_spec(p.spec, p.eff_dns(), p.engine))
    print("出口：" + describe(check) if target else yellow("未绑定代理：该浏览器不能上网"))
    with core.locked():
        st2 = core.load_state()
        err = core.validate_name(name, {x.name.lower() for x in st2.browsers})   # 检测期间可能被抢先使用
        if err:
            sys.exit(red(err))
        if target not in (None, core.DIRECT) and not st2.proxy(target):
            sys.exit(red("该代理已被删除"))
        if target not in (None, core.DIRECT) and f["--move"]:
            for o in st2.users(target):
                o.proxy_id = None
                print(yellow(f"{o.name} 已解绑（不能上网）"))
        b = core.Browser(name, core.opts_from_check(check), proxy_id=target)
        st2.browsers.append(b)
        if target == core.DIRECT:
            st2.direct["last_check"] = check
        core.save_state(st2)
    print(green(f"已新建 {name}") + dim(f"  /b/{b.id}/  tz={b.effective()['tz']} lang={b.effective()['lang']}"))
    apply_now()


def cmd_bind(args):
    args, f = flags(args, "--fix", "--keep", "--move", "--share")
    if len(args) != 2:
        sys.exit("用法: aliasdock bind 浏览器 代理|direct|none [--fix|--keep] [--share|--move]")
    with core.locked():
        st = core.load_state()
    b = pick(st.browsers, args[:1], "浏览器")[0]
    target = target_of(st, args[1])
    check = None
    if target == core.DIRECT:
        check = core.stamp(core.check_direct())
    elif target:
        p = st.proxy(target)
        check = p.last_check or core.stamp(core.check_spec(p.spec, p.eff_dns(), p.engine))
    with core.locked():
        st = core.load_state()
        b = st.browser(b.id)
        if not b:
            sys.exit(red("该浏览器已被删除"))
        if target not in (None, core.DIRECT) and not st.proxy(target):
            sys.exit(red("该代理已被删除"))
        if target not in (None, core.DIRECT):
            others = [o for o in st.users(target) if o.id != b.id]
            if others and not (f["--move"] or f["--share"]):
                sys.exit(red(f"该代理正被 {'、'.join(o.name for o in others)} 使用；加 --share 共用"
                             "（同一出口 IP，网站可能关联这些浏览器），或 --move 从那里解绑后改绑过来"))
            if others and f["--share"]:
                print(yellow(f"⚠ 与 {'、'.join(o.name for o in others)} 共用同一出口 IP"))
            for o in others if f["--move"] else ():
                o.proxy_id = None
                print(yellow(f"{o.name} 已解绑（不能上网）"))
        mm = core.mismatch(b, check)
        if mm and not (f["--fix"] or f["--keep"]):
            o = b.effective()
            sys.exit(yellow("出口与浏览器不一致：" + "，".join(f"{k} {o[k]} → {v}" for k, v in mm.items())
                            + "\n加 --fix 一并修正（浏览器会重启），或 --keep 保持不变"))
        b.proxy_id = target
        if mm and f["--fix"]:
            b.opts.update(mm)
        if target == core.DIRECT:
            st.direct["last_check"] = check
        core.save_state(st)
    print(green(f"{b.name} → {args[1]}") + ("  " + describe(check) if check else ""))
    apply_now()


def cmd_rename(args):
    args, f = flags(args, "-p")
    if len(args) != 2:
        sys.exit("用法: aliasdock rename 浏览器 新名字 · aliasdock rename -p 代理 新名字")
    with core.locked():
        st = core.load_state()
        items = st.proxies if f["-p"] else st.browsers
        x = pick(items, args[:1], "代理" if f["-p"] else "浏览器")[0]
        name = core.clean_name(args[1])
        err = core.validate_name(name, {y.name.lower() for y in items if y is not x})
        if err:
            sys.exit(red(err))
        old, x.name = x.name, name
        core.save_state(st)
        core.write_instances(st)
    print(f"{old} → {name}（未重启任何容器）")


def cmd_note(args):
    if not args:
        sys.exit("用法: aliasdock note 浏览器 [备注]（不写备注则清除）")
    with core.locked():
        st = core.load_state()
        b = pick(st.browsers, args[:1], "浏览器")[0]
        b.note = core.clean_note(" ".join(args[1:]))
        core.save_state(st)
        core.write_instances(st)
    print(f"{b.name} 的备注：{b.note or '（已清除）'}")


def cmd_rm(args):
    args, f = flags(args, "--purge")
    if not args:
        sys.exit("用法: aliasdock rm 浏览器... [--purge]")
    with core.locked():
        st = core.load_state()
        gone = pick(st.browsers, args, "浏览器")
        ids = {b.id for b in gone}
        st.browsers = [b for b in st.browsers if b.id not in ids]
        core.save_state(st)
        core.write_instances(st)
    print(f"已删除浏览器: {' '.join(b.name for b in gone)}（绑定的代理留在目录中）"
          + ("，浏览器数据已清除" if f["--purge"] else "，浏览器数据卷保留，可从删除前的备份恢复"))
    core.apply(print, [b.key for b in gone] if f["--purge"] else ())


def cmd_power(action):
    def run(args):
        if not args:
            sys.exit(f"用法: aliasdock {action} 浏览器...")
        with core.locked():
            st = core.load_state()
            todo = pick(st.browsers, args, "浏览器")
            for b in todo:
                b.stopped = action == "stop"
            core.save_state(st)
            core.generate(st)
        services = [s for b in todo for s in core.node_services(b.key)]
        core.run(core.COMPOSE + (["stop", *services] if action == "stop" else ["up", "-d", *services]), print)
        print(f"已{'停止' if action == 'stop' else '启动'}: {' '.join(b.name for b in todo)}")
    return run


def cmd_apply(_):
    core.apply(print)


# ================================================================ 共享书签
def cmd_bookmarks(_):
    with core.locked():
        bm = core.load_state().bookmarks
    if not bm["items"]:
        print("没有共享书签。aliasdock bookmark-add 网址 [名字]")
        return
    print(bold(f"📁 {bm['folder']}"))
    for i, it in enumerate(bm["items"], 1):
        print(f"{i:>3}. " + (dim(f"{it['folder']}/") if it["folder"] else "") + f"{it['name']}  " + dim(it["url"]))


def _save_bookmarks(fn):
    with core.locked():
        st = core.load_state()
        data = fn(dict(st.bookmarks, items=list(st.bookmarks["items"])))
        bm, errs = core.clean_bookmarks(data)
        if errs:
            sys.exit(red("；".join(errs)))
        st.bookmarks = bm
        core.save_state(st)
    ok, failed = core.sync_bookmarks(st)
    print(green(f"已保存，同步到 {ok} 个浏览器") + (red(f"，{len(failed)} 个失败") if failed else ""))


def cmd_bookmark_add(args):
    folder = ""
    if "--folder" in args:
        i = args.index("--folder")
        if i + 1 >= len(args):
            sys.exit("--folder 后面要写子文件夹名")
        folder, args = args[i + 1], args[:i] + args[i + 2:]
    if not 1 <= len(args) <= 2:
        sys.exit("用法: aliasdock bookmark-add 网址 [名字] [--folder 子文件夹]")
    _save_bookmarks(lambda bm: dict(bm, items=bm["items"] + [
        {"url": args[0], "name": args[1] if len(args) > 1 else "", "folder": folder}]))


def cmd_bookmark_rm(args):
    if not args:
        sys.exit("用法: aliasdock bookmark-rm 序号|网址...")

    def fn(bm):
        items = bm["items"]
        drop, missing = set(), []
        for a in args:
            hit = ({int(a) - 1} & set(range(len(items))) if a.isdigit() else set()) \
                | {i for i, it in enumerate(items) if it["url"] == a}
            drop |= hit
            if not hit:
                missing.append(a)
        if missing:
            sys.exit(red(f"没有匹配的书签：{' '.join(missing)}（未做任何修改）"))
        return dict(bm, items=[it for i, it in enumerate(items) if i not in drop])
    _save_bookmarks(fn)


def cmd_passwd(_):
    import getpass
    if sys.stdin.isatty():
        pw = getpass.getpass("新面板密码（至少 8 位）: ")
        if pw != getpass.getpass("再输入一次: "):
            sys.exit(red("两次输入不一致"))
    else:
        pw = sys.stdin.readline().rstrip("\n")
    try:
        core.auth_set(pw)
    except ValueError as e:
        sys.exit(red(str(e)))
    print(green("面板密码已更新，已登录的面板需重新登录"))


COMMANDS = {"add": cmd_add, "import": lambda a: cmd_add(a, stdin=True),
            "proxies": cmd_proxies, "check": cmd_check, "link": cmd_link, "rmproxy": cmd_rmproxy,
            "ls": cmd_ls, "new": cmd_new, "bind": cmd_bind, "rename": cmd_rename, "note": cmd_note, "rm": cmd_rm,
            "bookmarks": cmd_bookmarks, "bookmark-add": cmd_bookmark_add, "bookmark-rm": cmd_bookmark_rm,
            "stop": cmd_power("stop"), "start": cmd_power("start"), "apply": cmd_apply, "passwd": cmd_passwd}

if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in COMMANDS:
        print(__doc__)
        sys.exit(2)
    try:
        COMMANDS[sys.argv[1]](sys.argv[2:])
    except KeyboardInterrupt:
        print("\n已取消。")
        sys.exit(130)
    except (RuntimeError, ValueError) as e:      # docker 命令失败、数据校验不通过等
        sys.exit(red(str(e)))
