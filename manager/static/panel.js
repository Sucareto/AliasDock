"use strict";
const $ = (s, el = document) => el.querySelector(s);
let state = { browsers: [], proxies: [], job: null, defaults: {} };
let view = (() => { try { return localStorage.getItem("aliasdock-view") || "b"; } catch { return "b"; } })();
let jobOpen = false;
// 记住用户关掉的任务条（按任务 id）
let dismissedJob = (() => { try { return localStorage.getItem("aliasdock-job-dismissed") || ""; } catch { return ""; } })();
function dismissJob(j) {
  jobOpen = false; dismissedJob = `${j.id}@${j.finished_at}`;
  try { localStorage.setItem("aliasdock-job-dismissed", dismissedJob); } catch { /* 无痕模式等 */ }
  renderJob();
}

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v == null || v === false) continue;
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else if (k === "value") e.value = v;
    else e.setAttribute(k, v === true ? "" : v);
  }
  for (const k of kids) if (k != null && k !== false) e.append(k);
  return e;
}

class ApiError extends Error {
  constructor(msg, status, data) { super(msg); this.status = status; this.data = data; }
}
async function api(method, url, body) {
  const res = await fetch(url, {
    method, headers: { "Content-Type": "application/json", "X-Hub": "1" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (res.status === 401) { location.reload(); throw new Error("未登录"); }
  const data = res.status === 204 ? {} : await res.json().catch(() => ({}));
  if (!res.ok) throw new ApiError(data.error || `HTTP ${res.status}`, res.status, data);
  return data;
}

function toast(msg, ms = 2800) {
  const t = el("div", { class: "toast" }, msg);
  document.body.append(t);
  setTimeout(() => t.remove(), ms);
}

async function copyText(text) {
  try { await navigator.clipboard.writeText(text); return true; } catch { /* 非安全上下文 */ }
  const ta = el("textarea", { style: "position:fixed;opacity:0" });
  ta.value = text; document.body.append(ta); ta.select();
  const ok = document.execCommand("copy"); ta.remove(); return ok;
}

function ago(sec) {
  if (!sec) return "";
  const d = Math.max(0, Date.now() / 1000 - sec);
  if (d < 60) return "刚刚";
  if (d < 3600) return `${Math.floor(d / 60)} 分钟前`;
  if (d < 86400) return `${Math.floor(d / 3600)} 小时前`;
  return `${Math.floor(d / 86400)} 天前`;
}

function where(r) { return [r.city, r.region, r.country].filter(Boolean).join(", "); }

function checkLine(r, compact) {
  if (!r) return el("span", { class: "muted" }, "未检测");
  if (!r.ok) return el("span", { class: "err" }, `✗ ${r.error}`);
  return el("span", {},
    el("span", { style: "color:var(--ok)" }, "✓ "), el("b", { class: "mono" }, r.ip || "?"),
    ` · ${where(r)} · ${r.latency_ms} ms`,
    !compact && r.org ? el("div", { class: "muted" }, r.org) : null,
    compact && r.timezone ? el("div", { class: "muted" }, `时区 ${r.timezone}`) : null);
}
const usersText = (p) => p.bound.map((b) => b.name).join("、");
function exitShort(r) {
  if (!r) return "未检测";
  if (!r.ok) return "✗ 不可用";
  return `${r.country || "?"} ${r.city || ""} · ${r.timezone || "?"}`;
}

const byId = (list, id) => list.find((x) => x.id === id);
const ENGINE_NAME = { "sing-box": "sing-box", xray: "Xray" };

// ---------------------------------------------------------------- 视图切换
function setView(v) {
  view = v;
  try { localStorage.setItem("aliasdock-view", v); } catch { /* 忽略 */ }
  $("#tab-b").classList.toggle("on", v === "b"); $("#tab-p").classList.toggle("on", v === "p");
  $("#view-b").hidden = v !== "b"; $("#view-p").hidden = v !== "p";
  render();
}
$("#tab-b").addEventListener("click", () => setView("b"));
$("#tab-p").addEventListener("click", () => setView("p"));

// ---------------------------------------------------------------- 浏览器卡片
const STATE_TXT = { running: "运行中", exited: "已退出", created: "已创建", restarting: "重启中", paused: "已暂停" };
function stateText(n) {
  if (n.stopped) return n.browser === "running" ? "停止中" : "已停止";
  if (n.browser !== "running" && n.browser !== "restarting") return `${STATE_TXT[n.browser] || n.browser}（应运行）`;
  return STATE_TXT[n.browser] || n.browser;
}

// 卡片和列表共用的小块
function proxyCell(n, compact) {
  if (n.proxy_id === "direct") return el("span", { class: "warn", title: "不走代理，网站看到本机出口 IP" }, "直连");
  if (!n.proxy) return el("span", { class: "bad", title: "浏览器无法访问任何网站" }, "未绑定（不能上网）");
  const p = n.proxy, mates = n.shared_with || [];
  return el("div", { class: "line" },
    el("b", {}, p.name),
    el("span", { class: "muted mono clip", title: `${p.label} · ${p.endpoint} · ${ENGINE_NAME[p.engine_eff] || ""}` }, compact ? p.endpoint : `${p.label} · ${p.endpoint}`),
    p.engine_err ? el("span", { class: "err" }, p.engine_err) : null,
    mates.length ? el("span", { class: "tag warn", title: `与 ${mates.map((m) => `“${m.name}”`).join("、")} 共用：出口 IP 相同，网站可能把这些账号关联起来` },
      `共用 ×${mates.length + 1}`) : null);
}
function exitCell(n) {
  const lc = n.check;
  const recheck = n.proxy_id ? el("button", { class: "mini", title: "重新检测出口", onclick: (ev) => checkBrowser(ev.currentTarget, n) }, "↻") : null;
  if (!n.proxy_id) return el("span", { class: "muted" }, "—");
  if (!lc) return el("div", { class: "line" }, el("span", { class: "muted" }, "未检测"), recheck);
  if (!lc.ok) return el("div", { class: "line" }, el("span", { class: "bad clip", title: lc.error }, `✗ ${lc.error}`), recheck);
  return el("div", { class: "line", title: `${lc.org || ""}\n检测于 ${ago(lc.checked_at)}` },
    el("span", { class: "mono" }, lc.ip || "?"),
    el("span", { class: "muted clip" }, `${[lc.city, lc.country].filter(Boolean).join(", ")} · ${lc.latency_ms} ms`), recheck);
}
function tzCell(n) {
  const e = n.effective, mism = Object.entries(n.mismatch || {});
  return el("div", { class: "line" }, el("span", {}, `${e.tz} · ${e.lang}`),
    mism.length ? el("span", { class: "tag bad", title: mism.map(([k, v]) => `${k}：${e[k]} → ${v}`).join("\n") }, "与出口不一致") : null,
    mism.length ? el("a", { href: "#", class: "small", title: "改成与出口一致（重启浏览器，登录状态保留）",
      onclick: (ev) => { ev.preventDefault(); act(n, "fix"); } }, "修正") : null);
}
const fpText = (e) => `${e.platform} · ${e.brand} · ${e.screen === "auto" ? "屏幕跟随窗口" : e.screen.replace("x", "×")}`;
const fpTitle = (e) => `${e.cores} 核 · seed ${e.seed}` + (e.screen === "auto" ? "\n网站看到的屏幕尺寸随查看窗口变化" : "");
const notesBtn = (n, cls = "btn") => el("a", { class: cls, href: `/n/${n.board}`, target: "_blank", rel: "noopener",
  title: "记事板：记事条数 · 两步验证码个数" }, `记事 ${n.notes}${n.totp ? ` · 🔑${n.totp}` : ""}`);

function card(n) {
  const running = n.browser === "running";
  const e = n.effective;
  const remark = el("div", { class: `remark${n.note ? "" : " empty"}`, title: "点击编辑备注",
    onclick: () => editInline(remark, n, "note", "browsers") }, n.note || "添加备注…");
  const title = el("span", { class: "title", title: "点击修改名字", onclick: () => editInline(title, n, "name", "browsers") }, n.name);
  const more = el("button", { class: "icon-btn", title: "更多", onclick: (ev) => { ev.stopPropagation(); browserMenu(more, n); } }, "⋯");
  return el("section", { class: "card", "data-id": n.id },
    el("h2", {},
      el("span", { class: `dot ${running ? "ok" : n.stopped ? "" : "bad"}`, title: stateText(n) }),
      title,
      running ? null : el("span", { class: `tag ${n.stopped ? "" : "bad"}` }, stateText(n)),
      el("span", { class: "sp" }), more),
    remark,
    el("dl", { class: "kv" },
      el("dt", {}, "代理"), el("dd", {}, proxyCell(n)),
      el("dt", {}, "出口"), el("dd", {}, exitCell(n)),
      el("dt", {}, "时区"), el("dd", {}, tzCell(n)),
      el("dt", {}, "指纹"), el("dd", { title: fpTitle(e) }, fpText(e))),
    el("div", { class: "actions" },
      el("a", { class: "btn primary", href: n.url, target: `aliasdock-${n.id}`, rel: "noopener" }, "打开"),
      notesBtn(n),
      el("button", { class: "btn", onclick: () => openBindForBrowser(n) }, "换代理"),
      el("button", { class: "btn", onclick: () => openEditBrowser(n) }, "编辑")));
}

// 浏览器列表视图
function browserRow(n) {
  const running = n.browser === "running";
  const e = n.effective;
  const title = el("span", { class: "title", title: "点击修改名字", onclick: () => editInline(title, n, "name", "browsers") }, n.name);
  const remark = el("div", { class: `remark${n.note ? "" : " empty"}`, style: "font-size:12px", title: "点击编辑备注",
    onclick: () => editInline(remark, n, "note", "browsers") }, n.note || "添加备注…");
  const more = el("button", { class: "icon-btn", title: "更多", onclick: (ev) => { ev.stopPropagation(); browserMenu(more, n); } }, "⋯");
  return el("tr", { "data-id": n.id },
    el("td", { style: "white-space:nowrap" }, el("span", { class: `dot ${running ? "ok" : n.stopped ? "" : "bad"}` }), stateText(n)),
    el("td", {}, title, remark),
    el("td", { style: "max-width:260px" }, proxyCell(n, true)),
    el("td", { class: "nw" }, exitCell(n)),
    el("td", {}, tzCell(n)),
    el("td", { class: "c-md", title: fpTitle(e) }, fpText(e)),
    el("td", { style: "white-space:nowrap" },
      el("a", { class: "btn primary", href: n.url, target: `aliasdock-${n.id}`, rel: "noopener" }, "打开"), " ",
      el("span", { class: "c-md" }, notesBtn(n), " "),
      el("button", { class: "btn", onclick: () => openBindForBrowser(n) }, "换代理"), " ",
      el("button", { class: "btn", onclick: () => openEditBrowser(n) }, "编辑"), more));
}

const BFILTER = {
  all: () => true,
  running: (n) => n.browser === "running", stopped: (n) => n.stopped,
  problem: (n) => (!n.stopped && n.browser !== "running") || !n.proxy_id || (n.check && !n.check.ok),
  mismatch: (n) => Object.keys(n.mismatch || {}).length > 0,
  shared: (n) => (n.shared_with || []).length > 0,
  direct: (n) => n.proxy_id === "direct", unbound: (n) => !n.proxy_id,
};
const BSORT = {
  added: () => 0,
  name: (a, b) => a.name.localeCompare(b.name, "zh"),
  region: (a, b) => [a, b].map((n) => n.check?.ok ? [n.check.country, n.check.region, n.check.city].join("|") : "~")
    .reduce((x, y) => x.localeCompare(y)),
  proxy: (a, b) => [a, b].map((n) => n.proxy?.name ?? (n.proxy_id === "direct" ? "~0" : "~1")).reduce((x, y) => x.localeCompare(y, "zh")),
  state: (a, b) => [a, b].map((n) => n.browser === "running" ? 0 : n.stopped ? 2 : 1).reduce((x, y) => x - y),
};
const narrow = matchMedia("(max-width: 760px)");
narrow.addEventListener("change", () => render());
let bLayout = (() => { try { return localStorage.getItem("aliasdock-b-layout") || "cards"; } catch { return "cards"; } })();
function setLayout(v) {
  bLayout = v;
  try { localStorage.setItem("aliasdock-b-layout", v); } catch { /* 忽略 */ }
  render();
}
$("#b-cards").addEventListener("click", () => setLayout("cards"));
$("#b-list").addEventListener("click", () => setLayout("list"));

// ---------------------------------------------------------------- 代理列表
const selected = new Set();      // 代理列表中勾选的 id
const checking = () => new Set(state.checks?.running || []);

function proxyRow(p, busy) {
  const title = el("span", { class: "title", title: "点击修改名字", onclick: () => editInline(title, p, "name", "proxies") }, p.name);
  const remark = el("div", { class: `remark${p.note ? "" : " empty"}`, style: "font-size:12px", title: "点击编辑备注",
    onclick: () => editInline(remark, p, "note", "proxies") }, p.note || "添加备注…");
  const more = el("button", { class: "icon-btn", title: "更多", onclick: (ev) => { ev.stopPropagation(); proxyMenu(more, p); } }, "⋯");
  const cb = el("input", { type: "checkbox", onchange: () => { cb.checked ? selected.add(p.id) : selected.delete(p.id); renderSel(); } });
  cb.checked = selected.has(p.id);
  const r = p.last_check;
  let status;
  if (busy) status = el("span", { class: "muted", style: "display:inline-flex;gap:6px;align-items:center" }, el("span", { class: "spin" }), "检测中");
  else if (!r) status = el("span", { class: "muted" }, "未检测");
  else if (r.ok) status = el("span", { style: "color:var(--ok);white-space:nowrap" }, `✓ ${r.latency_ms} ms`);
  else status = el("span", { class: "err", title: r.error }, `✗ ${r.error.length > 40 ? r.error.slice(0, 38) + "…" : r.error}`);
  const ok = r?.ok;
  const mism = p.bound.some((x) => Object.keys(byId(state.browsers, x.id)?.mismatch || {}).length);
  const link = (x) => el("a", { href: "#", onclick: (ev) => { ev.preventDefault(); setView("b"); scrollToCard(x.id); } }, x.name);
  const users = p.bound.flatMap((x, i) => i ? ["、", link(x)] : [link(x)]);
  return el("tr", { class: selected.has(p.id) ? "sel" : null },
    el("td", {}, cb),
    el("td", {}, title, remark),
    el("td", { class: "c-sm" }, el("div", { class: "mono" }, p.label), el("div", { class: "mono muted" }, p.endpoint + (p.who ? ` · ${p.who}` : ""))),
    el("td", { class: "c-lg" }, p.engine_err ? el("span", { class: "err" }, p.engine_err)
      : el("div", {}, ENGINE_NAME[p.engine_eff] + (p.engine === "auto" ? "（自动）" : "")),
      el("div", { class: "muted" }, p.dns_eff === "tunnel" ? "隧道 DoH" : "远端解析")),
    el("td", {}, el("div", { class: "line", style: "flex-wrap:nowrap" }, status,
      el("button", { class: "mini", disabled: busy, title: "检测这个代理", onclick: () => startChecks([p.id]) }, "↻")),
      r && !busy ? el("div", { class: "muted", style: "font-size:12px" }, ago(r.checked_at)) : null),
    el("td", { class: "c-sm" }, ok ? el("div", { class: "mono" }, r.ip || "?") : el("span", { class: "muted" }, "—"),
      ok && r.org ? el("div", { class: "muted", style: "font-size:12px;max-width:180px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap", title: r.org }, r.org) : null),
    el("td", {}, ok ? el("div", {}, [r.country, r.region, r.city].filter(Boolean).join(" · ")) : el("span", { class: "muted" }, "—"),
      ok && r.timezone ? el("div", { class: "muted", style: "font-size:12px" }, r.timezone) : null),
    el("td", {}, p.bound.length
      ? el("div", {}, ...users,
        p.bound.length > 1 ? el("div", { class: "tag warn", style: "display:block;width:fit-content;margin-top:3px", title: "多个浏览器同一出口 IP，网站可能关联这些账号" }, `⚠ ${p.bound.length} 个浏览器共用`) : null,
        mism ? el("div", { class: "err", style: "font-size:12px" }, "⚠ 时区与出口不一致") : null)
      : el("span", { class: "muted" }, "空闲")),
    el("td", { style: "white-space:nowrap" },
      el("button", { class: "btn", onclick: () => openBindForProxy(p) }, "绑定"), " ",
      el("button", { class: "btn", onclick: () => openEditProxy(p) }, "编辑"), more));
}

// 代理列表的筛选 / 排序
const PFILTER = {
  all: () => true,
  ok: (p) => p.last_check?.ok, bad: (p) => p.last_check && !p.last_check.ok, unchecked: (p) => !p.last_check,
  idle: (p) => !p.bound.length, bound: (p) => p.bound.length > 0, shared: (p) => p.bound.length > 1,
};
const PSORT = {
  added: () => 0,
  name: (a, b) => a.name.localeCompare(b.name, "zh"),
  region: (a, b) => [a, b].map((p) => p.last_check?.ok ? [p.last_check.country, p.last_check.region, p.last_check.city].join("|") : "~")
    .reduce((x, y) => x.localeCompare(y)),
  latency: (a, b) => (a.last_check?.ok ? a.last_check.latency_ms : 1e9) - (b.last_check?.ok ? b.last_check.latency_ms : 1e9),
  checked: (a, b) => (b.last_check?.checked_at || 0) - (a.last_check?.checked_at || 0),
};
let shownProxies = [];

function renderSel() {
  for (const id of [...selected]) if (!byId(state.proxies, id)) selected.delete(id);
  const n = selected.size;
  $("#p-selinfo").textContent = n ? `已选 ${n} 个` : "";
  $("#p-check-sel").textContent = n ? `检测选中 (${n})` : "检测全部";
  $("#p-del-sel").hidden = !n; $("#p-clear").hidden = !n;
  const all = $("#p-all");
  const shownSel = shownProxies.filter((p) => selected.has(p.id)).length;
  all.checked = shownProxies.length > 0 && shownSel === shownProxies.length;
  all.indeterminate = shownSel > 0 && shownSel < shownProxies.length;
  for (const tr of $("#plist").children) tr.classList.toggle("sel", tr.querySelector("input[type=checkbox]")?.checked);
}

function renderChecks() {
  const c = state.checks || {};
  const box = $("#p-progress");
  if (!c.total) { box.replaceChildren(); return; }
  const running = c.running.length > 0;
  box.replaceChildren(...[running ? el("span", { class: "spin" }) : el("span", {}, c.bad ? "⚠" : "✓"),
    el("span", {}, running ? `检测中 ${c.done}/${c.total}` : `检测完成 ${c.total} 个`),
    c.bad ? el("span", { class: "err" }, `${c.bad} 个不可用`) : null,
    running ? el("progress", { max: c.total, value: c.done }) : null].filter(Boolean));
}

async function startChecks(ids, direct) {
  try {
    const r = await api("POST", "/api/m/check", ids ? { ids, direct: !!direct } : {});
    state.checks = r.checks;
    if (!r.queued) toast("这些代理已在检测中");
    render(); renderChecks();
  } catch (e) { toast(`检测失败：${e.message}`); }
}

function scrollToCard(id) {
  setTimeout(() => {
    const c = document.querySelector(`.card[data-id="${id}"], #blist tr[data-id="${id}"]`);
    if (c) { c.scrollIntoView({ behavior: "smooth", block: "center" }); c.animate([{ outline: "2px solid var(--accent)" }, { outline: "2px solid transparent" }], 1600); }
  }, 50);
}

function render() {
  const q = $("#q").value.trim().toLowerCase();
  const match = (...xs) => !q || xs.join(" ").toLowerCase().includes(q);
  if (view === "b") {
    const f = BFILTER[$("#b-filter").value] || BFILTER.all;
    const list = state.browsers.filter((n) => f(n) && match(n.name, n.note, n.proxy?.name, n.proxy?.endpoint, n.effective.tz,
      n.check?.ip, n.check?.city, n.check?.country, n.proxy_id === "direct" ? "直连 direct" : ""));
    list.sort(BSORT[$("#b-sort").value] || BSORT.added);
    const asList = bLayout === "list" && !narrow.matches;
    $("#b-cards").classList.toggle("on", !asList); $("#b-list").classList.toggle("on", asList);
    $("#grid").hidden = asList; $("#blist-wrap").hidden = !asList || !list.length;
    $("#grid").replaceChildren(...(asList ? [] : list.map(card)));
    $("#blist").replaceChildren(...(asList ? list.map(browserRow) : []));
    $("#empty-b").hidden = state.browsers.length > 0;
    $("#b-none").hidden = !state.browsers.length || list.length > 0;
  } else {
    const f = PFILTER[$("#p-filter").value] || PFILTER.all;
    const list = state.proxies.filter((p) => f(p) && match(p.name, p.note, p.label, p.endpoint, p.who, usersText(p),
      p.last_check?.ip, p.last_check?.city, p.last_check?.region, p.last_check?.country, p.last_check?.org,
      p.last_check?.timezone, p.bound.length ? "" : "空闲"));
    list.sort(PSORT[$("#p-sort").value] || PSORT.added);
    shownProxies = list;
    const busy = checking();
    $("#plist").replaceChildren(...list.map((p) => proxyRow(p, busy.has(p.id))));
    $("#empty-p").hidden = state.proxies.length > 0;
    $("#p-none").hidden = !state.proxies.length || list.length > 0;
    renderSel(); renderChecks();
  }
  const B = state.browsers, P = state.proxies;
  const up = B.filter((n) => n.browser === "running").length;
  const off = B.filter((n) => n.stopped).length;
  const idle = P.filter((p) => !p.bound.length).length;
  const shared = P.filter((p) => p.bound.length > 1).length;
  const bad = P.filter((p) => p.last_check && !p.last_check.ok).length;
  $("#summary").textContent = `${B.length} 个浏览器 · ${up} 个运行中` + (off ? ` · ${off} 个已停止` : "")
    + ` ｜ ${P.length} 个代理 · ${idle} 个空闲` + (shared ? ` · ${shared} 个被多个浏览器共用` : "")
    + (bad ? ` · ${bad} 个上次检测不可用` : "")
    + (state.hub !== "running" && B.length ? " · ⚠ 记事板服务未运行" : "");
  $("#tab-b").textContent = `浏览器 (${B.length})`; $("#tab-p").textContent = `代理 (${P.length})`;
  $("#shared .cnt").textContent = state.shared_notes || "";
  $("#bm .cnt").textContent = state.bookmarks || "";
  $("#no-image").hidden = state.image !== false || !!state.job?.running;
}

function renderJob() {
  const j = state.job;
  const box = $("#job");
  if (!j || (!j.running && !j.finished_at)) { box.replaceChildren(); return; }
  const recent = j.running || (Date.now() / 1000 - j.finished_at < 600);
  if (!recent && !jobOpen) { box.replaceChildren(); return; }
  // 已关闭的；或启停这类小操作成功后（只弹提示，不留日志条）
  if (!j.running && !jobOpen && (dismissedJob === `${j.id}@${j.finished_at}` || (j.quiet && j.ok))) {
    box.replaceChildren(); return;
  }
  const status = j.running ? el("span", { class: "spin" }) : el("span", {}, j.ok ? "✓" : "✗");
  const bar = el("div", { class: "jobbar" }, status,
    el("span", {}, j.running ? `正在${j.title}…` : `${j.title}：${j.ok ? "完成" : "失败"}`),
    j.queued ? el("span", { class: "muted" }, `（还有 ${j.queued} 个排队）`) : null,
    el("span", { class: "sp", style: "flex:1" }),
    el("button", { class: "btn", onclick: () => { jobOpen = !jobOpen; renderJob(); } }, jobOpen ? "收起日志" : "查看日志"),
    !j.running ? el("button", { class: "icon-btn", title: "关闭", onclick: () => dismissJob(j) }, "✕") : null);
  const kids = [bar];
  if (jobOpen || (!j.running && !j.ok)) {
    const log = el("div", { class: "joblog" }, j.log.join("\n") || "…");
    kids.push(log);
    setTimeout(() => { log.scrollTop = log.scrollHeight; });
  }
  box.replaceChildren(...kids);
}

async function load() {
  try {
    const data = await api("GET", "/api/m/state");
    const wasRunning = state.job?.running;
    state = data;
    if (!document.querySelector(".inline-edit") && !document.querySelector(".menu")) render();
    else renderChecks();
    renderJob();
    if (wasRunning && !state.job.running) toast(state.job.ok ? `${state.job.title}：完成` : `${state.job.title}：失败，详见日志`);
  } catch (e) { $("#summary").textContent = `⚠ ${e.message}`; }
}

// ---------------------------------------------------------------- 名字 / 备注就地编辑
const FIELD = {
  note: { empty: "添加备注…", max: "200", ph: "用途、账号、到期时间…", ok: "备注已保存" },
  name: { empty: "", max: "40", ph: "名字", ok: "名字已修改" },
};
function editInline(box, n, field, kind) {
  if (box.querySelector("input")) return;
  const f = FIELD[field];
  const input = el("input", { class: "inline-edit", value: n[field], maxlength: f.max, placeholder: f.ph });
  let done = false;
  const save = async (keep) => {
    if (done) return; done = true;
    const value = input.value.trim();
    const shown = keep && (value || field === "note") ? value : n[field];
    box.replaceChildren(shown || f.empty);
    if (field === "note") box.classList.toggle("empty", !shown);
    if (keep && value !== n[field] && (value || field === "note")) {
      try { await api("PATCH", `/api/m/${kind}/${n.id}`, { [field]: value }); toast(f.ok); }
      catch (e) { box.replaceChildren(n[field] || f.empty); toast(`保存失败：${e.message}`); }
    }
    load();
  };
  input.addEventListener("keydown", (ev) => {
    if (ev.key === "Enter") save(true);
    if (ev.key === "Escape") save(false);
  });
  input.addEventListener("blur", () => save(true));
  input.addEventListener("click", (ev) => ev.stopPropagation());
  box.replaceChildren(input);
  box.classList.remove("empty");
  input.focus();
  input.select();
}

// ---------------------------------------------------------------- 菜单
let openMenu = null;
function closeMenu() { openMenu?.remove(); openMenu = null; }
document.addEventListener("click", closeMenu);
function showMenu(anchor, ...items) {
  closeMenu();
  const m = el("div", { class: "menu", onclick: (ev) => ev.stopPropagation() }, ...items);
  document.body.append(m);
  const r = anchor.getBoundingClientRect();
  m.style.left = `${Math.min(scrollX + r.left, scrollX + innerWidth - 190)}px`;
  m.style.top = `${scrollY + r.bottom + 4}px`;
  openMenu = m;
}
const item = (label, fn, cls, title) => el("button", { class: cls, title, onclick: () => { closeMenu(); fn(); } }, label);

function browserMenu(anchor, n) {
  showMenu(anchor,
    n.stopped ? null : item("重启浏览器", () => act(n, "restart")),
    n.stopped ? item("启动", () => act(n, "start"))
      : item("停止", () => act(n, "stop"), null, "保存数据后停止，释放内存；保持停止直到手动启动"),
    n.proxy_id ? item("检测出口", () => checkBrowser(null, n)) : null,
    item(`记事板（${n.notes}）`, () => window.open(`/n/${n.board}`, "_blank", "noopener")),
    item("删除…", () => openDelete(n), "danger"));
}

function proxyMenu(anchor, p) {
  showMenu(anchor,
    item("复制分享链接", () => copyLink(p)),
    item("用它新建浏览器…", () => openNew(p.id)),
    ...p.bound.map((b) => item(`从 ${b.name} 解绑`, () => unbind(b))),
    item("删除…", () => deleteProxy(p), "danger"));
}

async function act(n, action) {
  try {
    const r = await api("POST", `/api/m/browsers/${n.id}/${action}`);
    if (action === "fix") toast(Object.keys(r.changed || {}).length ? "已修正，正在重启该浏览器…" : "无需修正");
    if (action === "stop") toast(`正在停止 ${n.name}（先保存数据，最多 30 秒）`);
    if (action === "start") toast(`正在启动 ${n.name}…`);
    load();
  } catch (e) { toast(`失败：${e.message}`); }
}

async function checkBrowser(btn, n) {
  if (btn) { btn.disabled = true; btn.replaceChildren(el("span", { class: "spin", style: "width:11px;height:11px;display:inline-block" })); }
  try { await api("POST", `/api/m/browsers/${n.id}/check`); } catch (e) { toast(`检测失败：${e.message}`); }
  load();
}
async function copyLink(p) {
  try {
    const r = await api("POST", `/api/m/proxies/${p.id}/link`);
    toast(await copyText(r.link) ? "已复制（含密钥，请妥善保管）" : "复制失败");
  } catch (e) { toast(e.message); }
}
async function unbind(b) {
  if (!confirm(`从浏览器“${b.name}”解绑？解绑后该浏览器将不能上网，直到绑定其他代理或改为直连。`)) return;
  try { await api("POST", `/api/m/browsers/${b.id}/bind`, { proxy: null }); toast("已解绑"); load(); }
  catch (e) { toast(e.message); }
}
async function deleteProxies(ids, label) {
  if (!confirm(`从目录中删除${label}？`)) return;
  for (const force of [false, true]) {
    try {
      const r = await api("POST", "/api/m/proxies/delete", { ids, force });
      for (const id of ids) selected.delete(id);
      toast(`已删除 ${r.deleted} 个代理` + (r.offline.length ? `，${r.offline.join("、")} 已断网` : ""), 4000);
      return load();
    } catch (e) {
      if (e.status !== 409) return toast(e.message);
      const names = (e.data?.confirm?.bound || []).map((b) => b.name).join("、");
      if (!confirm(`这些代理正被浏览器“${names}”使用。仍然删除？这些浏览器将断网，直到绑定其他代理。`)) return;
    }
  }
}
const deleteProxy = (p) => deleteProxies([p.id], `代理“${p.name}”`);

$("#p-check-sel").addEventListener("click", () => startChecks(selected.size ? [...selected] : null));
$("#p-del-sel").addEventListener("click", () => deleteProxies([...selected], `选中的 ${selected.size} 个代理`));
$("#p-clear").addEventListener("click", () => { selected.clear(); render(); });
$("#p-all").addEventListener("change", (ev) => {
  for (const p of shownProxies) ev.target.checked ? selected.add(p.id) : selected.delete(p.id);
  render();
});
for (const id of ["#p-filter", "#p-sort", "#b-filter", "#b-sort"]) {
  const k = `aliasdock-${id.slice(1)}`;
  try { $(id).value = localStorage.getItem(k) || $(id).value; } catch { /* 忽略 */ }
  $(id).addEventListener("change", () => { try { localStorage.setItem(k, $(id).value); } catch { /* 忽略 */ } render(); });
}

// ---------------------------------------------------------------- 添加代理
const dAdd = $("#dlg-add");
let batch = null;
function addReset() {
  batch = null;
  $("#add-step1").hidden = false; $("#add-step2").hidden = true;
  $("#add-back").hidden = true; $("#add-go").textContent = "检测"; $("#add-go").disabled = false;
  $("#add-msg").textContent = "";
}
$("#add").addEventListener("click", () => {
  addReset();
  $("#add-platform").value = state.defaults?.platform || "windows";
  $("#add-brand").value = state.defaults?.brand || "Chrome";
  dAdd.showModal();
  $("#add-text").focus();
});
$("#add-file").addEventListener("change", async (ev) => {
  const parts = [];
  for (const f of ev.target.files) parts.push(await f.text());
  const t = $("#add-text");
  if (parts.length === 1 && /^\s*[[{]/.test(parts[0])) t.value = parts[0];
  else t.value = [t.value.trim(), ...parts.map((p) => p.trim())].filter(Boolean).join("\n");
  ev.target.value = "";
});
$("#add-back").addEventListener("click", addReset);
$("#add-allb").addEventListener("change", (ev) => {
  for (const cb of $("#add-rows").querySelectorAll(".r-browser:not(:disabled)")) cb.checked = ev.target.checked;
  try { localStorage.setItem("aliasdock-add-browser", ev.target.checked ? "1" : "0"); } catch { /* 忽略 */ }
  updateCount();
});

const ACTION_TXT = { new: ["新增", "ok"], update: ["更新", "warn"], same: ["已存在", ""], dup: ["重复", ""], inactive: ["非 active", "warn"] };

$("#add-go").addEventListener("click", async () => {
  const go = $("#add-go");
  if (!batch) {             // 第一步：解析 + 去重 + 检测
    go.disabled = true; go.textContent = "检测中…";
    $("#add-msg").replaceChildren(el("span", { class: "spin", style: "display:inline-block;vertical-align:middle" }), " 正在检测可用性、出口与时区…");
    try {
      const r = await api("POST", "/api/m/preview", { text: $("#add-text").value });
      batch = r.batch;
      let wantB = false;
      try { wantB = localStorage.getItem("aliasdock-add-browser") === "1"; } catch { /* 忽略 */ }
      $("#add-allb").checked = wantB;
      $("#add-errors").replaceChildren(...r.errors.map((e) => el("div", { class: "err" }, `✗ ${e}`)));
      $("#add-rows").replaceChildren(...r.rows.map((x) => addRow(x, wantB)));
      $("#add-step1").hidden = true; $("#add-step2").hidden = false; $("#add-back").hidden = false;
      updateCount();
    } catch (e) {
      $("#add-msg").replaceChildren(el("span", { class: "err" }, e.message));
      go.textContent = "检测";
    }
    go.disabled = false;
    return;
  }
  const rows = [...$("#add-rows").querySelectorAll("tr")].filter((tr) => tr.querySelector(".r-pick")?.checked)
    .map((tr) => ({ i: +tr.dataset.i, name: tr.querySelector(".r-name")?.value || "", note: tr.querySelector(".r-note")?.value || "",
      browser: !!tr.querySelector(".r-browser")?.checked }));
  if (!rows.length) { $("#add-msg").textContent = "没有选中任何条目"; return; }
  go.disabled = true;
  try {
    const r = await api("POST", "/api/m/commit", { batch, rows, platform: $("#add-platform").value, brand: $("#add-brand").value });
    dAdd.close();
    $("#add-text").value = "";
    toast(`已加入 ${r.added.length} 个、更新 ${r.updated.length} 个代理` + (r.browsers.length ? `，正在新建 ${r.browsers.length} 个浏览器…` : ""), 3500);
    jobOpen = false;
    if (!r.browsers.length && view !== "p") setView("p");
    load();
  } catch (e) { $("#add-msg").replaceChildren(el("span", { class: "err" }, e.message)); go.disabled = false; }
});

function addRow(r, wantB) {
  const actionable = ["new", "update", "inactive"].includes(r.action);
  const ok = r.check?.ok;
  const isNew = r.action === "new" || r.action === "inactive";
  const cb = el("input", { type: "checkbox", class: "r-pick", disabled: !actionable,
    onchange: () => { tr.classList.toggle("off", !cb.checked); bcb.disabled = !cb.checked || !isNew; updateCount(); } });
  cb.checked = actionable && r.action !== "inactive" && ok;
  const bcb = el("input", { type: "checkbox", class: "r-browser", disabled: !cb.checked || !isNew, onchange: updateCount });
  bcb.checked = isNew && cb.checked && wantB;
  const [txt, cls] = ACTION_TXT[r.action] || [r.action, ""];
  const tr = el("tr", { "data-i": r.i, class: cb.checked ? "" : "off" },
    el("td", {}, cb),
    el("td", {},
      el("div", { class: "mono" }, r.endpoint),
      el("div", { class: "muted", style: "font-size:12px" }, `${r.label}${r.who ? " · " + r.who : ""} `,
        el("span", { class: `tag ${cls}` }, txt), r.engine_err ? null : el("span", { class: "muted" }, ` ${ENGINE_NAME[r.engine_eff]}`)),
      r.engine_err ? el("div", { class: "err", style: "font-size:12px" }, r.engine_err) : null,
      r.reason ? el("div", { class: "muted", style: "font-size:12px" }, r.reason + (r.bound && r.action === "update" ? `（绑定在 ${r.bound}，更新后其代理容器会重建）` : "")) : null),
    el("td", {}, actionable ? checkLine(r.check, true) : el("span", { class: "muted" }, "—"),
      actionable && !ok ? el("div", { class: "muted", style: "font-size:12px" }, "不可用，默认不添加；勾选可强制添加") : null),
    el("td", {}, isNew ? el("input", { class: "row-input r-name", value: r.name || "", maxlength: "40" })
      : r.target ? el("span", { class: "mono" }, r.target) : null),
    el("td", {}, isNew ? el("input", { class: "row-input r-note", value: r.note || "", maxlength: "200", placeholder: "备注" }) : null),
    el("td", { style: "text-align:center" }, isNew ? bcb : null));
  return tr;
}

function updateCount() {
  const rows = [...$("#add-rows").querySelectorAll("tr")];
  const n = rows.filter((tr) => tr.querySelector(".r-pick")?.checked).length;
  const nb = rows.filter((tr) => tr.querySelector(".r-pick")?.checked && tr.querySelector(".r-browser")?.checked).length;
  $("#add-go").textContent = n ? `加入 ${n} 个代理` + (nb ? `并新建 ${nb} 个浏览器` : "") : "加入";
  const skipped = rows.length - rows.filter((tr) => !tr.querySelector(".r-pick")?.disabled).length;
  $("#add-msg").textContent = skipped ? `${skipped} 条重复已自动跳过` : "";
}

// ---------------------------------------------------------------- 绑定（含出口地区变化确认）
const dBind = $("#dlg-bind");
let bindCtx = null;      // {mode: "browser"|"proxy", browser?, proxy?, sel, opts}

function proxyOptions(currentBrowserId) {
  const opts = [
    { value: "direct", title: "直连（不走代理）", sub: "从宿主机网络直接出去，网站看到本机出口 IP" + (state.direct?.last_check?.ok ? `：${exitShort(state.direct.last_check)}` : ""), warn: true },
    { value: "", title: "不使用代理（断网）", sub: "浏览器无法访问任何网站，数据和登录状态保留" },
  ];
  const others = (p) => p.bound.filter((b) => b.id !== currentBrowserId);
  const ps = [...state.proxies].sort((a, b) => (others(a).length - others(b).length) || a.name.localeCompare(b.name));
  for (const p of ps) {
    const mine = p.bound.some((b) => b.id === currentBrowserId), o = others(p);
    opts.push({ value: p.id, title: p.name, sub: `${p.label} · ${p.endpoint} · ${exitShort(p.last_check)}`,
      tag: mine ? "当前" : o.length ? `已被 ${o.map((b) => b.name).join("、")} 使用` : "空闲", tagWarn: !mine && o.length > 0,
      disabled: !!p.engine_err, err: p.engine_err,
      search: [p.name, p.note, p.label, p.endpoint, p.last_check?.country, p.last_check?.city].join(" ") });
  }
  return opts;
}

function renderBindList() {
  const q = $("#bind-q").value.trim().toLowerCase();
  const list = bindCtx.opts.filter((o) => !q || [o.title, o.sub, o.search].join(" ").toLowerCase().includes(q));
  $("#bind-list").replaceChildren(...list.map((o) => {
    const radio = el("input", { type: "radio", name: "bind-opt", disabled: o.disabled });
    radio.checked = bindCtx.sel === o.value;
    const row = el("label", { class: `opt${bindCtx.sel === o.value ? " sel" : ""}` }, radio,
      el("div", { class: "grow" },
        el("div", {}, el("b", { style: o.warn ? "color:var(--warn)" : null }, o.title), o.tag ? el("span", { class: `tag ${o.tag === "空闲" ? "ok" : o.tagWarn ? "warn" : ""}`, style: "margin-left:6px" }, o.tag) : null),
        el("div", { class: "muted", style: "font-size:12px" }, o.sub || ""),
        o.err ? el("div", { class: "err", style: "font-size:12px" }, o.err) : null));
    radio.addEventListener("change", () => { bindCtx.sel = o.value; $("#bind-confirm").replaceChildren(); renderBindList(); });
    return row;
  }));
}

function openBindForBrowser(n) {
  bindCtx = { mode: "browser", browser: n, sel: n.proxy_id || "", opts: proxyOptions(n.id) };
  $("#bind-title").textContent = `为“${n.name}”选择代理`;
  $("#bind-hint").textContent = "改绑只重建代理容器；出口地区与浏览器时区不一致时会询问是否修正。";
  openBind();
}

function openBindForProxy(p) {
  const opts = state.browsers.map((b) => ({ value: b.id, title: b.name,
    sub: b.proxy_id === "direct" ? "当前：直连" : b.proxy ? `当前：${b.proxy.name}` : "当前：未绑定",
    tag: p.bound.some((x) => x.id === b.id) ? "已绑定" : null, search: b.note }));
  opts.push({ value: "__new", title: "＋ 新建一个浏览器", sub: "用这个代理新建浏览器" });
  bindCtx = { mode: "proxy", proxy: p, sel: "", opts };
  $("#bind-title").textContent = `把“${p.name}”绑定到浏览器`;
  $("#bind-hint").textContent = `出口：${exitShort(p.last_check)}`;
  openBind();
}

function openBind() {
  $("#bind-q").value = ""; $("#bind-err").textContent = ""; $("#bind-confirm").replaceChildren();
  $("#bind-go").disabled = false;
  renderBindList();
  dBind.showModal();
}
$("#bind-q").addEventListener("input", renderBindList);

async function doBind(extra = {}) {
  const ctx = bindCtx;
  let browserId, proxy;
  if (ctx.mode === "browser") { browserId = ctx.browser.id; proxy = ctx.sel || null; }
  else {
    if (ctx.sel === "__new") { dBind.close(); return openNew(ctx.proxy.id); }
    if (!ctx.sel) { $("#bind-err").textContent = "请选择一个浏览器"; return; }
    browserId = ctx.sel; proxy = ctx.proxy.id;
  }
  const b = byId(state.browsers, browserId);
  if (proxy === "direct" && b.proxy_id !== "direct" && !extra.okDirect
      && !confirm("直连时浏览器不经过任何代理，网站会看到这台主机的真实出口 IP。确定吗？")) return;
  $("#bind-go").disabled = true; $("#bind-err").textContent = "";
  $("#bind-go").textContent = "检测出口…";
  try {
    const r = await api("POST", `/api/m/browsers/${browserId}/bind`, { proxy, ...extra });
    dBind.close();
    toast((r.restart ? `已改绑并修正时区/语言，${b.name} 正在重启…` : proxy ? `已改绑，${b.name} 的代理容器正在重建…` : `${b.name} 已解绑（不能上网）`)
      + (r.shared_with?.length ? `　⚠ 与 ${r.shared_with.join("、")} 共用出口 IP` : "")
      + (r.moved?.length ? `　${r.moved.join("、")} 已解绑（不能上网）` : ""), 4500);
    load();
  } catch (e) {
    if (e.status === 409 && e.data?.confirm) showConfirm(e.data.confirm, extra, b);
    else $("#bind-err").textContent = e.message;
  }
  $("#bind-go").disabled = false; $("#bind-go").textContent = "绑定";
}
$("#bind-go").addEventListener("click", () => doBind());

function showConfirm(c, extra, b) {
  const box = el("div", { class: "confirm" });
  const next = { ...extra, okDirect: true };
  if (c.shared_with?.length && !extra.move && !extra.share) {
    const names = c.shared_with.map((x) => `“${x.name}”`).join("、");
    box.append(el("div", {}, `⚠ 这个代理已被 ${names} 使用。多个浏览器共用同一个代理 = 同一出口 IP，网站可能据此把这些浏览器上的账号关联起来。`),
      el("div", { class: "row" },
        el("button", { type: "button", class: "btn", onclick: () => doBind({ ...next, share: true }) }, "仍然共用"),
        el("button", { type: "button", class: "btn", onclick: () => doBind({ ...next, move: true }) }, `从 ${names} 解绑后改绑过来`)),
      el("div", { class: "muted", style: "font-size:12px" }, "解绑后那些浏览器将不能上网，直到绑定其他代理。"));
    return $("#bind-confirm").replaceChildren(box);
  }
  const mm = Object.entries(c.mismatch || {});
  if (mm.length && extra.fix === undefined) {
    const ex = c.exit || {};
    box.append(el("div", {}, `⚠ 出口在 ${where(ex) || "?"}（${ex.timezone || "?"}），与浏览器当前设置不一致：`),
      el("div", { class: "mono" }, mm.map(([k, v]) => `${k}: ${c.current?.[k] ?? "?"} → ${v}`).join("　")),
      el("div", { class: "muted", style: "font-size:12px" }, "时区和语言是浏览器的启动参数，修正需要重启浏览器才生效（登录状态保留）。不修正的话，网站可能发现时区与 IP 不符。"),
      el("div", { class: "row" },
        el("button", { type: "button", class: "btn primary", onclick: () => doBind({ ...next, fix: true }) }, "绑定并修正（重启浏览器）"),
        el("button", { type: "button", class: "btn", onclick: () => doBind({ ...next, fix: false }) }, "仅绑定，不修正")));
  } else {
    box.append(el("div", { class: "row" }, el("button", { type: "button", class: "btn primary", onclick: () => doBind(next) }, "确认改绑")));
  }
  $("#bind-confirm").replaceChildren(box);
}

// ---------------------------------------------------------------- 屏幕分辨率选择
// 值：pick = 按指纹种子自动选；auto = 跟随查看窗口；WxH = 锁定
const SCREEN_RE = /^[1-9]\d{2,3}x[1-9]\d{2,3}$/;
function fillScreen(prefix, platform, current) {
  const sel = $(`#${prefix}-screen`), custom = $(`#${prefix}-screen-custom`);
  const list = state.screens?.[platform] || state.screens?.windows || [];
  const keep = current ?? sel.value;
  sel.replaceChildren(
    el("option", { value: "pick" }, "按指纹自动选择（推荐）"),
    ...list.map((r) => el("option", { value: r }, r.replace("x", " × "))),
    el("option", { value: "custom" }, "自定义…"),
    el("option", { value: "auto" }, "跟随查看窗口（不锁定）"));
  if (["pick", "auto", "custom"].includes(keep) || list.includes(keep)) sel.value = keep;
  else if (SCREEN_RE.test(keep || "")) { sel.value = "custom"; custom.value = keep; }
  else sel.value = "pick";
  custom.hidden = sel.value !== "custom";
}
function readScreen(prefix) {
  const v = $(`#${prefix}-screen`).value;
  if (v !== "custom") return v;
  const c = $(`#${prefix}-screen-custom`).value.trim().toLowerCase().replace(/\s|×|\*/g, "x").replace(/x+/g, "x");
  if (!SCREEN_RE.test(c)) throw new Error("分辨率格式为 宽x高，例如 1920x1080");
  return c;
}
for (const prefix of ["n", "eb"]) {
  $(`#${prefix}-screen`).addEventListener("change", () => {
    $(`#${prefix}-screen-custom`).hidden = $(`#${prefix}-screen`).value !== "custom";
    if ($(`#${prefix}-screen`).value === "custom") $(`#${prefix}-screen-custom`).focus();
  });
  // 换伪装系统时：当前选的预设不在新系统的常见列表里 → 改回按指纹自动选择
  $(`#${prefix}-platform`).addEventListener("change", () => fillScreen(prefix, $(`#${prefix}-platform`).value));
}

// ---------------------------------------------------------------- 新建浏览器
const dNew = $("#dlg-new");
function openNew(proxyId = "") {
  const sel = $("#n-proxy");
  sel.replaceChildren(
    el("option", { value: "" }, "不使用代理（断网，稍后再绑定）"),
    el("option", { value: "direct" }, "直连（不走代理）"),
    ...[...state.proxies].sort((a, b) => (a.bound.length - b.bound.length) || a.name.localeCompare(b.name)).map((p) =>
      el("option", { value: p.id, disabled: !!p.engine_err }, `${p.name} · ${exitShort(p.last_check)}${p.bound.length ? `（⚠ 已被 ${usersText(p)} 使用）` : ""}`)));
  const idle = state.proxies.find((p) => !p.bound.length && !p.engine_err && p.last_check?.ok)
    || state.proxies.find((p) => !p.bound.length && !p.engine_err);
  sel.value = proxyId || idle?.id || "";
  let i = state.browsers.length + 1;
  const taken = new Set(state.browsers.map((b) => b.name.toLowerCase()));
  while (taken.has(`浏览器 ${i}`.toLowerCase())) i++;
  const p = byId(state.proxies, sel.value);
  $("#n-name").value = p && !state.browsers.some((b) => b.name.toLowerCase() === p.name.toLowerCase()) ? p.name : `浏览器 ${i}`;
  $("#n-platform").value = state.defaults?.platform || "windows";
  $("#n-brand").value = state.defaults?.brand || "Chrome";
  $("#n-screen-custom").value = "";
  fillScreen("n", $("#n-platform").value, "pick");
  $("#n-note").value = ""; $("#n-err").textContent = "";
  dNew.showModal();
}
$("#new-b").addEventListener("click", () => openNew());
$("#n-go").addEventListener("click", async () => {
  const btn = $("#n-go");
  const body = { name: $("#n-name").value, proxy: $("#n-proxy").value || null, platform: $("#n-platform").value,
    brand: $("#n-brand").value, note: $("#n-note").value };
  try { body.screen = readScreen("n"); } catch (e) { $("#n-err").textContent = e.message; return; }
  if (body.proxy === "direct" && !confirm("直连时浏览器不经过任何代理，网站会看到这台主机的真实出口 IP。确定吗？")) return;
  btn.disabled = true; btn.textContent = "检测出口…";
  for (;;) {
    try {
      await api("POST", "/api/m/browsers", body);
      dNew.close();
      toast(`正在新建 ${body.name}…`);
      setView("b");
      load();
      break;
    } catch (e) {
      const sw = e.data?.confirm?.shared_with;
      if (e.status === 409 && sw?.length && !body.share
          && confirm(`⚠ 这个代理已被“${sw.map((x) => x.name).join("、")}”使用。\n共用同一个代理 = 同一出口 IP，网站可能把这些浏览器上的账号关联起来。\n\n仍然共用？`)) {
        body.share = true; continue;
      }
      $("#n-err").textContent = e.status === 409 ? "已取消" : e.message;
      break;
    }
  }
  btn.disabled = false; btn.textContent = "新建";
});

// ---------------------------------------------------------------- 编辑浏览器
const dEditB = $("#dlg-editb");
let editingB = null;
function openEditBrowser(n) {
  editingB = n;
  $("#eb-title").textContent = n.name;
  $("#eb-name").value = n.name; $("#eb-note").value = n.note;
  $("#eb-tz").value = n.effective.tz; $("#eb-lang").value = n.effective.lang;
  $("#eb-platform").value = n.effective.platform; $("#eb-brand").value = n.effective.brand;
  $("#eb-screen-custom").value = "";
  fillScreen("eb", n.effective.platform, n.effective.screen);
  $("#eb-err").textContent = "";
  dEditB.showModal();
}
$("#eb-save").addEventListener("click", async () => {
  const b = $("#eb-save");
  const body = { name: $("#eb-name").value, note: $("#eb-note").value, tz: $("#eb-tz").value, lang: $("#eb-lang").value,
    platform: $("#eb-platform").value, brand: $("#eb-brand").value };
  try { body.screen = readScreen("eb"); } catch (e) { $("#eb-err").textContent = e.message; return; }
  b.disabled = true;
  try {
    const r = await api("PATCH", `/api/m/browsers/${editingB.id}`, body);
    dEditB.close();
    toast(r.applied ? "已保存，浏览器正在重启…" : "已保存");
    load();
  } catch (e) { $("#eb-err").textContent = e.message; }
  b.disabled = false;
});

// ---------------------------------------------------------------- 编辑代理
const dEditP = $("#dlg-editp");
let editingP = null;
function openEditProxy(p) {
  editingP = p;
  $("#ep-title").textContent = p.name;
  $("#ep-name").value = p.name; $("#ep-note").value = p.note;
  $("#ep-cur").textContent = `${p.label} · ${p.endpoint}${p.who ? " · " + p.who : ""}`;
  $("#ep-link").value = "";
  const eng = $("#ep-engine");
  eng.replaceChildren(el("option", { value: "auto" }, "自动（优先 sing-box，xhttp 等用 Xray）"),
    ...state.engines.map((e) => el("option", { value: e, disabled: !p.engines_ok.includes(e) },
      ENGINE_NAME[e] + (p.engines_ok.includes(e) ? "" : "（不支持此代理）"))));
  eng.value = p.engine;
  $("#ep-dns").value = p.dns || "";
  $("#ep-verify").checked = true;
  $("#ep-err").textContent = "";
  dEditP.showModal();
}
$("#ep-copy").addEventListener("click", () => copyLink(editingP));
$("#ep-save").addEventListener("click", async () => {
  const p = editingP, b = $("#ep-save");
  const body = { name: $("#ep-name").value, note: $("#ep-note").value, engine: $("#ep-engine").value,
    dns: $("#ep-dns").value || null, verify: $("#ep-verify").checked };
  if ($("#ep-link").value.trim()) body.link = $("#ep-link").value.trim();
  const conn = body.link || body.engine !== p.engine || body.dns !== p.dns;
  b.disabled = true; b.textContent = conn && body.verify ? "检测中…" : "保存中…";
  try {
    const r = await api("PATCH", `/api/m/proxies/${p.id}`, body);
    dEditP.close();
    const mm = Object.keys(r.mismatch || {});
    const names = r.bound.map((x) => x.name).join("、");
    if (mm.length) {
      toast(`已保存。⚠ 新出口与“${mm.join("、")}”的时区/语言不一致，可在浏览器卡片上一键修正（需重启浏览器）`, 6000);
    } else toast(r.applied ? `已保存，${names} 的代理容器正在重建…` : "已保存");
    load();
  } catch (e) { $("#ep-err").textContent = e.message; }
  b.disabled = false; b.textContent = "保存";
});

// ---------------------------------------------------------------- 删除浏览器
const dDel = $("#dlg-del");
let deleting = null;
function openDelete(n) {
  deleting = n;
  $("#del-name").textContent = n.name;
  $("#del-vol").textContent = n.volume;
  $("#del-purge").checked = false;
  dDel.showModal();
}
$("#del-go").addEventListener("click", async () => {
  const purge = $("#del-purge").checked;
  if (purge && !confirm(`确定删除 ${deleting.name} 的全部浏览器数据？此操作不可恢复。`)) return;
  try {
    await api("DELETE", `/api/m/browsers/${deleting.id}${purge ? "?purge=1" : ""}`);
    dDel.close();
    toast(`正在删除 ${deleting.name}…`);
    load();
  } catch (e) { toast(`删除失败：${e.message}`); }
});

// ---------------------------------------------------------------- 共享书签
const dBm = $("#dlg-bm");
function bmRow(it = {}) {
  const tr = el("tr", {},
    el("td", { class: "drag muted", title: "上下移动" },
      el("button", { type: "button", class: "icon-btn", title: "上移", onclick: () => tr.previousElementSibling?.before(tr) }, "↑"),
      el("button", { type: "button", class: "icon-btn", title: "下移", onclick: () => tr.nextElementSibling?.after(tr) }, "↓")),
    el("td", {}, el("input", { class: "row-input b-name", value: it.name || "", maxlength: "40", placeholder: "名字（可留空）" })),
    el("td", {}, el("input", { class: "row-input b-url mono", value: it.url || "", placeholder: "https://…" })),
    el("td", {}, el("input", { class: "row-input b-folder", value: it.folder || "", maxlength: "40", list: "bm-folders", placeholder: "（顶层）" })),
    el("td", {}, el("button", { type: "button", class: "icon-btn", title: "删除", onclick: () => { tr.remove(); bmCount(); } }, "✕")));
  tr.querySelector(".b-url").addEventListener("input", bmCount);
  return tr;
}
function bmItems() {
  return [...$("#bm-rows").children].map((tr) => ({ name: tr.querySelector(".b-name").value.trim(),
    url: tr.querySelector(".b-url").value.trim(), folder: tr.querySelector(".b-folder").value.trim() })).filter((x) => x.url);
}
function bmCount() {
  const items = bmItems();
  $("#bm-folders").replaceChildren(...[...new Set(items.map((x) => x.folder).filter(Boolean))].map((f) => el("option", { value: f })));
  $("#bm-msg").textContent = `${items.length} 条`;
}
$("#bm").addEventListener("click", async () => {
  try {
    const bm = await api("GET", "/api/m/bookmarks");
    $("#bm-folder").value = bm.folder;
    $("#bm-rows").replaceChildren(...bm.items.map(bmRow));
    if (!bm.items.length) $("#bm-rows").append(bmRow());
    $("#bm-paste").value = ""; $("#bm-pastebox").hidden = true; $("#bm-err").textContent = "";
    bmCount();
    dBm.showModal();
  } catch (e) { toast(e.message); }
});
$("#bm-add").addEventListener("click", () => { const tr = bmRow(); $("#bm-rows").append(tr); tr.querySelector(".b-url").focus(); });
$("#bm-bulk").addEventListener("click", () => { $("#bm-pastebox").hidden = !$("#bm-pastebox").hidden; $("#bm-paste").focus(); });
$("#bm-paste-go").addEventListener("click", () => {
  // 每行一条：网址，或“名字 网址”，或“名字 | 网址 | 子文件夹”
  const rows = $("#bm-paste").value.split(/\n/).map((l) => l.trim()).filter((l) => l && !l.startsWith("#"));
  for (const l of rows) {
    let it;
    if (l.includes("|")) { const [a, b, c] = l.split("|").map((x) => x.trim()); it = b ? { name: a, url: b, folder: c || "" } : { url: a }; }
    else { const m = l.match(/^(.*?)\s*(\S+)$/); it = { name: m[1], url: m[2] }; }
    $("#bm-rows").append(bmRow(it));
  }
  for (const tr of [...$("#bm-rows").children]) if (!tr.querySelector(".b-url").value.trim()) tr.remove();
  $("#bm-paste").value = ""; $("#bm-pastebox").hidden = true; bmCount();
});
$("#bm-save").addEventListener("click", async () => {
  const btn = $("#bm-save");
  btn.disabled = true; $("#bm-err").textContent = "";
  try {
    const r = await api("PUT", "/api/m/bookmarks", { folder: $("#bm-folder").value, items: bmItems() });
    dBm.close();
    toast(`已保存 ${r.bookmarks.items.length} 条，已同步到 ${r.synced} 个浏览器，几秒内生效` + (r.failed.length ? `（${r.failed.length} 个失败，下次启动时会重试）` : ""), 4500);
    load();
  } catch (e) { $("#bm-err").textContent = e.message; }
  btn.disabled = false;
});

// ---------------------------------------------------------------- 常用时区
for (const tz of ["America/New_York", "America/Chicago", "America/Denver", "America/Los_Angeles", "America/Toronto",
  "America/Sao_Paulo", "America/Mexico_City", "Europe/London", "Europe/Paris", "Europe/Berlin", "Europe/Amsterdam",
  "Europe/Madrid", "Europe/Rome", "Europe/Moscow", "Asia/Tokyo", "Asia/Seoul", "Asia/Shanghai", "Asia/Hong_Kong",
  "Asia/Taipei", "Asia/Singapore", "Asia/Bangkok", "Asia/Kolkata", "Asia/Dubai", "Australia/Sydney", "UTC"]) {
  $("#tz-list").append(el("option", { value: tz }));
}

// ---------------------------------------------------------------- 主题（跟随系统 → 浅色 → 深色）
const THEMES = { "": ["◐", "主题：跟随系统"], light: ["☀", "主题：浅色"], dark: ["☾", "主题：深色"] };
function showTheme() {
  const t = document.documentElement.dataset.theme || "";
  $("#theme").textContent = THEMES[t][0]; $("#theme").title = `${THEMES[t][1]}（点击切换）`;
}
$("#theme").addEventListener("click", () => {
  const order = ["", "light", "dark"];
  const t = order[(order.indexOf(document.documentElement.dataset.theme || "") + 1) % 3];
  if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme;
  try { t ? localStorage.setItem("aliasdock-theme", t) : localStorage.removeItem("aliasdock-theme"); } catch { /* 忽略 */ }
  showTheme();
});
showTheme();

// ---------------------------------------------------------------- 设置菜单
function versionText() {
  const { version = "?", revision = "" } = state.version || {};
  return `AliasDock ${version}${revision ? ` (${revision})` : ""}`;
}
async function submitJob(url, msg) {
  try { await api("POST", url); toast(msg); load(); } catch (e) { toast(e.message); }
}
$("#settings").addEventListener("click", (ev) => {
  ev.stopPropagation();
  showMenu(ev.currentTarget,
    item("重新应用配置", () => submitJob("/api/m/apply", "已开始应用配置")),
    item("更新浏览器镜像", () => {
      if (confirm("拉取最新的浏览器镜像（无法拉取时在本机构建）。镜像有变化时各浏览器会重启一次（登录状态保留）。继续？"))
        submitJob("/api/m/image", "已开始更新浏览器镜像");
    }),
    item("检测直连出口", async () => {
      try { const r = await api("POST", "/api/m/direct/check"); toast(r.ok ? `直连出口：${r.ip} · ${exitShort(r)}` : r.error, 5000); load(); }
      catch (e) { toast(e.message); }
    }),
    el("hr", { style: "border:0;border-top:1px solid var(--line);margin:4px 0" }),
    item("下载备份…", () => { $("#bk-data").checked = false; $("#dlg-backup").showModal(); }),
    item("从备份恢复…", () => { $("#rs-file").value = ""; $("#rs-progress").textContent = ""; $("#dlg-restore").showModal(); }),
    el("hr", { style: "border:0;border-top:1px solid var(--line);margin:4px 0" }),
    item("修改密码…", () => {
      for (const id of ["#pw-old", "#pw-new", "#pw-new2"]) $(id).value = "";
      $("#pw-err").textContent = "";
      $("#dlg-pass").showModal();
    }),
    item("退出登录", async () => { await api("POST", "/api/auth/logout"); location.reload(); }),
    el("hr", { style: "border:0;border-top:1px solid var(--line);margin:4px 0" }),
    el("div", { class: "muted mono", style: "font-size:12px;padding:4px 10px" }, versionText()));
  const r = ev.currentTarget.getBoundingClientRect();
  openMenu.style.left = `${scrollX + r.right - 190}px`;
});
$("#image-now").addEventListener("click", () => submitJob("/api/m/image", "已开始下载浏览器镜像"));

$("#bk-go").addEventListener("click", () => {
  location.href = `/api/m/backup?data=${$("#bk-data").checked ? 1 : 0}`;
  $("#dlg-backup").close();
});

$("#rs-go").addEventListener("click", () => {
  const f = $("#rs-file").files[0];
  if (!f) return toast("请选择备份文件");
  if (!confirm("恢复将替换当前全部代理、浏览器和记事板，确定继续？")) return;
  const btn = $("#rs-go");
  btn.disabled = true;
  const xhr = new XMLHttpRequest();
  xhr.open("POST", "/api/m/restore");
  xhr.setRequestHeader("X-Hub", "1");
  xhr.setRequestHeader("Content-Type", "application/gzip");
  xhr.upload.onprogress = (e) => {
    if (e.lengthComputable) $("#rs-progress").textContent = `上传中 ${Math.round(e.loaded / e.total * 100)}%`;
  };
  xhr.onload = () => {
    btn.disabled = false;
    if (xhr.status === 202) {
      $("#dlg-restore").close();
      jobOpen = true;
      toast("上传完成，正在恢复…");
      load();
    } else {
      let msg = xhr.statusText;
      try { msg = JSON.parse(xhr.responseText).error || msg; } catch { /* 非 JSON */ }
      $("#rs-progress").textContent = `✗ ${msg}`;
    }
  };
  xhr.onerror = () => { btn.disabled = false; $("#rs-progress").textContent = "✗ 上传失败"; };
  xhr.send(f);
});

$("#pw-go").addEventListener("click", async () => {
  const n1 = $("#pw-new").value, n2 = $("#pw-new2").value;
  if (n1 !== n2) return $("#pw-err").textContent = "两次输入的新密码不一致";
  try {
    await api("POST", "/api/m/password", { old: $("#pw-old").value, new: n1 });
    $("#dlg-pass").close();
    toast("密码已修改");
  } catch (e) { $("#pw-err").textContent = e.message; }
});

$("#q").addEventListener("input", render);
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
setInterval(() => { if (!document.hidden && !state.job?.running && !document.querySelector("dialog[open]")) load(); }, 5000);
setInterval(() => { if ((state.job?.running || state.checks?.running?.length) && !document.hidden) load(); }, 1500);
setView(view);
load();
