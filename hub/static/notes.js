"use strict";
const board = location.pathname.split("/").pop();
const API = `/api/notes/${board}`;
const COLORS = ["default", "red", "orange", "yellow", "green", "teal", "blue", "purple", "pink", "gray"];
const $ = (s, el = document) => el.querySelector(s);
let notes = [];
const busy = new Set();  // 正在编辑的地方；非空时暂停轮询，避免覆盖正在输入的内容

// 标题用浏览器的显示名（可在面板里修改）；board 是不变的内部 key
document.title = board === "shared" ? "共享记事板" : "记事板";
fetch(`/api/meta/${board}`).then((r) => r.ok && r.json()).then((m) => {
  if (!m) return;
  const name = m.shared ? "共享记事板" : m.name;
  $("#board-title").textContent = name;
  if (m.note) {
    $("#board-title").append(Object.assign(document.createElement("span"),
      { className: "muted", textContent: `  ${m.note}`, style: "font-weight:400;font-size:14px" }));
  }
  document.title = m.note ? `${name} · ${m.note}` : name;
}).catch(() => {});

async function api(method, url, body) {
  const res = await fetch(url, {
    method, headers: { "Content-Type": "application/json", "X-Hub": "1" },
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`${res.status}`);
  return res.status === 204 ? null : res.json();
}
function setSync(msg) { $("#sync").textContent = msg; }

async function load() {
  if (busy.size) return;
  try {
    notes = await api("GET", API);
    setSync("");
    render();
  } catch (e) { setSync("⚠ 无法连接记事服务"); }
}

function el(tag, attrs = {}, ...kids) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") e.className = v;
    else if (k.startsWith("on")) e.addEventListener(k.slice(2), v);
    else e.setAttribute(k, v);
  }
  for (const k of kids) if (k != null) e.append(k);
  return e;
}

// 文本中的网址变为可点链接
function linkify(text) {
  const frag = document.createDocumentFragment();
  const re = /\bhttps?:\/\/[^\s<>"']+/g;
  let last = 0, m;
  while ((m = re.exec(text))) {
    frag.append(text.slice(last, m.index));
    frag.append(el("a", { href: m[0], target: "_blank", rel: "noopener noreferrer",
      onclick: (ev) => ev.stopPropagation() }, m[0]));
    last = m.index + m[0].length;
  }
  frag.append(text.slice(last));
  return frag;
}

const CHECK_RE = /^(\s*(?:[-*]\s*)?)\[( |x|X)\](\s?)(.*)$/;   // 前缀 · 勾选 · 空格 · 内容
function renderBody(note) {
  const box = el("div", { class: "body" });
  const lines = note.text.split("\n");
  lines.forEach((line, idx) => {
    const m = line.match(CHECK_RE);
    if (m) {
      const done = m[2] !== " ";
      const cb = el("input", { type: "checkbox" });
      cb.checked = done;
      cb.addEventListener("click", (ev) => ev.stopPropagation());
      cb.addEventListener("change", () => {
        lines[idx] = `${m[1]}[${cb.checked ? "x" : " "}]${m[3]}${m[4]}`;
        update(note, { text: lines.join("\n") });
      });
      box.append(el("label", { class: `check${done ? " done" : ""}`, onclick: (ev) => ev.stopPropagation() },
        cb, el("span", {}, linkify(m[4]))));
    } else {
      box.append(linkify(line + (idx < lines.length - 1 ? "\n" : "")));
    }
  });
  return box;
}

function fmtTime(ms) {
  const d = new Date(ms), now = new Date();
  return d.toDateString() === now.toDateString()
    ? d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" })
    : d.toLocaleDateString();
}

function noteCard(n) {
  const card = el("article", { class: `note c-${n.color}`, tabindex: "0",
    onclick: () => openEditor(n),
    onkeydown: (ev) => { if (ev.key === "Enter" && ev.target === card) openEditor(n); } });
  card.append(el("button", { class: `icon-btn pin${n.pinned ? " on" : ""}`, title: n.pinned ? "取消置顶" : "置顶",
    onclick: (ev) => { ev.stopPropagation(); update(n, { pinned: !n.pinned }); } }, "📌"));
  if (n.title) card.append(el("h3", {}, n.title));
  if (n.text) card.append(renderBody(n));
  card.append(el("div", { class: "tools" },
    el("button", { class: "icon-btn", title: "背景颜色",
      onclick: (ev) => { ev.stopPropagation(); palette(ev.currentTarget, n.color, (c) => update(n, { color: c })); } }, "🎨"),
    el("button", { class: "icon-btn", title: "复制内容",
      onclick: (ev) => { ev.stopPropagation(); copyText([n.title, n.text].filter(Boolean).join("\n")); } }, "📋"),
    el("button", { class: "icon-btn", title: "删除",
      onclick: (ev) => { ev.stopPropagation(); if (confirm("删除这条记事？")) remove(n); } }, "🗑"),
    el("span", { class: "meta", title: new Date(n.updated).toLocaleString() }, fmtTime(n.updated))));
  return card;
}

function render() {
  const q = $("#q").value.trim().toLowerCase();
  const list = notes
    .filter((n) => !q || (n.title + "\n" + n.text).toLowerCase().includes(q))
    .sort((a, b) => b.updated - a.updated);
  const pinned = list.filter((n) => n.pinned), others = list.filter((n) => !n.pinned);
  $("#pinned").replaceChildren(...pinned.map(noteCard));
  $("#others").replaceChildren(...others.map(noteCard));
  $("#pinned-wrap").hidden = !pinned.length;
  $("#others-label").hidden = !pinned.length || !others.length;
  $("#empty").hidden = list.length > 0;
  $("#empty").textContent = q ? "没有匹配的记事" : "还没有记事。点上方输入框开始记录。";
}

async function update(n, fields) {
  Object.assign(n, fields, { updated: Date.now() });
  render();
  try { Object.assign(n, await api("PATCH", `${API}/${n.id}`, fields)); }
  catch (e) { setSync("⚠ 保存失败，请重试"); }
}
async function remove(n) {
  notes = notes.filter((x) => x !== n);
  render();
  try { await api("DELETE", `${API}/${n.id}`); } catch (e) { setSync("⚠ 删除失败"); load(); }
}
// http://hub:8080 不是安全上下文，navigator.clipboard 不可用，退回 execCommand("copy")
function copyRaw(t) {
  if (window.isSecureContext && navigator.clipboard) return navigator.clipboard.writeText(t);
  const ta = Object.assign(document.createElement("textarea"), { value: t });
  ta.style.cssText = "position:fixed;top:-1000px;opacity:0";
  document.body.append(ta);
  ta.select();
  const ok = document.execCommand("copy");
  ta.remove();
  return ok ? Promise.resolve() : Promise.reject(new Error("copy"));
}
async function copyText(t) {
  try { await copyRaw(t); setSync("已复制"); setTimeout(() => setSync(""), 1500); }
  catch { setSync("复制失败"); }
}

// ---------- 调色板 ----------
let openPalette = null;
function closePalette() { if (openPalette) { openPalette.remove(); openPalette = null; } }
function palette(anchor, current, onPick) {
  closePalette();
  const p = el("div", { class: "palette", onclick: (ev) => ev.stopPropagation() });
  for (const c of COLORS) {
    p.append(el("button", { type: "button", class: `swatch c-${c}${c === current ? " sel" : ""}`,
      title: c, onclick: () => { onPick(c); closePalette(); } }));
  }
  document.body.append(p);
  const r = anchor.getBoundingClientRect();
  p.style.left = `${Math.min(window.scrollX + r.left, window.scrollX + innerWidth - 190)}px`;
  p.style.top = `${window.scrollY + r.bottom + 4}px`;
  openPalette = p;
}
document.addEventListener("click", closePalette);

// ---------- 新建 ----------
const comp = $("#composer");
const draft = { color: "default", pinned: false };
function autosize(t) { t.style.height = "auto"; t.style.height = `${t.scrollHeight}px`; }
comp.text.addEventListener("input", () => autosize(comp.text));
comp.addEventListener("focusin", () => { comp.classList.add("open"); busy.add("composer"); });
let committing = false;
async function commit() {      // 返回是否已保存；保存失败时保留输入内容
  if (committing) return false;
  const title = comp.title.value.trim(), text = comp.text.value.replace(/\s+$/, "");
  if (title || text) {
    committing = true;
    try { notes.push(await api("POST", API, { title, text, ...draft })); }
    catch (e) { setSync("⚠ 保存失败"); return false; }
    finally { committing = false; }
  }
  comp.reset();
  Object.assign(draft, { color: "default", pinned: false });
  comp.className = "composer c-default";
  $('[data-act="pin"]', comp).classList.remove("on");
  autosize(comp.text);
  busy.delete("composer");
  render();
  return true;
}
async function commitAndClose(blur) {
  if (!(await commit())) return;
  comp.classList.remove("open");
  if (blur) document.activeElement.blur();
}
comp.addEventListener("click", (ev) => {
  const act = ev.target.closest("[data-act]")?.dataset.act;
  if (act === "close") commitAndClose(true);
  if (act === "pin") { draft.pinned = !draft.pinned; ev.target.classList.toggle("on", draft.pinned); }
  if (act === "color") {
    ev.stopPropagation();
    palette(ev.target, draft.color, (c) => { draft.color = c; comp.className = `composer open c-${c}`; });
  }
});
comp.addEventListener("keydown", (ev) => {
  if (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey)) { ev.preventDefault(); commit(); }
  if (ev.key === "Escape") commitAndClose(true);
});
document.addEventListener("mousedown", (ev) => {     // 点外面自动保存并收起
  if (comp.classList.contains("open") && !comp.contains(ev.target) && !ev.target.closest(".palette")) {
    commitAndClose(false);
  }
});

// ---------- 编辑 ----------
function openEditor(n) {
  busy.add("editor");
  let color = n.color;
  const title = el("input", { class: "title", placeholder: "标题" });
  const text = el("textarea", { placeholder: "记事内容" });
  title.value = n.title; text.value = n.text;
  const ed = el("div", { class: `editor c-${color}`, role: "dialog", "aria-modal": "true" });
  const close = () => {
    const fields = {};
    if (title.value !== n.title) fields.title = title.value;
    if (text.value !== n.text) fields.text = text.value;
    if (color !== n.color) fields.color = color;
    bd.remove(); closePalette(); busy.delete("editor");
    if (Object.keys(fields).length) update(n, fields); else render();
  };
  ed.append(title, text, el("div", { class: "bar" },
    el("button", { type: "button", class: "icon-btn", title: "背景颜色",
      onclick: (ev) => { ev.stopPropagation(); palette(ev.currentTarget, color, (c) => { color = c; ed.className = `editor c-${c}`; }); } }, "🎨"),
    el("button", { type: "button", class: "icon-btn", title: "删除",
      onclick: () => { if (confirm("删除这条记事？")) { bd.remove(); busy.delete("editor"); remove(n); } } }, "🗑"),
    el("span", { class: "sp" }),
    el("span", { class: "hint" }, `编辑于 ${new Date(n.updated).toLocaleString()}`),
    el("button", { type: "button", class: "btn", onclick: close }, "完成")));
  const bd = el("div", { class: "backdrop", onmousedown: (ev) => { if (ev.target === bd) close(); } }, ed);
  ed.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape" || (ev.key === "Enter" && (ev.ctrlKey || ev.metaKey))) { ev.preventDefault(); close(); }
  });
  document.body.append(bd);
  text.focus();
}

$("#q").addEventListener("input", render);
document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
setInterval(() => { if (!document.hidden) load(); }, 8000);
load();

// ---------- 两步验证（验证码由 hub 计算） ----------
const TOTP_API = `/api/totp/${board}`;
let totp = { items: [], offset: 0, fetched: 0 };
let totpBusy = false;

async function loadTotp() {
  try {
    const t0 = Date.now();
    const r = await api("GET", TOTP_API);
    totp = { items: r.items, offset: r.now - (t0 + Date.now()) / 2, fetched: Date.now() };
    renderTotp();
  } catch { /* 记事部分会提示连接问题 */ }
}
const fmtCode = (c) => (c.length === 6 ? `${c.slice(0, 3)} ${c.slice(3)}` : c.length === 8 ? `${c.slice(0, 4)} ${c.slice(4)}` : c);
const RING = 2 * Math.PI * 10;

function renderTotp() {
  const list = $("#totp-list");
  if (!totp.items.length) {
    list.replaceChildren(el("div", { class: "totp-empty" }, "还没有验证码。添加后会在这里显示，点击即可复制。"));
    return;
  }
  list.replaceChildren(...totp.items.map((x) => {
    const card = el("div", { class: "totp-card", role: "button", tabindex: "0", "data-id": x.id,
      title: "点击复制验证码" });
    const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 26 26");
    svg.setAttribute("class", "ring");
    svg.innerHTML = `<circle class="bg" cx="13" cy="13" r="10"/><circle class="fg" cx="13" cy="13" r="10" stroke-dasharray="${RING}"/>`;
    card.append(
      el("div", { class: "who" },
        el("div", { class: "iss" }, x.issuer || x.label),
        x.issuer && x.label ? el("div", { class: "acc" }, x.label) : null,
        el("div", { class: "code" }, "")),
      svg,
      el("button", { type: "button", class: "icon-btn more", title: "编辑 / 删除",
        onclick: (ev) => { ev.stopPropagation(); openTotp(x); } }, "⋯"));
    const copy = () => {
      copyRaw(currentCode(x)).then(() => {
        card.classList.add("copied"); setSync("验证码已复制");
        setTimeout(() => { card.classList.remove("copied"); setSync(""); }, 1200);
      }).catch(() => setSync("复制失败"));
    };
    card.addEventListener("click", copy);
    card.addEventListener("keydown", (ev) => { if (ev.key === "Enter" || ev.key === " ") { ev.preventDefault(); copy(); } });
    return card;
  }));
  tickTotp();
}

function nowSec() { return (Date.now() + totp.offset) / 1000; }
function currentCode(x) {
  // 拿到数据后已跨过周期边界：用服务端给的下一个验证码
  const elapsed = (Date.now() - totp.fetched) / 1000;
  return elapsed >= x.remaining ? x.next : x.code;
}
function tickTotp() {
  const t = nowSec();
  let stale = false;
  for (const x of totp.items) {
    const card = document.querySelector(`.totp-card[data-id="${x.id}"]`);
    if (!card) continue;
    const rem = x.period - (t % x.period);
    card.querySelector(".code").textContent = fmtCode(currentCode(x));
    card.querySelector(".fg").style.strokeDashoffset = String(RING * (1 - rem / x.period));
    card.classList.toggle("soon", rem <= 5);
    card.title = `点击复制验证码（${Math.ceil(rem)} 秒后更新）`;
    if ((Date.now() - totp.fetched) / 1000 >= x.remaining + 1) stale = true;
  }
  if (stale && !totpBusy) { totpBusy = true; loadTotp().finally(() => { totpBusy = false; }); }
}

// 添加 / 编辑对话框
const tDlg = $("#totp-dlg"), tForm = $("#totp-form");
let tEditing = null;
function openTotp(x) {
  tEditing = x || null;
  tForm.reset();
  $("#totp-err").textContent = "";
  $("#totp-dlg-title").textContent = x ? "编辑验证码" : "添加两步验证码";
  $("#totp-add-body").hidden = !!x;
  $("#totp-edit-body").hidden = !x;
  $("#totp-del").hidden = !x;
  $("#totp-secret").hidden = true;
  $("#totp-reveal").hidden = false;
  if (x) { tForm.e_issuer.value = x.issuer; tForm.e_label.value = x.label; }
  tDlg.hidden = false;
  busy.add("totp");
  (x ? tForm.e_issuer : tForm.text).focus();
}
function closeTotp() { if (!tDlg.hidden) { tDlg.hidden = true; busy.delete("totp"); } }
$("#totp-add").addEventListener("click", () => openTotp(null));
tForm.querySelector('[data-act="cancel"]').addEventListener("click", closeTotp);
tDlg.addEventListener("mousedown", (ev) => { if (ev.target === tDlg) closeTotp(); });
document.addEventListener("keydown", (ev) => { if (ev.key === "Escape") closeTotp(); });

tForm.addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("#totp-err").textContent = "";
  try {
    if (tEditing) {
      await api("PATCH", `${TOTP_API}/${tEditing.id}`, { issuer: tForm.e_issuer.value, label: tForm.e_label.value });
    } else {
      const text = tForm.text.value.trim();
      const body = text ? { text } : { secret: tForm.secret.value, issuer: tForm.issuer.value,
        label: tForm.label.value, digits: tForm.digits.value, period: tForm.period.value, algo: tForm.algo.value };
      const r = await apiErr("POST", TOTP_API, body);
      setSync(r.skipped ? `已添加 ${r.added} 个，跳过 ${r.skipped} 个重复` : `已添加 ${r.added} 个`);
      setTimeout(() => setSync(""), 2500);
    }
    closeTotp();
    loadTotp();
  } catch (e) { $("#totp-err").textContent = e.message; }
});
$("#totp-reveal").addEventListener("click", async () => {
  try {
    const r = await apiErr("GET", `${TOTP_API}/${tEditing.id}/secret`);
    tForm.e_secret.value = r.secret; tForm.e_uri.value = r.uri;
    $("#totp-secret").hidden = false; $("#totp-reveal").hidden = true;
  } catch (e) { $("#totp-err").textContent = e.message; }
});
$("#totp-del").addEventListener("click", async () => {
  const name = tEditing.issuer || tEditing.label;
  if (!confirm(`删除“${name}”的验证码？删除后如果没有其他备份，可能无法再登录该账号。`)) return;
  try { await api("DELETE", `${TOTP_API}/${tEditing.id}`); closeTotp(); loadTotp(); }
  catch (e) { $("#totp-err").textContent = `删除失败：${e.message}`; }
});
// 与 api() 相同，但把服务端的错误说明带出来
async function apiErr(method, url, body) {
  const res = await fetch(url, { method, headers: { "Content-Type": "application/json", "X-Hub": "1" },
    body: body === undefined ? undefined : JSON.stringify(body) });
  const data = res.status === 204 ? {} : await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `HTTP ${res.status}`);
  return data;
}

loadTotp();
setInterval(tickTotp, 250);
setInterval(() => { if (!document.hidden && !totpBusy) loadTotp(); }, 60000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) loadTotp(); });

// 主题（跟随系统 → 浅色 → 深色），与面板共用同一个设置
{
  const THEMES = { "": ["◐", "主题：跟随系统"], light: ["☀", "主题：浅色"], dark: ["☾", "主题：深色"] };
  const btn = document.getElementById("theme");
  const show = () => { const t = document.documentElement.dataset.theme || ""; btn.textContent = THEMES[t][0]; btn.title = `${THEMES[t][1]}（点击切换）`; };
  btn.addEventListener("click", () => {
    const order = ["", "light", "dark"];
    const t = order[(order.indexOf(document.documentElement.dataset.theme || "") + 1) % 3];
    if (t) document.documentElement.dataset.theme = t; else delete document.documentElement.dataset.theme;
    try { t ? localStorage.setItem("aliasdock-theme", t) : localStorage.removeItem("aliasdock-theme"); } catch { /* 忽略 */ }
    show();
  });
  show();
}
