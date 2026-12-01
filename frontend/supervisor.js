"use strict";
// لوحة مشرف الموظفين: برّا الصالة، داخلها، ما حضروا — وكل حركة بضغطة

const REFRESH_MS = 15_000;
const store = makeStore("picker_hr_token");
const soundStore = makeStore("picker_sup_sound");
let token = store.get();
let me = null;
let board = null, receivedAt = 0, clockOffset = 0;
let lastOverdue = new Set();
let bell = null, refreshTimer = null;
let soundOn = soundStore.get() !== "off";

const api = makeApi(() => (token ? { Authorization: `Bearer ${token}` } : {}), () => {
  token = null; store.clear(); showLogin();
});

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
const serverNow = () => Date.now() + clockOffset;
const mins = (sec) => Math.max(0, Math.floor(sec / 60));
// 45 د · 2:36 س
const shortDur = (sec) => (sec < 3600 ? `${mins(sec)} د` : `${Math.floor(sec / 3600)}:${pad((sec % 3600) / 60)} س`);

// ---------- الدخول ----------
function showLogin() {
  if (bell) { bell.destroy(); bell = null; }
  clearInterval(refreshTimer);
  $("board-view").hidden = true; $("login-view").hidden = false;
  $("logout").hidden = true; $("sound-btn").hidden = true; $("me-name").textContent = "";
  $("code").focus();
}

function enter(employee) {
  me = employee;
  if (me.must_change_pin) requirePinChange(api, (res) => { token = res.token; store.set(token); me = res.employee; });
  $("me-name").textContent = me.name;
  $("login-view").hidden = true; $("board-view").hidden = false;
  $("logout").hidden = false; $("sound-btn").hidden = false;
  renderSoundBtn();
  if (!bell) {
    // روابط إشعارات اللوحة (مثل /admin#hall) تفتح هنا
    bell = initBell($("bell-slot"), api, { isActive: () => !!token, onOpenLink: (link) => {
      load();
      if (/inquir/.test(link)) loadInquiries().then(() => $("inquiries").scrollIntoView({ behavior: "smooth" }));
      return true;
    } });
  }
  load();
  clearInterval(refreshTimer);
  refreshTimer = setInterval(() => { if (token && !document.hidden) load(); }, REFRESH_MS);
}

const STAFF = ["supervisor", "manager", "hr", "hr_specialist"];
$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("login-error").hidden = true;
  try {
    const res = await api("/api/auth/login", { method: "POST", body: JSON.stringify({ code: $("code").value.trim(), pin: $("pin").value }) });
    if (!STAFF.includes(res.employee.role)) throw new Error("هذه اللوحة مخصصة لقادة الفرق فقط");
    token = res.token; store.set(token);
    $("login-form").reset();
    enter(res.employee);
  } catch (err) { $("login-error").textContent = err.message; $("login-error").hidden = false; }
});
$("logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch {}
  token = null; store.clear(); board = null; showLogin();
});
document.addEventListener("visibilitychange", () => { if (!document.hidden && token && me) load(); });

// ---------- التحميل ----------
async function load() {
  try {
    const b = await api("/api/supervisor/board");
    board = b; receivedAt = performance.now();
    setTZ(b.timezone);
    clockOffset = new Date(b.server_time).getTime() - Date.now();
    render();
    alertNewOverdue();
    loadInquiries();
  } catch (err) {
    if (err.status === 403) { toast(err.message, true); token = null; store.clear(); return showLogin(); }
    if (err.status !== 401) toast(err.message, true);
  }
}

// ---------- العرض ----------
function render() {
  const t = board.totals;
  $("t-out").textContent = t.outside;
  $("t-over").textContent = t.overdue;
  $("t-in").textContent = t.inside;
  $("t-absent").textContent = t.not_in;
  document.querySelector(".t-over").classList.toggle("is-hot", t.overdue > 0);
  const scope = board.scope === "all" ? "كل الشركة" : `قسم ${board.scope}`;
  const day = board.holiday ? `عطلة: ${board.holiday}` : board.is_workday ? "" : "ليس يوم دوام";
  $("sup-day").textContent = [fmtDate(new Date(serverNow())), scope, day].filter(Boolean).join(" · ");
  document.title = t.overdue ? `(${t.overdue}) تجاوزوا الوقت المسموح خارج الصالة · لوحة قائد الفريق` : "بيكر · لوحة قائد الفريق";
  renderOut(); renderIn(); renderAbsent(); renderLeft(); renderFeed();
}

function renderOut() {
  const grid = $("out-grid");
  grid.replaceChildren();
  $("out-empty").hidden = board.outside.length > 0;
  for (const x of board.outside) {
    const card = el("article", "out-card" + (x.counts_as_work ? " is-work" : ""));
    card.dataset.since = x.since; card.dataset.limit = x.alert_minutes;
    const head = el("div", "oc-head");
    const who = el("div");
    who.append(el("strong", "oc-name", x.name), el("span", "oc-sub", [x.code, x.job_title].filter(Boolean).join(" · ")));
    const timer = el("div", "oc-timer");
    timer.append(el("b", "oc-min"), el("span", null, "د"));
    head.append(who, timer);
    const reason = el("div", "oc-reason");
    reason.append(el("span", "chip-reason", x.reason + (x.counts_as_work ? " · مهمة عمل" : "")),
      el("span", "oc-allowed", `المسموح ${x.alert_minutes} د`));
    const bar = el("div", "oc-bar"); bar.append(el("i"));
    const meta = el("p", "oc-meta",
      `خرج ${fmtTime(new Date(x.since))} · خرج اليوم ${x.exit_count} ${x.exit_count === 1 ? "مرة" : "مرات"} · استراحة اليوم ${mins(x.break_seconds)} من ${mins(board.break_limit_seconds)} د`);
    const btn = el("button", "btn btn-primary oc-back", "عاد ✓");
    btn.addEventListener("click", () => punch(x, "break_end", null, btn));
    card.append(head, reason, bar, meta, btn);
    grid.append(card);
  }
  tickOut();
}

// العدادات تمشي كل ثانية بين التحديثات
function tickOut() {
  for (const card of document.querySelectorAll(".out-card")) {
    const sec = (serverNow() - new Date(card.dataset.since).getTime()) / 1000;
    const limit = Number(card.dataset.limit) * 60;
    card.querySelector(".oc-min").textContent = mins(sec);
    card.querySelector(".oc-bar i").style.width = `${Math.min(100, (sec / limit) * 100)}%`;
    const over = sec >= limit;
    card.classList.toggle("is-over", over && !card.classList.contains("is-work"));
    card.classList.toggle("is-near", !over && sec >= limit * 0.75);
  }
  $("sup-clock").textContent = fmtTime(new Date(serverNow()));
}
setInterval(() => { if (board) tickOut(); }, 1000);

function renderIn() {
  const q = $("in-search").value.trim();
  const grid = $("in-grid");
  grid.replaceChildren();
  const list = board.inside.filter((x) => !q || x.name.includes(q) || x.code.includes(q));
  $("in-empty").hidden = list.length > 0;
  $("in-empty").textContent = board.inside.length ? "لا توجد نتائج للبحث." : "لا يوجد أحد داخل الصالة حالياً.";
  const limit = board.break_limit_seconds;
  for (const x of list) {
    const b = el("button", "in-card");
    b.type = "button";
    const used = Math.min(1, x.break_seconds / limit);
    const top = el("div", "ic-top");
    top.append(el("strong", null, x.name), el("span", "ic-code", x.code));
    const bar = el("div", "ic-bar" + (x.break_over_seconds > 0 ? " is-over" : used >= 0.75 ? " is-near" : ""));
    const fill = el("i"); fill.style.width = `${used * 100}%`; bar.append(fill);
    const breakTxt = x.break_over_seconds > 0 ? `تجاوز الاستراحة ${shortDur(x.break_over_seconds)}`
      : `استراحة ${mins(x.break_seconds)} من ${mins(limit)} د`;
    const meta = el("div", "ic-meta");
    meta.append(el("span", null, breakTxt), el("span", null, `خرج ${x.exit_count}`));
    if (x.late_seconds > 0) b.append(el("span", "ic-late", `متأخر ${shortDur(x.late_seconds)}`));
    b.append(top, bar, meta);
    b.addEventListener("click", () => openSheet(x));
    grid.append(b);
  }
}
$("in-search").addEventListener("input", () => board && renderIn());

function renderAbsent() {
  const ul = $("absent-list");
  ul.replaceChildren();
  $("absent-empty").hidden = board.not_in.length > 0;
  for (const x of board.not_in) {
    const li = el("li", "sl-item" + (x.shift_started ? " is-late" : ""));
    const info = el("div");
    info.append(el("strong", null, x.name),
      el("span", "sl-sub", [x.code, x.job_title, x.shift_start ? (x.shift_started ? `الدوام بدأ ${x.shift_start}` : `يبدأ ${x.shift_start}`) : null].filter(Boolean).join(" · ")));
    const btn = el("button", "btn btn-outline btn-sm", "سجّل حضوره");
    btn.addEventListener("click", async () => {
      if (!(await confirmDialog("تسجيل حضور", `تسجيل حضور ${x.name} الآن باسمك؟`, "سجّل الحضور"))) return;
      punch(x, "check_in", null, btn);
    });
    li.append(info, btn);
    ul.append(li);
  }
}

function renderLeft() {
  const ul = $("left-list");
  ul.replaceChildren();
  $("left-empty").hidden = board.left.length > 0;
  for (const x of board.left) {
    const li = el("li", "sl-item");
    const info = el("div");
    info.append(el("strong", null, x.name),
      el("span", "sl-sub", `انصرف ${x.last_check_out ? fmtTime(new Date(x.last_check_out)) : ""} · عمل ${hm(x.worked_seconds)}`));
    li.append(info, el("span", "sl-badge " + (x.completed ? "ok" : "short"), x.completed ? "مكتمل" : "ناقص"));
    ul.append(li);
  }
  const lv = $("leave-list");
  lv.replaceChildren();
  $("leave-empty").hidden = board.on_leave.length > 0;
  for (const x of board.on_leave) {
    const li = el("li", "sl-item");
    const info = el("div");
    info.append(el("strong", null, x.name), el("span", "sl-sub", x.code));
    li.append(info, el("span", "sl-badge", x.leave_label));
    lv.append(li);
  }
}

const FEED_TEXT = { check_in: "حضور", check_out: "انصراف", break_start: "خرج", break_end: "عاد" };
function renderFeed() {
  const ol = $("feed");
  ol.replaceChildren();
  if (!board.recent.length) ol.append(el("li", "sup-empty", "لا توجد حركات اليوم."));
  for (const r of board.recent) {
    const li = el("li", "feed-" + r.action);
    const what = FEED_TEXT[r.action] + (r.action === "break_start" && r.reason ? ` · ${r.reason}` : "");
    li.append(el("time", null, fmtTime(new Date(r.ts))), el("strong", null, r.name), el("span", null, what));
    if (r.recorded_by_name) li.append(el("em", null, `بواسطة ${r.recorded_by_name}`));
    ol.append(li);
  }
}

// ---------- ورقة الموظف ----------
let sheetEmp = null;
function openSheet(x) {
  sheetEmp = x;
  $("es-name").textContent = x.name;
  $("es-meta").textContent = [x.code, x.job_title, `داخل من ${fmtTime(new Date(x.since))}`].filter(Boolean).join(" · ");
  const stats = $("es-stats");
  stats.replaceChildren();
  const stat = (label, value, hot) => { const d = el("div", "es-stat" + (hot ? " is-hot" : "")); d.append(el("span", null, label), el("b", null, value)); return d; };
  stats.append(stat("عمل اليوم", hm(x.worked_seconds)),
    stat("الاستراحة", `${mins(x.break_seconds)} / ${mins(board.break_limit_seconds)} د`, x.break_over_seconds > 0),
    stat("مرات الخروج", String(x.exit_count)),
    stat("أول حضور", x.first_check_in ? fmtTime(new Date(x.first_check_in)) : "—"));
  $("es-note").value = "";
  const grid = $("es-reasons");
  grid.replaceChildren();
  for (const r of board.reasons) {
    const b = el("button", "reason-btn" + (r.counts_as_work ? " is-work" : ""));
    b.type = "button";
    b.append(el("strong", null, r.name), el("small", null, r.counts_as_work ? "مهمة عمل · لا تُخصم" : `حتى ${r.alert_minutes} دقيقة`));
    b.addEventListener("click", () => punch(x, "break_start", r, b));
    grid.append(b);
  }
  const acts = $("es-actions");
  acts.replaceChildren();
  const out = el("button", "btn btn-outline danger-outline", "انصراف");
  out.addEventListener("click", async () => {
    $("emp-sheet").close();
    if (!(await confirmDialog("تسجيل انصراف", `تسجيل انصراف ${x.name} الآن؟ عمل اليوم ${durationText(x.worked_seconds)}.`, "انصراف"))) return;
    punch(x, "check_out", null, null);
  });
  const inq = el("button", "btn btn-ghost", "مساءلة");
  inq.addEventListener("click", () => {
    $("emp-sheet").close();
    createInquiry({ employee_id: x.id, name: x.name, category: "behavior" }, { onCreated: loadInquiries });
  });
  acts.append(out, inq);
  $("emp-sheet").showModal();
}
$("emp-sheet").querySelector("[data-close]").addEventListener("click", () => $("emp-sheet").close());
$("emp-sheet").addEventListener("click", (e) => { if (e.target === $("emp-sheet")) $("emp-sheet").close(); });

// ---------- الحركات ----------
const DONE_TEXT = { check_in: "تم تسجيل حضور", check_out: "تم تسجيل انصراف", break_start: "تم تسجيل خروج", break_end: "عاد إلى الصالة:" };
async function punch(x, action, reason, btn) {
  if (btn) btn.disabled = true;
  const note = $("emp-sheet").open ? $("es-note").value.trim() : "";
  try {
    await api("/api/admin/punch", { method: "POST", body: JSON.stringify({
      employee_id: x.id, action, reason_id: reason ? reason.id : null, note: note || null }) });
    if ($("emp-sheet").open) $("emp-sheet").close();
    toast(`${DONE_TEXT[action]} ${x.name}${reason ? ` · ${reason.name}` : ""}`);
    if (navigator.vibrate) navigator.vibrate(30);
    await load();
  } catch (err) {
    toast(err.message, true);
    if (btn) btn.disabled = false;
    if (err.status === 409) load();   // حالته تغيّرت من جهاز ثاني
  }
}

// ---------- تنبيه "طوّل برّا" ----------
let primed = false;   // أول تحميل: ما ننبّه على اللي كانوا متأخرين من قبل
function alertNewOverdue() {
  const now = new Set(board.outside.filter((x) => x.overdue && !x.counts_as_work).map((x) => x.id));
  const fresh = [...now].filter((id) => !lastOverdue.has(id));
  lastOverdue = now;
  if (!primed) { primed = true; return; }
  if (!fresh.length) return;
  const names = board.outside.filter((x) => fresh.includes(x.id)).map((x) => x.name);
  toast(`تجاوز الوقت المسموح خارج الصالة: ${names.join("، ")}`, true);
  if (navigator.vibrate) navigator.vibrate([200, 100, 200]);
  if (soundOn) beep();
}

let audioCtx = null;
function beep() {
  try {
    audioCtx = audioCtx || new (window.AudioContext || window.webkitAudioContext)();
    for (const [i, f] of [[0, 880], [0.25, 660]]) {
      const o = audioCtx.createOscillator(), g = audioCtx.createGain();
      o.frequency.value = f; o.connect(g); g.connect(audioCtx.destination);
      g.gain.setValueAtTime(0.0001, audioCtx.currentTime + i);
      g.gain.exponentialRampToValueAtTime(0.25, audioCtx.currentTime + i + 0.02);
      g.gain.exponentialRampToValueAtTime(0.0001, audioCtx.currentTime + i + 0.22);
      o.start(audioCtx.currentTime + i); o.stop(audioCtx.currentTime + i + 0.24);
    }
  } catch {}
}
function renderSoundBtn() {
  const b = $("sound-btn");
  b.replaceChildren(soundOn ? "🔔" : "🔕", el("span", "sb-word", soundOn ? " صوت" : " صامت"));
  b.setAttribute("aria-pressed", String(soundOn));
}
$("sound-btn").addEventListener("click", () => {
  soundOn = !soundOn;
  soundStore.set(soundOn ? "on" : "off");
  renderSoundBtn();
  if (soundOn) beep();   // المتصفح يسمح بالصوت بعد ضغطة
});

// ---------- البداية ----------
(async () => {
  if (!token) return showLogin();
  try {
    const r = await api("/api/attendance/today");
    if (!STAFF.includes(r.employee.role)) { token = null; store.clear(); return showLogin(); }
    enter(r.employee);
  } catch (err) { if (!token) showLogin(); else toast(err.message, true); }
})();


// ---------- المساءلات ----------
let inqDecisions = {};
const localToday = () => new Date(serverNow()).toLocaleDateString("en-CA", { timeZone: TZ });

async function loadInquiries() {
  const day = $("sug-day");
  if (!day.value) day.value = localToday();
  day.max = localToday();
  try {
    const [sug, open] = await Promise.all([
      api(`/api/inquiries/suggestions?day=${day.value}`),
      api("/api/inquiries?status=open"),
    ]);
    inqDecisions = open.decisions;
    const ul = $("sug-list");
    ul.replaceChildren();
    $("sug-empty").hidden = sug.suggestions.length > 0;
    for (const s of sug.suggestions) {
      ul.append(suggestionRow(s, (x) => createInquiry({ ...x, work_date: day.value }, { onCreated: loadInquiries })));
    }
    const box = $("inq-open");
    box.replaceChildren();
    $("inq-open-empty").hidden = open.inquiries.length > 0;
    for (const q of open.inquiries) {
      box.append(inquiryCard(q, (x) => openInquiry(x, { decisions: inqDecisions, onChanged: loadInquiries })));
    }
  } catch (err) { if (err.status !== 401 && err.status !== 403) toast(err.message, true); }
}
$("sug-day").addEventListener("change", loadInquiries);
$("inq-new").addEventListener("click", () => {
  if (!board) return;
  const seen = new Map();
  for (const x of [...board.inside, ...board.outside, ...board.not_in, ...board.left, ...board.on_leave]) seen.set(x.id, x);
  const emps = [...seen.values()].sort((a, b) => a.name.localeCompare(b.name, "ar"));
  createInquiry({}, { employees: emps, onCreated: loadInquiries });
});
