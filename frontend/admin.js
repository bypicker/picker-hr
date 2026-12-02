"use strict";
// لوحة التحكم: الدخول، التبويبات، وتقرير الحضور اليومي

const store = makeStore("picker_hr_token");
let token = store.get();
let me = null;           // الموظف الداخل
let report = null;
let filter = "all";
let day = null;          // YYYY-MM-DD أو null = اليوم
let currentTab = "attendance";
const views = {};        // تحميل كل تبويب (admin-manage.js يضيف الموظفين والإعدادات)
// hr = مدير الموارد البشرية (له الموافقات)، hr_specialist = أخصائي (كل العمليات بدون موافقات)
const ADMIN_ROLES = ["manager", "hr", "hr_specialist"];
const isHR = (e) => e && (e.role === "hr" || e.role === "hr_specialist");

const api = makeApi(() => (token ? { Authorization: `Bearer ${token}` } : {}), () => {
  token = null; store.clear(); showLogin();
});

function el(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}

// ---------- الدخول والتبويبات ----------
let bell = null;
function showLogin() {
  if (bell) { bell.destroy(); bell = null; }
  for (const v of document.querySelectorAll(".view")) v.hidden = true;
  $("login-view").hidden = false; $("logout").hidden = true; $("tabs").hidden = true;
  $("me-name").textContent = "";
  $("code").focus();
}

function enter(employee) {
  me = employee;
  if (me.must_change_pin) requirePinChange(api, (res) => { token = res.token; store.set(token); me = res.employee; });
  $("me-name").textContent = me.name;
  $("login-view").hidden = true; $("logout").hidden = false; $("tabs").hidden = false;
  for (const t of document.querySelectorAll(".hr-only")) t.hidden = !isHR(me);
  const fromHash = location.hash.slice(1);
  const hrOnly = ["employees", "settings"];
  showTab(views[fromHash] && (!hrOnly.includes(fromHash) || isHR(me)) ? fromHash : "attendance");
  if (window.refreshPendingBadge) refreshPendingBadge();
  if (window.refreshInqBadge) refreshInqBadge();
  if (window.refreshHallBadge) refreshHallBadge();
  if (!bell) {
    bell = initBell($("bell-slot"), api, {
      isActive: () => !!token,
      onOpenLink(link) {
        const m = link.match(/^\/admin(?:#(\w+))?$/);
        if (!m) return false;
        const tab = m[1] || "attendance";
        if (tab === "requests") { reqFilter = "pending"; }
        showTab(views[tab] ? tab : "attendance");
        return true;
      },
    });
  }
}

function showTab(name) {
  currentTab = name;
  for (const t of document.querySelectorAll(".tab")) t.classList.toggle("is-active", t.dataset.tab === name);
  for (const v of document.querySelectorAll(".view")) v.hidden = v.id !== `${name}-view`;
  history.replaceState(null, "", name === "attendance" ? "/admin" : `/admin#${name}`);
  views[name]();
}
for (const t of document.querySelectorAll(".tab")) t.addEventListener("click", () => showTab(t.dataset.tab));

$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("login-error").hidden = true;
  try {
    const res = await api("/api/auth/login", { method: "POST", body: JSON.stringify({ code: $("code").value.trim(), pin: $("pin").value }) });
    if (res.employee.role === "supervisor") { store.set(res.token); location.href = "/supervisor"; return; }
    if (!ADMIN_ROLES.includes(res.employee.role)) throw new Error("لوحة التحكم مخصصة للمديرين والموارد البشرية فقط");
    token = res.token; store.set(token);
    $("login-form").reset();
    enter(res.employee);
  } catch (err) {
    $("login-error").textContent = err.message;
    $("login-error").hidden = false;
  }
});
$("logout").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch {}
  token = null; store.clear(); report = null; me = null; showLogin();
});

// ---------- الحضور ----------
const STATUS = {
  working: "على رأس العمل",
  on_break: "في الاستراحة",
  left_complete: "انصرف · أكمل",
  left_short: "انصرف قبل الإكمال",
  on_leave: "إجازة",
  off_day: "عطلة",
  holiday: "عطلة رسمية",
};
const statusLabel = (s) => s === "absent" ? (report && report.is_today ? "لم يحضر بعد" : "غائب") : STATUS[s];
const NOT_PRESENT = ["absent", "on_leave", "off_day", "holiday"];
const reqHours = () => report.required_seconds / 3600;

const KPIS = [
  { key: "all",        label: () => "الحاضرون",           value: (t) => `${t.present}<small> / ${t.employees}</small>`, color: "var(--deep-blue)",
    test: () => true },
  { key: "absent",     label: () => report.is_today ? "لم يحضروا بعد" : "الغائبون", value: (t) => t.absent, color: "var(--mist)",
    test: (e) => e.status === "absent" },
  { key: "on_leave",   label: () => "في إجازة",           value: (t) => t.on_leave, color: "var(--beige)",
    test: (e) => e.status === "on_leave" },
  { key: "late",       label: () => "المتأخرون",           value: (t) => t.late, color: "var(--coral)", alert: true,
    test: (e) => e.late_seconds > 0 },
  { key: "on_break",   label: () => "في الاستراحة الآن",     value: (t) => t.on_break, color: "var(--salmon)",
    test: (e) => e.status === "on_break" },
  { key: "break_over", label: () => "تجاوزوا حد الاستراحة",  value: (t) => t.break_over, color: "var(--coral)", alert: true,
    test: (e) => e.break_over_seconds > 0 },
  { key: "left_short", label: () => `انصرفوا قبل ${reqHours()} ساعات`, value: (t) => t.left_short, color: "var(--coral)", alert: true,
    test: (e) => e.status === "left_short" },
  { key: "completed",  label: () => `أكملوا ${reqHours()} ساعات`, value: (t) => t.completed, color: "var(--deep-blue)",
    test: (e) => !NOT_PRESENT.includes(e.status) && e.completed },
];
const ORDER = { working: 0, on_break: 1, left_short: 2, left_complete: 3, absent: 4, on_leave: 5, holiday: 6, off_day: 7 };

views.attendance = async function loadAttendance() {
  try {
    report = await api("/api/admin/daily" + (day ? `?date=${day}` : ""));
    setTZ(report.timezone);
    renderAttendance();
    loadFieldPunches();
  } catch (err) {
    if (err.status !== 401) toast(err.message, true);
  }
};

function renderAttendance() {
  const t = report.totals;
  const d = new Date(report.work_date + "T12:00:00");
  $("day-title").textContent = report.is_today ? "حضور اليوم" : "سجل الحضور";
  const shifts = report.shifts.map((s) => `${s.name} ${s.start_time}`).join("، ");
  const scope = report.scope === "all" ? "" : ` · ${scopeText(report.scope)}`;
  const dayKind = report.holiday ? ` · عطلة رسمية: ${report.holiday}` : !report.is_workday ? " · عطلة أسبوعية" : "";
  $("day-meta").textContent = `${fmtDate(d)}${scope}${dayKind} · المطلوب ${reqHours()} ساعات عمل · ${shifts}`;
  $("day-input").value = report.work_date;
  $("today-btn").hidden = report.is_today;
  $("next-day").disabled = report.is_today;

  const box = $("kpis");
  box.replaceChildren();
  for (const k of KPIS) {
    const b = document.createElement("button");
    const v = k.value(t);
    b.className = "kpi" + (filter === k.key ? " is-active" : "") + (k.alert && v > 0 ? " is-alert" : "");
    b.style.setProperty("--kpi", k.color);
    b.innerHTML = `<span class="kpi-label"></span><span class="kpi-value">${v}</span>`;
    b.querySelector(".kpi-label").textContent = k.label();
    b.addEventListener("click", () => { filter = filter === k.key ? "all" : k.key; renderAttendance(); });
    box.append(b);
  }
  renderRows();
}

function cell(tr, label, content, cls = "") {
  const td = document.createElement("td");
  td.dataset.label = label;
  if (cls) td.className = cls;
  if (content instanceof Node) td.append(content); else td.textContent = content;
  tr.append(td);
  return td;
}

function renderRows() {
  const k = KPIS.find((x) => x.key === filter);
  const q = $("search").value.trim();
  $("list-title").textContent = filter === "all" ? "كل الموظفين" : k.label();
  const list = report.employees
    .filter(k.test)
    .filter((e) => !q || [e.name, e.code, e.department || "", e.job_title || ""].some((s) => s.includes(q)))
    .sort((a, b) => ORDER[a.status] - ORDER[b.status] || (a.first_check_in || "").localeCompare(b.first_check_in || "") || a.code.localeCompare(b.code));

  const tbody = $("rows");
  tbody.replaceChildren();
  $("empty").hidden = list.length > 0;
  const req = report.required_seconds;

  for (const e of list) {
    const tr = document.createElement("tr");
    const who = el("div");
    who.append(el("div", "emp-name", e.name), el("div", "emp-meta", [e.code, e.department || e.job_title].filter(Boolean).join(" · ")));
    cell(tr, "", who);
    cell(tr, "الحالة", el("span", "badge " + e.status, statusLabel(e.status)));
    cell(tr, "الحضور", e.first_check_in ? fmtTime(new Date(e.first_check_in)) : "—", "num" + (e.first_check_in ? "" : " dim"));
    const late = e.late_seconds ? el("span", "alert-text", `+${durationText(e.late_seconds)}`) : "—";
    const lateTd = cell(tr, "التأخير", late, e.late_seconds ? "" : "dim");
    if (e.shift) lateTd.title = `${e.shift.name} · ${e.shift.start_time}`;

    const hours = el("div", "hours");
    const txt = el("div", "hours-text");
    txt.append(hm(e.worked_seconds), el("small", null, ` / ${hm(req)}`));
    if (e.overtime_seconds) txt.append(el("small", null, ` · إضافي ${hm(e.overtime_seconds)}`));
    const bar = el("div", "bar" + (e.status === "left_short" ? " short" : ""));
    const fill = el("span");
    fill.style.width = Math.min(100, (e.worked_seconds / req) * 100) + "%";
    bar.append(fill);
    hours.append(txt, bar);
    const noWork = NOT_PRESENT.includes(e.status);
    const req2 = e.required_seconds;
    if (!noWork) {
      txt.replaceChildren(hm(e.worked_seconds), el("small", null, ` / ${hm(req2)}`));
      if (e.overtime_seconds) txt.append(el("small", null, ` · إضافي ${hm(e.overtime_seconds)}`));
      if (e.permission_seconds) txt.append(el("small", null, ` · استئذان ${durationText(e.permission_seconds)}`));
      fill.style.width = (req2 ? Math.min(100, (e.worked_seconds / req2) * 100) : 100) + "%";
    }
    cell(tr, "ساعات العمل", noWork ? "—" : hours, noWork ? "dim" : "");

    const brk = e.break_over_seconds
      ? el("span", "alert-text", `${hm(e.break_seconds)} (+${durationText(e.break_over_seconds)})`)
      : e.break_seconds ? hm(e.break_seconds) : "—";
    const brkTd = cell(tr, "الاستراحة", brk, "num" + (e.break_seconds ? "" : " dim"));
    if (e.exit_count) brkTd.append(el("div", "emp-meta", `${e.exit_count} خروج` + (e.current_exit ? ` · خارج الصالة حالياً (${e.current_exit.reason})` : "")));
    cell(tr, "الانصراف", e.last_check_out ? fmtTime(new Date(e.last_check_out)) : "—", "num" + (e.last_check_out ? "" : " dim"));
    cell(tr, "البصمة", e.sources.map((s) => (s === "kiosk" ? "جهاز المصنع" : "جوال")).join(" + ") || "—", "src");
    tbody.append(tr);
  }
}

function shiftDay(delta) {
  const d = new Date(report.work_date + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + delta);
  day = d.toISOString().slice(0, 10);
  views.attendance();
}
$("prev-day").addEventListener("click", () => shiftDay(-1));
$("next-day").addEventListener("click", () => shiftDay(1));
$("today-btn").addEventListener("click", () => { day = null; views.attendance(); });
$("day-input").addEventListener("change", (ev) => { day = ev.target.value || null; views.attendance(); });
$("search").addEventListener("input", () => report && renderRows());

setInterval(() => {
  if (token && currentTab === "attendance" && report && report.is_today && !document.hidden) views.attendance();
}, 30_000);

// تنبيهات إعداد السيرفر (قرص مؤقت، أو سيرفر جديد بدون حسابات)
(async () => {
  try {
    const h = await fetch("/api/health").then((r) => r.json());
    const msg = h.warning || (h.has_employees ? "" :
      "خادم جديد بلا حسابات: اضبط PICKER_ADMIN_CODE و PICKER_ADMIN_PIN في إعدادات الخادم ثم أعد تشغيله");
    $("server-warning").textContent = msg;
    $("server-warning").hidden = !msg;
  } catch {}
})();

// البداية بعد تحميل admin-manage.js
window.addEventListener("DOMContentLoaded", async () => {
  if (!token) return showLogin();
  try {
    const r = await api("/api/attendance/today");
    if (r.employee.role === "supervisor") { location.href = "/supervisor"; return; }
    if (!ADMIN_ROLES.includes(r.employee.role)) { token = null; store.clear(); return showLogin(); }
    enter(r.employee);
  } catch (err) { if (!token) showLogin(); else toast(err.message, true); }
});

// ---------- بصمات الميدان والمنتدبين على الخريطة ----------
let fieldMap = null, fieldLayer = null;
async function loadFieldPunches() {
  try {
    const r = await api("/api/admin/field-punches" + (day ? `?date=${day}` : ""));
    $("field-card").hidden = r.punches.length === 0;
    if (!r.punches.length) return;
    if (!fieldMap) {
      fieldMap = L.map("field-map", { scrollWheelZoom: false }).setView([r.punches[0].lat, r.punches[0].lng], 11);
      L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "© OpenStreetMap" }).addTo(fieldMap);
      fieldLayer = L.layerGroup().addTo(fieldMap);
    }
    fieldLayer.clearLayers();
    const ACT = { check_in: "حضور", check_out: "انصراف", break_start: "خروج", break_end: "عودة" };
    const ul = $("field-list");
    ul.replaceChildren();
    const pts = [];
    for (const p of r.punches) {
      const when = fmtTime(new Date(p.ts));
      const text = `${p.name} — ${ACT[p.action] || p.action} ${when}` + (p.note ? ` · ${p.note}` : "");
      L.marker([p.lat, p.lng]).bindPopup(text).addTo(fieldLayer);
      pts.push([p.lat, p.lng]);
      const li = el("li", "s-item");
      const info = el("div", "s-info");
      info.append(el("div", "s-title", p.name), el("div", "s-meta", `${ACT[p.action] || p.action} ${when}` + (p.note ? ` · ${p.note}` : "")));
      const a = el("a", "btn btn-ghost btn-sm", "فتح في الخرائط");
      a.href = `https://www.openstreetmap.org/?mlat=${p.lat}&mlon=${p.lng}#map=17/${p.lat}/${p.lng}`;
      a.target = "_blank"; a.rel = "noopener";
      li.append(info, a);
      ul.append(li);
    }
    fieldMap.invalidateSize();
    fieldMap.fitBounds(pts, { padding: [30, 30], maxZoom: 15 });
  } catch (err) { /* الخريطة اختيارية */ }
}
