"use strict";
// "الصالة الآن": مين برّا ومن متى وليش، وتسجيل المشرف بالنيابة

let hall = null;
let hallReasons = [];
let hallTimer = null;

async function loadHall() {
  try {
    const [h, r] = await Promise.all([api("/api/admin/hall"), hallReasons.length ? hallReasons : api("/api/exit-reasons")]);
    hall = h; hallReasons = r;
    renderHall();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
}
views.hall = async function () {
  await loadHall();
  clearInterval(hallTimer);
  hallTimer = setInterval(() => { if (currentTab === "hall" && !document.hidden && token) loadHall(); }, 15_000);
};

function setHallBadge(n) {
  const b = $("hall-badge");
  b.textContent = n; b.hidden = !n;
}
window.refreshHallBadge = async () => {
  try { setHallBadge((await api("/api/admin/hall")).totals.overdue); } catch {}
};
setInterval(() => { if (token && me && !document.hidden && currentTab !== "hall") refreshHallBadge(); }, 60_000);

const mins = (m) => (m < 60 ? `${m}` : `${Math.floor(m / 60)}:${String(m % 60).padStart(2, "0")}`);

function renderHall() {
  setHallBadge(hall.totals.overdue);
  $("hall-meta").textContent = `${hall.scope === "all" ? "كل الشركة" : "قسم " + hall.scope} · يتحدث تلقائياً كل 15 ثانية · آخر تحديث ${fmtTime(new Date(hall.server_time))}`;

  const sum = $("hall-sum");
  sum.replaceChildren();
  for (const [label, v, color, alert] of [
    ["داخل الصالة", hall.totals.inside, "var(--deep-blue)"],
    ["خارج الصالة حالياً", hall.totals.outside, "var(--salmon)"],
    ["تجاوزوا الوقت المسموح", hall.totals.overdue, "var(--coral)", true],
  ]) {
    const k = el("div", "kpi kpi-static" + (alert && v ? " is-alert" : ""));
    k.style.setProperty("--kpi", color);
    k.append(el("span", "kpi-label", label), el("span", "kpi-value", String(v)));
    sum.append(k);
  }

  const out = $("hall-out");
  out.replaceChildren();
  $("hall-out-empty").hidden = hall.outside.length > 0;
  for (const x of hall.outside) {
    const card = el("article", "out-card" + (x.overdue ? " is-overdue" : "") + (x.counts_as_work ? " is-work" : ""));
    const top = el("div", "out-top");
    const who = el("div");
    who.append(el("div", "emp-name", x.name), el("div", "emp-meta", [x.code, x.job_title].filter(Boolean).join(" · ")));
    const m = el("div", "out-min");
    m.append(mins(x.minutes), el("small", null, x.minutes < 60 ? " د" : " س"));
    top.append(who, m);
    const reason = el("span", "out-reason", x.reason + (x.counts_as_work ? " · مهمة عمل" : ""));
    const meta = el("div", "out-meta",
      `خرج ${fmtTime(new Date(x.since))} · المسموح ${x.alert_minutes} د` + (x.overdue ? ` · متأخر ${x.minutes - x.alert_minutes} د` : "")
      + ` · خرج اليوم ${x.exit_count} مرة`);
    const acts = el("div", "out-actions");
    const back = el("button", "btn btn-outline btn-sm", "سجّل عودته");
    back.addEventListener("click", () => quickPunch(x, "break_end"));
    acts.append(back);
    card.append(top, reason, meta, acts);
    out.append(card);
  }

  const inside = $("hall-in");
  inside.replaceChildren();
  $("hall-in-empty").hidden = hall.inside.length > 0;
  for (const x of hall.inside) {
    const chip = el("span", "in-chip");
    chip.append(x.name, el("small", null, x.exit_count ? `· ${x.exit_count} خروج` : ""));
    const b = el("button", null, "خروج");
    b.title = `تسجيل خروج ${x.name} بالنيابة`;
    b.addEventListener("click", () => openManual(x.id, "break_start"));
    chip.append(b);
    inside.append(chip);
  }
}

async function quickPunch(x, action) {
  const ok = await confirmDialog("تسجيل عودة", `تسجيل عودة ${x.name} إلى الصالة الآن؟ تُحفظ الحركة باسمك.`, "تسجيل");
  if (!ok) return;
  try {
    await api("/api/admin/punch", { method: "POST", body: JSON.stringify({ employee_id: x.id, action }) });
    toast(`تم تسجيل عودة ${x.name}`);
    loadHall();
  } catch (err) { toast(err.message, true); }
}

// ---------- نافذة التسجيل بالنيابة ----------
const MANUAL_ACTIONS = [["check_in", "حضور"], ["break_start", "خروج من الصالة"], ["break_end", "العودة إلى الصالة"], ["check_out", "انصراف"]];

async function openManual(employeeId = null, action = "break_start") {
  const f = $("manual-form");
  f.reset();
  $("manual-error").hidden = true;
  try {
    const rep = report && report.is_today ? report : await api("/api/admin/daily");
    const emps = rep.employees.filter((e) => e.id !== me.id);
    f.employee_id.replaceChildren(...emps.map((e) => { const o = el("option", null, `${e.name} (${e.code})`); o.value = e.id; return o; }));
    if (!hallReasons.length) hallReasons = await api("/api/exit-reasons");
  } catch (err) { return toast(err.message, true); }
  f.reason_id.replaceChildren(...hallReasons.map((r) => { const o = el("option", null, r.name + (r.counts_as_work ? " (مهمة عمل)" : "")); o.value = r.id; return o; }));
  const box = $("manual-actions");
  box.replaceChildren(...MANUAL_ACTIONS.map(([v, label]) => {
    const l = el("label");
    const i = el("input"); i.type = "radio"; i.name = "action"; i.value = v; i.checked = v === action;
    i.addEventListener("change", toggleManualReason);
    l.append(i, el("span", null, label));
    return l;
  }));
  if (employeeId) f.employee_id.value = employeeId;
  toggleManualReason();
  $("manual-dlg").showModal();
}
function toggleManualReason() {
  const a = $("manual-form").querySelector("[name=action]:checked")?.value;
  $("manual-reason-field").hidden = a !== "break_start";
}
$("hall-manual").addEventListener("click", () => openManual());
$("manual-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const action = f.querySelector("[name=action]:checked").value;
  const body = { employee_id: Number(f.employee_id.value), action, note: f.note.value.trim() || null,
                 reason_id: action === "break_start" ? Number(f.reason_id.value) : null };
  try {
    await api("/api/admin/punch", { method: "POST", body: JSON.stringify(body) });
    $("manual-dlg").close();
    toast("تم التسجيل");
    if (currentTab === "hall") loadHall(); else views[currentTab]();
  } catch (err) { $("manual-error").textContent = err.message; $("manual-error").hidden = false; }
});
