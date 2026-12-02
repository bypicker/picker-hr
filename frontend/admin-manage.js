"use strict";
// الموظفين والإعدادات — للموارد البشرية فقط

let employees = [];
let settings = null;
let empFilter = "all";
const DEFAULT_CENTER = [24.7136, 46.6753]; // الرياض
const hasMap = () => typeof window.L !== "undefined";

const WEEKDAYS = ["الاثنين", "الثلاثاء", "الأربعاء", "الخميس", "الجمعة", "السبت", "الأحد"];
const ROLE_LABEL = { employee: "موظف", supervisor: "قائد الفريق", manager: "مدير قسم", hr_specialist: "أخصائي الموارد البشرية", hr: "مدير الموارد البشرية" };


function formError(id, msg) {
  const e = $(id);
  e.textContent = msg || "";
  e.hidden = !msg;
}

async function fetchSettings() {
  const [s, lt, ab, lv] = await Promise.all([api("/api/admin/settings"), api("/api/admin/leave-types"), api("/api/absence/settings"), api("/api/admin/assignment-levels")]);
  s.assignment_levels = lv;
  settings = s;
  settings.leave_types = lt;
  settings.absence = ab;
  return settings;
}

const shiftName = (id) => {
  const s = settings.shifts.find((x) => x.id === id) || settings.shifts.find((x) => x.is_default);
  return s ? `${s.name} · ${s.start_time}` : "—";
};

// ======================================================
// الموظفين
// ======================================================
const EMP_FILTERS = [
  { key: "all", label: "الكل", test: (e) => e.active },
  { key: "admins", label: "الصلاحيات", test: (e) => e.active && e.role !== "employee" },
  { key: "kiosk", label: "جهاز المصنع فقط", test: (e) => e.active && !e.allow_mobile },
  { key: "inactive", label: "الموقوفون", test: (e) => !e.active },
];

views.employees = async function loadEmployees() {
  try {
    [employees] = await Promise.all([api("/api/admin/employees"), fetchSettings()]);
    renderEmployees();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
};

function renderEmployees() {
  const active = employees.filter((e) => e.active).length;
  $("emp-count").textContent = `${active} موظف فعّال` + (employees.length > active ? ` · ${employees.length - active} موقوف` : "");

  const chips = $("emp-filters");
  chips.replaceChildren();
  for (const f of EMP_FILTERS) {
    const c = el("button", "chip" + (empFilter === f.key ? " is-active" : ""), `${f.label} (${employees.filter(f.test).length})`);
    c.addEventListener("click", () => { empFilter = f.key; renderEmployees(); });
    chips.append(c);
  }

  const q = $("emp-search").value.trim();
  const list = employees.filter(EMP_FILTERS.find((f) => f.key === empFilter).test)
    .filter((e) => !q || [e.name, e.code, e.department || "", e.job_title || ""].some((s) => s.includes(q)));
  const tbody = $("emp-rows");
  tbody.replaceChildren();
  $("emp-empty").hidden = list.length > 0;
  for (const e of list) {
    const tr = document.createElement("tr");
    const who = el("div");
    who.append(el("div", "emp-name", e.name), el("div", "emp-meta", [e.code, e.job_title].filter(Boolean).join(" · ")));
    cell(tr, "", who);
    cell(tr, "القسم", e.department || "—", e.department ? "" : "dim");
    const role = el("span", "role-badge role-" + e.role, ROLE_LABEL[e.role]);
    if (e.role === "manager" || e.role === "supervisor") {
      role.textContent += e.scope === "all" ? " · كل الشركة" : e.role === "manager" ? " · فريقه" : " · الصالة";
    }
    cell(tr, "الدور", role);
    const boss = employees.find((x) => x.id === e.manager_id);
    cell(tr, "المدير المباشر", boss ? boss.name : "—", boss ? "" : "dim");
    cell(tr, "البصمة", e.allow_mobile ? "جوال + مصنع" : "جهاز المصنع فقط");
    cell(tr, "الوردية", shiftName(e.shift_id) + (e.shift_id ? "" : " (افتراضية)"), "src");
    const b = e.annual_balance;
    const bal = el("span", "num" + (b.remaining <= 0 ? " alert-text" : ""), `${fmtDays(b.remaining)} / ${fmtDays(b.total)}`);
    const balTd = cell(tr, "رصيد السنوية", bal);
    if (b.pending) balTd.append(el("div", "emp-meta", `محجوز ${fmtDays(b.pending)}`));
    cell(tr, "الحالة", el("span", "badge " + (e.active ? "left_complete" : "absent"), e.active ? "فعّال" : "موقوف"));
    const edit = el("button", "btn btn-ghost btn-sm", "تعديل");
    edit.addEventListener("click", () => openEmployee(e));
    cell(tr, "", edit, "row-action");
    tbody.append(tr);
  }
}
$("emp-search").addEventListener("input", () => renderEmployees());
$("emp-add").addEventListener("click", () => openEmployee(null));

let editingEmp = null;
function openEmployee(emp) {
  editingEmp = emp;
  const f = $("emp-form");
  f.reset();
  formError("emp-error");
  $("emp-dlg-title").textContent = emp ? `تعديل: ${emp.name}` : "إضافة موظف";
  $("pin-label").textContent = emp ? "رمز سري جديد (اختياري)" : "الرمز السري";
  $("active-field").hidden = !emp;

  f.shift_id.replaceChildren(el("option", null, `الافتراضية (${shiftName(null)})`));
  f.shift_id.firstChild.value = "";
  for (const s of settings.shifts) { const o = el("option", null, `${s.name} · ${s.start_time}`); o.value = s.id; f.shift_id.append(o); }
  $("dept-list").replaceChildren(...settings.departments.map((d) => { const o = el("option"); o.value = d; return o; }));

  const v = emp || { code: "", name: "", job_title: "", department: "", role: "employee", allow_mobile: true, scope: "department", shift_id: null, active: true };
  f.code.value = v.code; f.name.value = v.name; f.job_title.value = v.job_title || ""; f.department.value = v.department || "";
  f.shift_id.value = v.shift_id ?? "";
  // المدير المباشر: أي موظف فعّال غير الموظف نفسه
  f.manager_id.replaceChildren(el("option", null, "— بدون —"));
  f.manager_id.firstChild.value = "";
  const pool = employees.filter((x) => x.active && (!emp || x.id !== emp.id)).sort((a, b) => a.name.localeCompare(b.name, "ar"));
  for (const x of pool) { const o = el("option", null, `${x.name} (${x.code})`); o.value = x.id; f.manager_id.append(o); }
  f.manager_id.value = v.manager_id ?? "";
  f.job_level.replaceChildren(el("option", null, "— بدون —"));
  f.job_level.firstChild.value = "";
  for (const l of (settings.assignment_levels || []).filter((x) => x.active || x.code === v.job_level)) {
    const o = el("option", null, `${l.name} — ${l.daily_allowance} ريال/يوم`); o.value = l.code; f.job_level.append(o);
  }
  f.job_level.value = v.job_level ?? "";
  f.assignment_enabled.checked = !!v.assignment_enabled;
  f.field_staff.checked = !!v.field_staff;
  const myLocs = new Set(v.location_ids || []);
  const lbox = $("emp-locs");
  lbox.replaceChildren();
  for (const l of settings.locations || []) {
    const lab = el("label", "check");
    const inp = el("input"); inp.type = "checkbox"; inp.value = l.id; inp.checked = myLocs.has(l.id);
    lab.append(inp, el("span", null, ` ${l.name}`));
    lbox.append(lab);
  }
  $("emp-locs-field").hidden = !(settings.locations || []).length;
  f.hire_date.value = v.hire_date || "";
  f.annual_leave_days.value = v.annual_leave_days ?? "";
  // امتيازات الإجازات (الأنواع المخصصة لموظفين محددين)
  const privTypes = (settings.leave_types || []).filter((t) => t.for_selected && t.active);
  const mine = new Set(v.leave_privileges || []);
  const box = $("emp-privs");
  box.replaceChildren();
  for (const t of privTypes) {
    const lab = el("label", "check");
    const inp = el("input"); inp.type = "checkbox"; inp.value = t.code; inp.checked = mine.has(t.code);
    lab.append(inp, el("span", null, ` ${t.name}` + (t.yearly_limit ? ` (${t.yearly_limit} أيام سنوياً)` : "")));
    box.append(lab);
  }
  $("emp-privs-field").hidden = privTypes.length === 0;
  f.email.value = v.email || "";
  f.mobile.value = v.mobile || "";
  f.annual_leave_days.placeholder = `الافتراضي ${settings.rules.annual_leave_days}`;
  $("emp-balance").hidden = !emp;
  if (emp) loadEmpBalance(emp.id);
  f.querySelector(`[name=allow_mobile][value="${v.allow_mobile ? 1 : 0}"]`).checked = true;
  f.querySelector(`[name=role][value="${v.role}"]`).checked = true;
  f.querySelector('[name=role][value="hr"]').disabled = me.role !== "hr";   // صلاحية المدير يعطيها المدير
  f.querySelector(`[name=scope][value="${v.scope}"]`).checked = true;
  f.active.checked = v.active;
  toggleScope();
  $("emp-dlg").showModal();
}
const fmtDays = (n) => (Math.round(n * 2) / 2).toString();

async function loadEmpBalance(id) {
  try {
    const b = await api(`/api/admin/employees/${id}/balance`);
    $("eb-year").textContent = b.year;
    const stats = $("eb-stats");
    stats.replaceChildren();
    for (const [label, v, cls] of [
      ["الاستحقاق", b.entitlement], ["التعديلات", (b.adjustments > 0 ? "+" : "") + fmtDays(b.adjustments)],
      ["المستخدم", b.used], ["محجوز", b.pending], ["المتاح", b.available, b.available <= 0 ? "is-alert" : "is-main"],
    ]) {
      const s2 = el("div", "eb-stat " + (cls || ""));
      s2.append(el("span", "eb-label", label), el("span", "eb-value", typeof v === "number" ? fmtDays(v) : v));
      stats.append(s2);
    }
    const ul = $("eb-adj");
    ul.replaceChildren(...b.adjustment_items.map((a) => el("li", null,
      `${a.days > 0 ? "+" : ""}${fmtDays(a.days)} يوم — ${a.note}` + (a.created_by_name ? ` (${a.created_by_name})` : ""))));
    $("eb-days").value = ""; $("eb-note").value = "";
  } catch (err) { toast(err.message, true); }
}
$("eb-add").addEventListener("click", async () => {
  const days = Number($("eb-days").value), note = $("eb-note").value.trim();
  if (!days) return formError("emp-error", "أدخل عدد الأيام (موجب للإضافة، سالب للخصم)");
  if (note.length < 2) return formError("emp-error", "اكتب سبب التعديل");
  try {
    await api(`/api/admin/employees/${editingEmp.id}/adjustments`, {
      method: "POST", body: JSON.stringify({ year: Number($("eb-year").textContent), days, note }),
    });
    formError("emp-error");
    toast(`تم تعديل الرصيد ${days > 0 ? "+" : ""}${days} يوم`);
    loadEmpBalance(editingEmp.id);
    employees = await api("/api/admin/employees"); renderEmployees();
  } catch (err) { formError("emp-error", err.message); }
});

const ROLE_HINT = {
  employee: "",
  supervisor: "قائد الفريق يدخل لوحة قائد الفريق: يتابع الحضور والانصراف، ويسجّل الاستراحات بالنيابة، ويفتح المساءلات. لا يطّلع على الطلبات ولا التقارير.",
  manager: "المدير يدخل لوحة التحكم: متابعة حضور من يتبعونه في التسلسل (المدير المباشر)، واعتماد طلباتهم، والتقرير الشهري.",
  hr_specialist: "أخصائي الموارد البشرية: جميع العمليات (الموظفون، الإعدادات، التقارير، التصحيحات) — دون اعتماد الطلبات وقرارات المساءلات.",
  hr: "مدير الموارد البشرية: جميع الصلاحيات، بما فيها الموافقات: اعتماد الطلبات وقرارات المساءلات.",
};
function toggleScope() {
  const role = $("emp-form").querySelector("[name=role]:checked").value;
  $("scope-field").hidden = !["manager", "supervisor"].includes(role);
  $("scope-legend").textContent = role === "supervisor" ? "يتابع قائد الفريق" : "يطّلع المدير على حضور";
  $("scope-dept-label").textContent = role === "supervisor" ? "الصالة (قسمه)" : "فريقه (من يتبعونه)";
  $("role-hint").textContent = ROLE_HINT[role];
  $("role-hint").hidden = !ROLE_HINT[role];
}
for (const r of document.querySelectorAll("#emp-form [name=role]")) r.addEventListener("change", toggleScope);

$("emp-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = {
    code: f.code.value.trim(), name: f.name.value.trim(),
    job_title: f.job_title.value.trim() || null, department: f.department.value.trim() || null,
    role: f.querySelector("[name=role]:checked").value,
    allow_mobile: f.querySelector("[name=allow_mobile]:checked").value === "1",
    scope: f.querySelector("[name=scope]:checked").value,
    shift_id: f.shift_id.value ? Number(f.shift_id.value) : null,
    manager_id: f.manager_id.value ? Number(f.manager_id.value) : null,
    job_level: f.job_level.value || null,
    assignment_enabled: f.assignment_enabled.checked,
    field_staff: f.field_staff.checked,
    location_ids: [...$("emp-locs").querySelectorAll("input:checked")].map((i) => Number(i.value)),
    hire_date: f.hire_date.value || null,
    annual_leave_days: f.annual_leave_days.value === "" ? null : Number(f.annual_leave_days.value),
    leave_privileges: [...$("emp-privs").querySelectorAll("input:checked")].map((i) => i.value),
    email: f.email.value.trim() || null,
    mobile: f.mobile.value.trim() || null,
    odoo_employee_id: editingEmp?.odoo_employee_id ?? null,
    active: editingEmp ? f.active.checked : true,
    pin: f.pin.value.trim() || null,
  };
  if (!/^\d+$/.test(body.code)) return formError("emp-error", "الرقم الوظيفي يتكون من أرقام فقط");
  if (!body.name) return formError("emp-error", "الاسم مطلوب");
  if (!editingEmp && !body.pin) return formError("emp-error", "الرمز السري مطلوب للموظف الجديد");
  if (body.pin && !/^\d{4,12}$/.test(body.pin)) return formError("emp-error", "الرمز السري من 4 إلى 12 رقماً");
  if (body.email && !/^[^@\s]+@[^@\s]+\.[^@\s]+$/.test(body.email)) return formError("emp-error", "صيغة البريد الإلكتروني غير صحيحة");
  try {
    if (editingEmp) await api(`/api/admin/employees/${editingEmp.id}`, { method: "PUT", body: JSON.stringify(body) });
    else await api("/api/admin/employees", { method: "POST", body: JSON.stringify(body) });
    $("emp-dlg").close();
    toast(editingEmp ? "تم حفظ التعديلات" : `تمت إضافة ${body.name}`);
    views.employees();
  } catch (err) { formError("emp-error", err.message); }
});

// ======================================================
// الإعدادات
// ======================================================
let overviewMap = null, overviewLayer = null;

let exitReasons = [];
views.settings = async function loadSettings() {
  try {
    [, exitReasons] = await Promise.all([fetchSettings(), api("/api/admin/exit-reasons")]);
    renderSettings();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
};

function renderSettings() {
  $("r-hours").value = settings.rules.required_hours;
  $("r-break").value = settings.rules.break_limit_minutes;
  $("r-annual").value = settings.rules.annual_leave_days;
  $("rules-form").querySelector(`[name=leave_count_mode][value="${settings.rules.leave_count_mode}"]`).checked = true;
  const days = $("r-days");
  days.replaceChildren();
  // ترتيب الأسبوع السعودي يبدأ بالأحد (ترقيم بايثون: الاثنين=0 … الأحد=6)
  for (const d of [6, 0, 1, 2, 3, 4, 5]) {
    const lab = el("label");
    const inp = el("input"); inp.type = "checkbox"; inp.value = d; inp.checked = settings.rules.work_days.includes(d);
    lab.append(inp, el("span", null, WEEKDAYS[d]));
    days.append(lab);
  }
  loadOdoo();
  renderShifts();
  renderLeaveTypes();
  renderLevels();
  const af = $("absence-form");
  for (const k of ["cutoff_minutes", "fixed_total", "default_mode"]) af[k].value = settings.absence[k];
  renderHolidays();
  renderNotify();
  renderReasons();
  renderLocations();
  renderDevices();
}

function listItem(title, meta, actions = [], badge = null) {
  const li = el("li", "s-item");
  const info = el("div", "s-info");
  const t = el("div", "s-title", title);
  if (badge) t.append(" ", el("span", "tag", badge));
  info.append(t, el("div", "s-meta", meta));
  const acts = el("div", "s-actions");
  for (const [label, fn, cls] of actions) {
    const b = el("button", "btn btn-ghost btn-sm" + (cls ? " " + cls : ""), label);
    b.addEventListener("click", fn);
    acts.append(b);
  }
  li.append(info, acts);
  return li;
}

// ---------- قواعد الدوام ----------
$("rules-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const work_days = [...$("r-days").querySelectorAll("input:checked")].map((i) => Number(i.value));
  if (!work_days.length) return toast("اختر يوم دوام واحد على الأقل", true);
  const body = {
    required_hours: Number($("r-hours").value), break_limit_minutes: Number($("r-break").value), work_days,
    annual_leave_days: Number($("r-annual").value),
    leave_count_mode: $("rules-form").querySelector("[name=leave_count_mode]:checked").value,
  };
  if (!(body.annual_leave_days >= 0 && body.annual_leave_days <= 90)) return toast("رصيد الإجازة بين 0 و 90 يوماً", true);
  if (!(body.required_hours >= 1 && body.required_hours <= 24)) return toast("ساعات العمل بين 1 و 24", true);
  if (!(body.break_limit_minutes >= 0 && body.break_limit_minutes <= 240)) return toast("حد الاستراحة بين 0 و 240 دقيقة", true);
  try {
    await api("/api/admin/rules", { method: "PUT", body: JSON.stringify(body) });
    toast(`تم الحفظ: ${body.required_hours} ساعات عمل · استراحة ${body.break_limit_minutes} دقيقة`);
    views.settings();
  } catch (err) { toast(err.message, true); }
});

// ---------- أسباب الخروج ----------
function renderReasons() {
  const ul = $("reason-list");
  ul.replaceChildren();
  for (const r of exitReasons) {
    const actions = [["تعديل", () => openReason(r)]];
    if (!r.is_default) actions.push(["حذف", () => deleteReason(r), "danger"]);
    const meta = `تنبيه بعد ${r.alert_minutes} دقيقة · ` + (r.counts_as_work ? "مهمة عمل، لا تُخصم" : "تُخصم من ساعات العمل");
    ul.append(listItem(r.name, meta, actions, r.is_default ? "افتراضي" : null));
  }
}
let editingReason = null;
function openReason(r) {
  editingReason = r;
  const f = $("reason-form");
  f.reset(); formError("reason-error");
  $("reason-dlg-title").textContent = r ? `تعديل: ${r.name}` : "سبب خروج جديد";
  f.name.value = r?.name || ""; f.alert_minutes.value = r?.alert_minutes ?? 15;
  f.counts_as_work.checked = !!r?.counts_as_work; f.is_default.checked = !!r?.is_default;
  f.is_default.disabled = !!r?.is_default;
  $("reason-edit-dlg").showModal();
}
$("reason-add").addEventListener("click", () => openReason(null));
$("reason-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = { name: f.name.value.trim(), alert_minutes: Number(f.alert_minutes.value),
                 counts_as_work: f.counts_as_work.checked, is_default: f.is_default.checked };
  if (!body.name) return formError("reason-error", "أدخل اسم السبب");
  if (!(body.alert_minutes >= 1)) return formError("reason-error", "يجب أن يكون وقت التنبيه دقيقة واحدة على الأقل");
  try {
    await api(editingReason ? `/api/admin/exit-reasons/${editingReason.id}` : "/api/admin/exit-reasons",
      { method: editingReason ? "PUT" : "POST", body: JSON.stringify(body) });
    $("reason-edit-dlg").close(); toast("تم الحفظ"); views.settings();
  } catch (err) { formError("reason-error", err.message); }
});
async function deleteReason(r) {
  if (!(await confirmDialog("حذف السبب", `حذف "${r.name}"؟ تبقى الحركات السابقة مسجلة بالسبب نفسه.`, "حذف"))) return;
  try { await api(`/api/admin/exit-reasons/${r.id}`, { method: "DELETE" }); toast("تم الحذف"); views.settings(); }
  catch (err) { toast(err.message, true); }
}

// ---------- الإشعارات ----------
function renderNotify() {
  const n = settings.rules.notify, f = $("notify-form");
  for (const k of ["requests", "absent", "break_over", "forgot_checkout"]) f[k].checked = n[k];
  f.absent_after_minutes.value = n.absent_after_minutes;
  f.forgot_after_hours.value = n.forgot_after_hours;
  $("n-email-status").textContent = settings.email_enabled
    ? "تظهر الإشعارات داخل النظام (الجرس)، وتُرسل بالبريد الإلكتروني للموظفين الذين لديهم بريد مسجل."
    : "تظهر الإشعارات داخل النظام (الجرس). البريد الإلكتروني غير مفعّل — يُفعَّل بضبط إعدادات SMTP على الخادم.";
}
$("notify-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = {
    requests: f.requests.checked, absent: f.absent.checked, break_over: f.break_over.checked,
    forgot_checkout: f.forgot_checkout.checked,
    absent_after_minutes: Number(f.absent_after_minutes.value), forgot_after_hours: Number(f.forgot_after_hours.value),
  };
  try { await api("/api/admin/notifications", { method: "PUT", body: JSON.stringify(body) }); toast("تم حفظ إعدادات الإشعارات"); views.settings(); }
  catch (err) { toast(err.message, true); }
});
// أرقام داخل خيار الإشعار: الضغط عليها ما يقلب الخيار
for (const i of document.querySelectorAll("#notify-form .inline-num")) i.addEventListener("click", (e) => e.preventDefault());

// ---------- العطل الرسمية ----------
function renderHolidays() {
  const ul = $("hol-list");
  ul.replaceChildren();
  if (!settings.holidays.length) ul.append(el("li", "s-empty", "لا توجد عطل رسمية مسجلة."));
  // تجميع الأيام المتتالية بنفس الاسم في سطر واحد
  const groups = [];
  for (const h of settings.holidays) {
    const g = groups[groups.length - 1];
    const prev = g && new Date(g.items[g.items.length - 1].date + "T00:00:00Z");
    if (g && g.name === h.name && (new Date(h.date + "T00:00:00Z") - prev) === 86400000) g.items.push(h);
    else groups.push({ name: h.name, items: [h] });
  }
  for (const g of groups) {
    const first = g.items[0].date, last = g.items[g.items.length - 1].date;
    const when = g.items.length === 1 ? fmtShortDate(first) : `${fmtShortDate(first)} ← ${fmtShortDate(last)} · ${g.items.length} أيام`;
    ul.append(listItem(g.name, when, [["حذف", () => deleteHolidays(g), "danger"]]));
  }
}
async function deleteHolidays(g) {
  if (!(await confirmDialog("حذف العطلة", `حذف "${g.name}" (${g.items.length} ${g.items.length === 1 ? "يوم" : "أيام"})؟`, "حذف"))) return;
  try {
    const seen = new Set();   // عطلة أودو سجل واحد لكل أيامها: حذف يوم يحذفها كلها
    for (const h of g.items) {
      if (h.odoo_id && seen.has(h.odoo_id)) continue;
      if (h.odoo_id) seen.add(h.odoo_id);
      await api(`/api/admin/holidays/${h.id}`, { method: "DELETE" });
    }
    toast("تم الحذف"); views.settings();
  } catch (err) { toast(err.message, true); }
}
$("hol-add").addEventListener("click", () => {
  const f = $("hol-form"); f.reset(); formError("hol-error"); f.days.value = 1;
  $("hol-dlg").showModal();
});
$("hol-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = { name: f.name.value.trim(), date: f.date.value, days: Number(f.days.value) || 1 };
  if (!body.name || !body.date) return formError("hol-error", "الاسم والتاريخ مطلوبان");
  try {
    const r = await api("/api/admin/holidays", { method: "POST", body: JSON.stringify(body) });
    $("hol-dlg").close(); toast(`تمت إضافة ${r.added} ${r.added === 1 ? "يوم" : "أيام"}`); views.settings();
  } catch (err) { formError("hol-error", err.message); }
});

// ---------- الورديات ----------
function renderShifts() {
  const ul = $("shift-list");
  ul.replaceChildren();
  for (const s of settings.shifts) {
    const actions = [["تعديل", () => openShift(s)]];
    if (!s.is_default) actions.push(["حذف", () => deleteShift(s), "danger"]);
    ul.append(listItem(s.name, `تبدأ ${s.start_time} · سماح ${s.grace_minutes} دقيقة`, actions, s.is_default ? "افتراضية" : null));
  }
}
let editingShift = null;
function openShift(s) {
  editingShift = s;
  const f = $("shift-form");
  f.reset(); formError("shift-error");
  $("shift-dlg-title").textContent = s ? "تعديل وردية" : "وردية جديدة";
  f.name.value = s?.name || ""; f.start_time.value = s?.start_time || "08:00";
  f.grace_minutes.value = s?.grace_minutes ?? 15; f.is_default.checked = !!s?.is_default;
  f.is_default.disabled = !!s?.is_default;   // لازم تبقى وردية افتراضية وحدة
  $("shift-dlg").showModal();
}
$("shift-add").addEventListener("click", () => openShift(null));
$("shift-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = { name: f.name.value.trim(), start_time: f.start_time.value, grace_minutes: Number(f.grace_minutes.value), is_default: f.is_default.checked };
  if (!body.name || !body.start_time) return formError("shift-error", "الاسم ووقت البداية مطلوبان");
  try {
    await api(editingShift ? `/api/admin/shifts/${editingShift.id}` : "/api/admin/shifts",
      { method: editingShift ? "PUT" : "POST", body: JSON.stringify(body) });
    $("shift-dlg").close(); toast("تم حفظ الوردية"); views.settings();
  } catch (err) { formError("shift-error", err.message); }
});
async function deleteShift(s) {
  if (!(await confirmDialog("حذف الوردية", `حذف "${s.name}"؟ سيُنقل موظفوها إلى الوردية الافتراضية.`, "حذف"))) return;
  try { await api(`/api/admin/shifts/${s.id}`, { method: "DELETE" }); toast("تم الحذف"); views.settings(); }
  catch (err) { toast(err.message, true); }
}

// ---------- مواقع العمل ----------
function tiles() {
  return L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", { maxZoom: 19, attribution: "© OpenStreetMap" });
}
const brandCircle = (lat, lng, r) => L.circle([lat, lng], { radius: r, color: "#0C527F", weight: 2, fillColor: "#0C527F", fillOpacity: 0.12 });

function renderLocations() {
  const ul = $("loc-list");
  ul.replaceChildren();
  if (!settings.locations.length) ul.append(el("li", "s-empty", "لا توجد مواقع — البصمة من الجوال متوقفة حتى تضيف موقعاً."));
  for (const l of settings.locations) {
    ul.append(listItem(l.name, `نطاق ${Math.round(l.radius_m)} م · ${l.lat.toFixed(5)}, ${l.lng.toFixed(5)}`,
      [["عرض", () => overviewMap && overviewMap.fitBounds(L.latLng(l.lat, l.lng).toBounds(l.radius_m * 2.4), { maxZoom: 17 })],
       ["تعديل", () => openLocation(l)], ["حذف", () => deleteLocation(l), "danger"]]));
  }
  if (!hasMap()) { $("loc-map").textContent = "تعذّر تحميل الخريطة"; return; }
  if (!overviewMap) {
    overviewMap = L.map("loc-map", { scrollWheelZoom: false }).setView(DEFAULT_CENTER, 11);
    tiles().addTo(overviewMap);
    overviewLayer = L.layerGroup().addTo(overviewMap);
  }
  overviewLayer.clearLayers();
  const bounds = [];
  for (const l of settings.locations) {
    const c = brandCircle(l.lat, l.lng, l.radius_m).addTo(overviewLayer);
    L.marker([l.lat, l.lng]).bindTooltip(l.name, { permanent: true, direction: "top", offset: [-15, -12] }).addTo(overviewLayer);
    bounds.push(c.getBounds());
  }
  setTimeout(() => {
    overviewMap.invalidateSize();
    if (bounds.length) overviewMap.fitBounds(bounds.reduce((a, b) => a.extend(b)), { maxZoom: 16, padding: [20, 20] });
  }, 50);
}

let pickMap = null, pickMarker = null, pickCircle = null, editingLoc = null;
function setPick(lat, lng, pan = true) {
  const f = $("loc-form");
  f.lat.value = lat.toFixed(6); f.lng.value = lng.toFixed(6);
  if (!pickMap) return;
  const r = Number(f.radius_m.value) || 150;
  if (!pickMarker) {
    pickMarker = L.marker([lat, lng], { draggable: true }).addTo(pickMap);
    pickMarker.on("dragend", () => { const p = pickMarker.getLatLng(); setPick(p.lat, p.lng, false); });
    pickCircle = brandCircle(lat, lng, r).addTo(pickMap);
  }
  pickMarker.setLatLng([lat, lng]); pickCircle.setLatLng([lat, lng]); pickCircle.setRadius(r);
  if (pan) pickMap.fitBounds(pickCircle.getBounds(), { maxZoom: 17, padding: [30, 30] });
}

function openLocation(l) {
  editingLoc = l;
  const f = $("loc-form");
  f.reset(); formError("loc-error"); $("loc-paste").value = "";
  $("loc-dlg-title").textContent = l ? `تعديل: ${l.name}` : "موقع عمل جديد";
  f.name.value = l?.name || ""; f.radius_m.value = l?.radius_m ?? 150;
  $("loc-dlg").showModal();
  if (hasMap()) {
    if (!pickMap) {
      pickMap = L.map("loc-pick-map").setView(DEFAULT_CENTER, 11);
      tiles().addTo(pickMap);
      pickMap.on("click", (e) => setPick(e.latlng.lat, e.latlng.lng, false));
    }
    if (pickMarker) { pickMarker.remove(); pickCircle.remove(); pickMarker = pickCircle = null; }
    setTimeout(() => {
      pickMap.invalidateSize();
      if (l) setPick(l.lat, l.lng);
      else pickMap.setView(settings.locations[0] ? [settings.locations[0].lat, settings.locations[0].lng] : DEFAULT_CENTER, 12);
    }, 50);
  } else {
    $("loc-pick-map").textContent = "تعذّر تحميل الخريطة — أدخل الإحداثيات يدوياً";
    if (l) { f.lat.value = l.lat; f.lng.value = l.lng; }
  }
}
$("loc-add").addEventListener("click", () => openLocation(null));
$("loc-form").radius_m.addEventListener("input", (ev) => { if (pickCircle) pickCircle.setRadius(Number(ev.target.value) || 0); });
for (const n of ["lat", "lng"]) {
  $("loc-form")[n].addEventListener("change", () => {
    const f = $("loc-form"), lat = Number(f.lat.value), lng = Number(f.lng.value);
    if (f.lat.value && f.lng.value && Math.abs(lat) <= 90 && Math.abs(lng) <= 180) setPick(lat, lng);
  });
}

/** يستخرج الإحداثيات من رابط قوقل ماب أو نص "lat, lng". */
function parseCoords(text) {
  const pin = text.match(/!3d(-?\d+\.\d+)!4d(-?\d+\.\d+)/);          // مكان الدبوس في الرابط
  if (pin) return [Number(pin[1]), Number(pin[2])];
  const m = text.match(/(-?\d{1,2}\.\d+)\s*,\s*(-?\d{1,3}\.\d+)/);   // @lat,lng أو q=lat,lng أو نص عادي
  return m ? [Number(m[1]), Number(m[2])] : null;
}
$("loc-paste").addEventListener("input", (ev) => {
  const v = ev.target.value.trim();
  if (!v) return formError("loc-error");
  const c = parseCoords(v);
  if (c && Math.abs(c[0]) <= 90 && Math.abs(c[1]) <= 180) { formError("loc-error"); setPick(c[0], c[1]); }
  else if (/goo\.gl|maps\.app/.test(v)) formError("loc-error", "الرابط المختصر لا يحتوي على إحداثيات — افتحه في المتصفح وانسخ الرابط الكامل من شريط العنوان");
  else formError("loc-error", "تعذّرت قراءة الإحداثيات من هذا النص");
});
$("loc-here").addEventListener("click", () => {
  if (!navigator.geolocation) return formError("loc-error", "المتصفح لا يدعم تحديد الموقع");
  $("loc-here").disabled = true;
  navigator.geolocation.getCurrentPosition(
    (p) => { $("loc-here").disabled = false; formError("loc-error"); setPick(p.coords.latitude, p.coords.longitude); },
    () => { $("loc-here").disabled = false; formError("loc-error", "تعذّر تحديد موقعك — تأكد من إذن الموقع"); },
    { enableHighAccuracy: true, timeout: 15000 },
  );
});
$("loc-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = { name: f.name.value.trim(), lat: Number(f.lat.value), lng: Number(f.lng.value), radius_m: Number(f.radius_m.value) };
  if (!body.name) return formError("loc-error", "اسم الموقع مطلوب");
  if (!f.lat.value || !f.lng.value) return formError("loc-error", "حدد المكان على الخريطة");
  if (!(body.radius_m >= 20 && body.radius_m <= 5000)) return formError("loc-error", "نصف القطر بين 20 و 5000 متر");
  try {
    await api(editingLoc ? `/api/admin/locations/${editingLoc.id}` : "/api/admin/locations",
      { method: editingLoc ? "PUT" : "POST", body: JSON.stringify(body) });
    $("loc-dlg").close(); toast("تم حفظ الموقع"); views.settings();
  } catch (err) { formError("loc-error", err.message); }
});
async function deleteLocation(l) {
  if (!(await confirmDialog("حذف الموقع", `حذف "${l.name}"؟ لن يتمكن أحد بعد ذلك من تسجيل البصمة من الجوال داخل هذا النطاق.`, "حذف"))) return;
  try { await api(`/api/admin/locations/${l.id}`, { method: "DELETE" }); toast("تم الحذف"); views.settings(); }
  catch (err) { toast(err.message, true); }
}

// ---------- أجهزة البصمة ----------
function renderDevices() {
  const ul = $("dev-list");
  ul.replaceChildren();
  if (!settings.devices.length) ul.append(el("li", "s-empty", "لا توجد أجهزة مسجلة."));
  for (const d of settings.devices) {
    const actions = [["تعديل", () => openDevice(d)], ["رمز جديد", () => resetDevice(d)]];
    actions.push(d.active ? ["إيقاف", () => toggleDevice(d, false), "danger"] : ["تفعيل", () => toggleDevice(d, true)]);
    const li = listItem(d.name, d.location_name ? `📍 ${d.location_name}` : "بدون موقع", actions, d.active ? null : "موقوف");
    if (!d.active) li.classList.add("is-off");
    ul.append(li);
  }
}
let editingDev = null;
function openDevice(d) {
  editingDev = d;
  const f = $("dev-form");
  f.reset(); formError("dev-error");
  $("dev-dlg-title").textContent = d ? "تعديل جهاز" : "جهاز بصمة جديد";
  f.location_id.replaceChildren(el("option", null, "— بدون موقع —"));
  f.location_id.firstChild.value = "";
  for (const l of settings.locations) { const o = el("option", null, l.name); o.value = l.id; f.location_id.append(o); }
  f.name.value = d?.name || "";
  f.location_id.value = d?.location_id ?? (settings.locations[0]?.id ?? "");
  $("dev-dlg").showModal();
}
$("dev-add").addEventListener("click", () => openDevice(null));
$("dev-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = { name: f.name.value.trim(), location_id: f.location_id.value ? Number(f.location_id.value) : null, active: editingDev ? !!editingDev.active : true };
  if (!body.name) return formError("dev-error", "اسم الجهاز مطلوب");
  try {
    if (editingDev) {
      await api(`/api/admin/devices/${editingDev.id}`, { method: "PUT", body: JSON.stringify(body) });
      $("dev-dlg").close(); toast("تم الحفظ");
    } else {
      const r = await api("/api/admin/devices", { method: "POST", body: JSON.stringify(body) });
      $("dev-dlg").close(); showToken(r.setup_token);
    }
    views.settings();
  } catch (err) { formError("dev-error", err.message); }
});
async function resetDevice(d) {
  if (!(await confirmDialog("رمز تفعيل جديد", `الجهاز "${d.name}" سيتوقف فوراً حتى تفعّله بالرمز الجديد.`, "إصدار رمز"))) return;
  try { showToken((await api(`/api/admin/devices/${d.id}/reset`, { method: "POST" })).setup_token); views.settings(); }
  catch (err) { toast(err.message, true); }
}
async function toggleDevice(d, active) {
  const ok = active
    ? await confirmDialog("تفعيل الجهاز", `تفعيل "${d.name}"؟ سيعود للعمل برمزه السابق نفسه.`, "تفعيل")
    : await confirmDialog("إيقاف الجهاز", `إيقاف "${d.name}"؟ لن يتمكن أحد بعد ذلك من تسجيل البصمة منه.`, "إيقاف");
  if (!ok) return;
  try {
    await api(`/api/admin/devices/${d.id}`, { method: "PUT", body: JSON.stringify({ name: d.name, location_id: d.location_id, active }) });
    toast(active ? "تم التفعيل" : "تم الإيقاف"); views.settings();
  } catch (err) { toast(err.message, true); }
}
function showToken(tok) {
  const link = `${location.origin}/kiosk?setup=${encodeURIComponent(tok)}`;
  $("token-link").textContent = link;
  $("token-code").textContent = tok;
  $("token-dlg").showModal();
}
$("token-copy").addEventListener("click", async () => {
  try { await navigator.clipboard.writeText($("token-link").textContent); toast("تم نسخ الرابط"); }
  catch { toast("تعذّر النسخ — حدد الرابط وانسخه يدوياً", true); }
});

// ---------- الربط مع أودو ----------
const SYNC_KIND = { employees: "الموظفين", holidays: "العطل", attendance: "الحضور", schedule: "جدول الدوام" };
let odooState = null;

async function loadOdoo() {
  try { odooState = await api("/api/admin/odoo"); renderOdoo(); } catch (err) { if (err.status !== 401) toast(err.message, true); }
}

function renderOdoo() {
  const s = odooState, f = $("odoo-form");
  const lastErr = s.log.find((l) => l.kind === "employees");
  const ok = s.enabled && (!lastErr || lastErr.ok);
  $("odoo-badge").className = "badge " + (!s.enabled ? "absent" : ok ? "working" : "left_short");
  $("odoo-badge").textContent = !s.enabled ? "غير مربوط" : ok ? "مربوط" : "توجد مشكلة";
  if (document.activeElement?.form !== f) {
    f.url.value = s.url || ""; f.db.value = s.db || ""; f.user.value = s.user || "";
    f.api_key.value = "";
    f.api_key.placeholder = s.has_key ? "محفوظ — اتركه فارغاً لإبقائه" : "";
  }
  $("odoo-sync").hidden = $("odoo-off").hidden = !s.enabled;
  const info = $("odoo-info");
  info.replaceChildren();
  if (s.enabled) {
    const item = (label, value) => { const sp = el("span", null, label + " "); sp.append(el("strong", null, value)); return sp; };
    info.append(
      item("آخر مزامنة:", s.last_sync ? `${fmtShortDate(s.last_sync.slice(0, 10))} ${fmtTime(new Date(s.last_sync))}` : "لم تتم بعد"),
      item("الموظفون المربوطون:", String(s.linked_employees)),
      item("فترات حضور مفتوحة في أودو:", String(s.open_attendances)));
  }
  const ul = $("odoo-log");
  ul.replaceChildren();
  for (const l of s.log.slice(0, 12)) {
    const li = el("li", l.ok ? "" : "is-err");
    li.append(el("span", null, l.ok ? "✓" : "⚠"), el("time", null, `${SYNC_KIND[l.kind] || l.kind} · ${fmtTime(new Date(l.ts))}`), el("span", null, l.message || ""));
    ul.append(li);
  }
}

function odooBody() {
  const f = $("odoo-form");
  return { url: f.url.value.trim(), db: f.db.value.trim(), user: f.user.value.trim(), api_key: f.api_key.value.trim() || null };
}

$("odoo-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  formError("odoo-error");
  const btn = ev.submitter; btn.disabled = true; btn.textContent = "جارٍ الاختبار…";
  try {
    odooState = await api("/api/admin/odoo", { method: "PUT", body: JSON.stringify(odooBody()) });
    renderOdoo();
    toast("تم الربط — جارٍ تنفيذ المزامنة الأولى…");
    await runOdooSync();
  } catch (err) { formError("odoo-error", err.message); }
  finally { btn.disabled = false; btn.textContent = "حفظ واختبار"; }
});

async function runOdooSync() {
  const b = $("odoo-sync"); b.disabled = true; b.textContent = "جارٍ المزامنة…";
  try {
    const r = await api("/api/admin/odoo/sync", { method: "POST" });
    odooState = r; renderOdoo();
    const failed = Object.values(r.result || {}).some((x) => x && x.error) || (r.result?.schedule?.lunch > 0);
    toast(r.result?.skipped || (failed ? "تمت المزامنة مع وجود تنبيهات — راجع السجل" : "تمت المزامنة"), failed);
    if (!failed) views.settings();
  } catch (err) { toast(err.message, true); }
  finally { b.disabled = false; b.textContent = "مزامنة الآن"; }
}
$("odoo-sync").addEventListener("click", runOdooSync);

$("odoo-off").addEventListener("click", async () => {
  if (!(await confirmDialog("فك الربط", "ستتوقف المزامنة مع أودو، وتبقى البيانات الموجودة في المنصة. هل أنت متأكد؟", "فك الربط"))) return;
  try { odooState = await api("/api/admin/odoo", { method: "DELETE" }); renderOdoo(); toast("تم فك الربط"); }
  catch (err) { toast(err.message, true); }
});


// ---------- أنواع الإجازات ----------
function leaveTypeMeta(t) {
  const parts = [];
  parts.push(t.deduct_percent >= 100 ? "تُخصم من الراتب" : t.deduct_percent > 0 ? `خصم ${t.deduct_percent}%` : "مدفوعة");
  if (t.uses_annual) parts.push("من رصيد السنوية");
  else if (t.yearly_limit != null) parts.push(`${t.yearly_limit} أيام سنوياً`);
  if (t.notice_days) parts.push(`إشعار مسبق ${t.notice_days} أيام`);
  parts.push(t.needs_approval ? "تحتاج اعتماد" : "اعتماد تلقائي");
  if (t.needs_attachment) parts.push("مرفق مطلوب");
  if (t.for_selected) parts.push(`امتياز لـ ${t.privileged_count} موظف`);
  return parts.join(" · ");
}
function renderLeaveTypes() {
  const ul = $("lt-list");
  ul.replaceChildren();
  for (const t of settings.leave_types || []) {
    ul.append(listItem(t.name, leaveTypeMeta(t), [["تعديل", () => openLeaveType(t)]], t.active ? null : "موقوف"));
  }
}
function openLeaveType(t) {
  const d = inqDialog();
  const f = el("form", "inq-create");
  f.append(el("h2", null, t ? `تعديل: ${t.name}` : "نوع إجازة جديد"));
  const field = (label, name, value, type = "text", attrs = {}) => {
    const l = el("label", "field");
    const i = el("input"); i.name = name; i.type = type; i.value = value ?? "";
    Object.assign(i, attrs);
    l.append(el("span", null, label), i);
    f.append(l);
    return i;
  };
  const check = (label, name, checked) => {
    const l = el("label", "check");
    const i = el("input"); i.type = "checkbox"; i.name = name; i.checked = checked;
    l.append(i, el("span", null, ` ${label}`));
    f.append(l);
    return i;
  };
  const v = t || { name: "", deduct_percent: 0, yearly_limit: null, notice_days: 0, needs_approval: true,
                   needs_attachment: false, for_selected: false, active: true, uses_annual: false };
  field("اسم الإجازة", "name", v.name, "text", { required: true, maxLength: 60 });
  field("الخصم من الراتب (%): 0 = مدفوعة، 100 = تُخصم كاملة", "deduct_percent", v.deduct_percent, "number", { min: 0, max: 100, step: 5 });
  if (!v.uses_annual) field("الرصيد السنوي (أيام) — اتركه فارغاً إن لم يكن له حد", "yearly_limit", v.yearly_limit, "number", { min: 0, max: 366, step: 0.5 });
  else f.append(el("p", "muted small", "رصيدها من رصيد الإجازة السنوية للموظف (الإعدادات وملف الموظف)."));
  field("الإشعار المسبق (أيام)", "notice_days", v.notice_days, "number", { min: 0, max: 90 });
  check("تحتاج اعتماد (المدير المباشر ثم الموارد البشرية)", "needs_approval", v.needs_approval);
  check("يلزم إرفاق مستند (مثل التقرير الطبي)", "needs_attachment", v.needs_attachment);
  check("امتياز لموظفين محددين (يُفعَّل من ملف الموظف)", "for_selected", v.for_selected);
  check("فعّال", "active", v.active);
  const err = el("p", "form-error"); err.hidden = true;
  const acts = el("div", "dialog-actions");
  const back = el("button", "btn btn-ghost", "رجوع"); back.type = "button"; back.addEventListener("click", () => d.close());
  acts.append(back, el("button", "btn btn-secondary", "حفظ"));
  f.append(err, acts);
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = {
      name: f.name.value.trim(), deduct_percent: Number(f.deduct_percent.value || 0),
      yearly_limit: f.yearly_limit && f.yearly_limit.value !== "" ? Number(f.yearly_limit.value) : null,
      notice_days: Number(f.notice_days.value || 0), needs_approval: f.needs_approval.checked,
      needs_attachment: f.needs_attachment.checked, for_selected: f.for_selected.checked, active: f.active.checked,
    };
    try {
      await api(t ? `/api/admin/leave-types/${t.code}` : "/api/admin/leave-types", { method: t ? "PUT" : "POST", body: JSON.stringify(body) });
      d.close(); toast("تم الحفظ"); views.settings();
    } catch (e2) { err.textContent = e2.message; err.hidden = false; }
  });
  d.append(f);
  d.showModal();
}
$("lt-add").addEventListener("click", () => openLeaveType(null));

$("absence-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  try {
    await api("/api/admin/absence-settings", { method: "PUT", body: JSON.stringify({
      cutoff_minutes: Number(f.cutoff_minutes.value), fixed_total: Number(f.fixed_total.value), default_mode: f.default_mode.value }) });
    toast("تم حفظ إعدادات الغياب");
  } catch (e) { toast(e.message, true); }
});

// ---------- مستويات الانتداب ----------
function renderLevels() {
  const ul = $("lvl-list");
  ul.replaceChildren();
  for (const l of settings.assignment_levels || []) {
    ul.append(listItem(l.name, `${l.daily_allowance} ريال في اليوم`, [["تعديل", () => openLevel(l)]], l.active ? null : "موقوف"));
  }
}
function openLevel(l) {
  const d = inqDialog();
  const f = el("form", "inq-create");
  f.append(el("h2", null, l ? `تعديل: ${l.name}` : "مستوى انتداب جديد"));
  const mk = (label, name, value, type, attrs = {}) => {
    const lab = el("label", "field"); const i = el("input"); i.name = name; i.type = type; i.value = value ?? ""; Object.assign(i, attrs);
    lab.append(el("span", null, label), i); f.append(lab); return i;
  };
  mk("اسم المستوى (مثل: مدير، موظف، عامل)", "name", l?.name, "text", { required: true, maxLength: 60 });
  mk("البدل اليومي (ريال)", "daily_allowance", l?.daily_allowance ?? 0, "number", { min: 0, step: 5, required: true });
  const chk = el("label", "check"); const ci = el("input"); ci.type = "checkbox"; ci.name = "active"; ci.checked = l ? l.active : true;
  chk.append(ci, el("span", null, " فعّال")); f.append(chk);
  const err = el("p", "form-error"); err.hidden = true;
  const acts = el("div", "dialog-actions");
  const back = el("button", "btn btn-ghost", "رجوع"); back.type = "button"; back.addEventListener("click", () => d.close());
  acts.append(back, el("button", "btn btn-secondary", "حفظ")); f.append(err, acts);
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = { name: f.name.value.trim(), daily_allowance: Number(f.daily_allowance.value), active: f.active.checked };
    try {
      await api(l ? `/api/admin/assignment-levels/${l.code}` : "/api/admin/assignment-levels", { method: l ? "PUT" : "POST", body: JSON.stringify(body) });
      d.close(); toast("تم الحفظ"); views.settings();
    } catch (e2) { err.textContent = e2.message; err.hidden = false; }
  });
  d.append(f); d.showModal();
}
$("al-lvl-add").addEventListener("click", () => openLevel(null));
