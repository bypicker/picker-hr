"use strict";
// الطلبات (اعتماد/رفض) والتقرير الشهري — للمدراء والموارد البشرية

// ======================================================
// الطلبات
// ======================================================
let reqFilter = "pending";
const fmtBal = (n) => (Math.round(n * 2) / 2).toString();
let reqData = null;
let deciding = null;

async function refreshPendingBadge() {
  try {
    const r = await api("/api/admin/leaves?status=pending");
    const b = $("pending-badge");
    b.textContent = r.pending_count;
    b.hidden = !r.pending_count;
    return r;
  } catch { return null; }
}
window.refreshPendingBadge = refreshPendingBadge;

views.requests = async function loadRequests() {
  try {
    reqData = await api(`/api/admin/leaves?status=${reqFilter}`);
    attData = await api(`/api/admin/attendance-requests?status=${reqFilter}`);
    const b = $("pending-badge");
    asgData = await api(`/api/admin/assignments?status=${reqFilter}`);
    const total = reqData.pending_count + attData.pending_count + asgData.pending_count;
    b.textContent = total; b.hidden = !total;
    renderAdminRequests();
    renderAttRequests();
    renderAssignments();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
};

for (const c of document.querySelectorAll("[data-req-filter]")) {
  c.addEventListener("click", () => {
    reqFilter = c.dataset.reqFilter;
    for (const x of document.querySelectorAll("[data-req-filter]")) x.classList.toggle("is-active", x === c);
    views.requests();
  });
}

function renderAdminRequests() {
  $("req-scope").textContent = isHR(me) || me.scope === "all" ? "كل الشركة" : "فريقك: من يتبعونك في التسلسل";
  const box = $("admin-req-list");
  box.replaceChildren();
  const list = reqData.requests;
  $("admin-req-empty").hidden = list.length > 0;
  $("admin-req-empty").textContent = reqFilter === "pending" ? "لا توجد طلبات بانتظار الاعتماد 👌" : "لا توجد طلبات.";
  for (const r of list) {
    const card = el("article", "card req-card" + (r.status === "pending" ? " is-pending" : ""));
    const top = el("div", "req-top");
    const who = el("div");
    who.append(el("div", "emp-name", r.employee_name), el("div", "emp-meta", [r.employee_code, r.department].filter(Boolean).join(" · ")));
    top.append(who, el("span", "status " + r.status, r.status_label));
    const what = el("div", "req-what");
    what.append(el("strong", null, r.type_label), " · ", requestText(r));
    card.append(top, what);
    if (r.reason) card.append(el("p", "req-reason", `"${r.reason}"`));
    if (r.balance_before !== undefined) {
      const after = r.balance_before - r.days;
      card.append(el("p", "req-balance" + (after < 0 ? " alert-text" : ""),
        `الرصيد المتاح ${fmtBal(r.balance_before)} يوم ← بعد الاعتماد ${fmtBal(after)}`));
    }
    if (r.deduct_percent) {
      card.append(el("p", "req-meta", r.deduct_percent >= 100 ? "تُخصم أيامها من الراتب" : `يُخصم ${r.deduct_percent}% من أجر أيامها`));
    }
    if (r.manager_decided_by_name) {
      card.append(el("p", "req-meta", `✓ وافق المدير المباشر: ${r.manager_decided_by_name}` + (r.manager_note ? ` — ${r.manager_note}` : "")));
    }
    if (r.status !== "pending" && r.decided_by_name) {
      card.append(el("p", "req-meta", `${r.status_label} بواسطة ${r.decided_by_name}` + (r.decision_note ? ` — ${r.decision_note}` : "")));
    }
    if (r.attachments && r.attachments.length) {
      const files = el("div", "req-files");
      for (const a of r.attachments) {
        const b = el("button", "btn btn-ghost btn-sm", `📎 ${a.filename}`);
        b.type = "button";
        b.addEventListener("click", () => openAttachment(a));
        files.append(b);
      }
      card.append(files);
    } else if (r.needs_attachment && r.status === "pending") {
      card.append(el("p", "req-meta alert-text", "⚠️ لم يُرفق المستند المطلوب بعد"));
    }
    const acts = el("div", "req-actions");
    if (r.status === "pending") {
      if (r.is_mine) acts.append(el("span", "muted small", "طلبك — يعتمده شخص آخر"));
      else if (!r.can_decide) acts.append(el("span", "muted small", r.status_label));
      else {
        const b = el("button", "btn btn-secondary btn-sm", r.stage === "manager" && !r.final ? "مراجعة (المدير المباشر)" : "مراجعة");
        b.addEventListener("click", () => openDecision(r));
        acts.append(b);
      }
    }
    if (isHR(me) && (r.status === "approved" || r.status === "pending")) {
      const x = el("button", "btn btn-ghost btn-sm danger", "إلغاء");
      x.addEventListener("click", () => revoke(r));
      acts.append(x);
    }
    if (acts.childNodes.length) card.append(acts);
    box.append(card);
  }
}

function openDecision(r) {
  deciding = r;
  $("decide-title").textContent = `${r.type_label} — ${r.employee_name}`;
  const info = $("decide-info");
  info.replaceChildren(el("p", null, requestText(r)));
  if (r.reason) info.append(el("p", "req-reason", `"${r.reason}"`));
  if (r.manager_decided_by_name) info.append(el("p", "req-meta", `وافق المدير المباشر: ${r.manager_decided_by_name}`));
  if (r.stage === "manager" && r.final) info.append(el("p", "req-meta", "لم يوافق المدير المباشر بعد — اعتمادك نهائي ويتجاوز مرحلته"));
  $("decide-approve").textContent = r.stage === "manager" && !r.final ? "موافقة وتحويل للموارد البشرية" : "اعتماد نهائي";
  $("decide-form").reset();
  $("decide-error").hidden = true;
  $("decide-dlg").showModal();
}
async function decide(decision) {
  try {
    await api(`/api/admin/leaves/${deciding.id}/decision`, {
      method: "POST", body: JSON.stringify({ decision, note: $("decide-form").note.value.trim() || null }),
    });
    $("decide-dlg").close();
    const forwarded = decision === "approved" && deciding.stage === "manager" && !deciding.final;
    toast(forwarded ? `وافقت على طلب ${deciding.employee_name} — حُوِّل للموارد البشرية`
      : decision === "approved" ? `تم اعتماد طلب ${deciding.employee_name}` : `تم رفض طلب ${deciding.employee_name}`);
    views.requests();
  } catch (err) { $("decide-error").textContent = err.message; $("decide-error").hidden = false; }
}
$("decide-approve").addEventListener("click", () => decide("approved"));
$("decide-reject").addEventListener("click", () => decide("rejected"));

async function openAttachment(a) {
  try {
    const res = await fetch(`/api/attachments/${a.id}`, { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) throw new Error("تعذّر فتح المرفق");
    const url = URL.createObjectURL(await res.blob());
    window.open(url, "_blank");
    setTimeout(() => URL.revokeObjectURL(url), 60_000);
  } catch (err) { toast(err.message, true); }
}

async function revoke(r) {
  if (!(await confirmDialog("إلغاء الطلب", `إلغاء ${r.type_label} لـ ${r.employee_name} (${requestText(r)})؟`, "إلغاء الطلب"))) return;
  try { await api(`/api/admin/leaves/${r.id}/revoke`, { method: "POST" }); toast("تم الإلغاء"); views.requests(); }
  catch (err) { toast(err.message, true); }
}

// ---------- تسجيل إجازة نيابة عن موظف (الموارد البشرية) ----------
function alKind() { return $("al-form").querySelector("[name=kind]:checked").value; }
$("al-form").addEventListener("change", () => {
  $("al-leave").hidden = alKind() !== "leave";
  $("al-perm").hidden = alKind() === "leave";
  const f = $("al-form");
  if (f.end_date.value < f.start_date.value) f.end_date.value = f.start_date.value;
});
$("al-new").addEventListener("click", async () => {
  const f = $("al-form");
  f.reset(); $("al-error").hidden = true;
  $("al-leave").hidden = false; $("al-perm").hidden = true;
  try {
    const emps = (await api("/api/admin/employees")).filter((e) => e.active);
    f.employee_id.replaceChildren(...emps.map((e) => { const o = el("option", null, `${e.name} (${e.code})`); o.value = e.id; return o; }));
  } catch (err) { return toast(err.message, true); }
  f.leave_type.replaceChildren(...Object.entries(reqData?.leave_types || {}).map(([k, v]) => { const o = el("option", null, v); o.value = k; return o; }));
  f.leave_type.value = "sick";
  const today = isoDate(new Date());
  f.start_date.value = f.end_date.value = f.perm_date.value = today;
  $("al-dlg").showModal();
});
$("al-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const body = alKind() === "leave"
    ? { kind: "leave", leave_type: f.leave_type.value, start_date: f.start_date.value, end_date: f.end_date.value || f.start_date.value }
    : { kind: "permission", start_date: f.perm_date.value, from_time: f.from_time.value, to_time: f.to_time.value };
  body.employee_id = Number(f.employee_id.value);
  body.reason = f.reason.value.trim() || null;
  try {
    await api("/api/admin/leaves", { method: "POST", body: JSON.stringify(body) });
    $("al-dlg").close(); toast("تم التسجيل"); reqFilter = "all";
    for (const x of document.querySelectorAll("[data-req-filter]")) x.classList.toggle("is-active", x.dataset.reqFilter === "all");
    views.requests();
  } catch (err) { $("al-error").textContent = err.message; $("al-error").hidden = false; }
});

setInterval(() => { if (token && me && !document.hidden) refreshPendingBadge(); }, 60_000);

// ======================================================
// التقرير الشهري
// ======================================================
const MONTHS = ["يناير", "فبراير", "مارس", "أبريل", "مايو", "يونيو", "يوليو", "أغسطس", "سبتمبر", "أكتوبر", "نوفمبر", "ديسمبر"];
let month = null;    // YYYY-MM
let monthly = null;
const hoursText = (sec) => (sec / 3600).toFixed(1).replace(/\.0$/, "");

views.monthly = async function loadMonthly() {
  if (!month) month = isoDate(new Date()).slice(0, 7);
  $("m-input").value = month;
  try {
    monthly = await api(`/api/admin/monthly?month=${month}`);
    setTZ(monthly.timezone);
    renderMonthly();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
};

function renderMonthly() {
  const r = monthly;
  $("m-title").textContent = `التقرير الشهري — ${MONTHS[r.month - 1]} ${r.year}`;
  const scope = scopeText(r.scope);
  $("m-meta").textContent = r.through
    ? `${scope} · من ${fmtShortDate(r.start)} إلى ${fmtShortDate(r.through)}${r.is_current ? " (الشهر جارٍ — لا يُحتسب اليوم الحالي غياباً أو نقصاً)" : ""}`
    : `${scope} · الشهر لم يبدأ بعد`;
  $("m-next").disabled = r.is_current || !r.through;

  const t = r.totals;
  const kp = [
    ["أيام الغياب", t.absent_days, "var(--coral)", true],
    ["أيام الإجازات", t.leave_days, "var(--beige)"],
    ["مرات التأخير", t.late_count, "var(--coral)", true],
    ["ساعات النقص", hoursText(t.short_seconds), "var(--coral)", true],
    ["ساعات الإضافي", hoursText(t.overtime_seconds), "var(--deep-blue)"],
    ["تجاوز الاستراحة", t.break_over_count, "var(--salmon)", true],
  ];
  const box = $("m-kpis");
  box.replaceChildren();
  for (const [label, v, color, alert] of kp) {
    const k = el("div", "kpi kpi-static" + (alert && Number(v) > 0 ? " is-alert" : ""));
    k.style.setProperty("--kpi", color);
    k.append(el("span", "kpi-label", label), el("span", "kpi-value", String(v)));
    box.append(k);
  }
  renderMonthlyRows();
}

function renderMonthlyRows() {
  const q = $("m-search").value.trim();
  const list = monthly.employees.filter((e) => !q || [e.name, e.code, e.department || ""].some((s) => s.includes(q)));
  const tbody = $("m-rows");
  tbody.replaceChildren();
  $("m-empty").hidden = list.length > 0;
  for (const e of list) {
    const tr = document.createElement("tr");
    const who = el("div");
    who.append(el("div", "emp-name", e.name), el("div", "emp-meta", [e.code, e.department].filter(Boolean).join(" · ")));
    cell(tr, "", who);
    cell(tr, "الحضور", `${e.present_days} / ${e.workdays}`, "num");
    cell(tr, "الغياب", e.absent_days ? el("span", "alert-text", `${e.absent_days} يوم`) : "—", e.absent_days ? "" : "dim");
    cell(tr, "خصم الغياب", e.absence_deduction_days ? el("span", "alert-text", `${e.absence_deduction_days} يوم`) : "—", e.absence_deduction_days ? "" : "dim");
    cell(tr, "الإجازات", e.leave_days ? `${e.leave_days} يوم` : "—", e.leave_days ? "" : "dim");
    cell(tr, "التأخير", e.late_count ? el("span", "alert-text", `${e.late_count} × (${durationText(e.late_seconds)})`) : "—", e.late_count ? "" : "dim");
    cell(tr, "ساعات العمل", `${hoursText(e.worked_seconds)} / ${hoursText(e.required_seconds)} س`, "num");
    cell(tr, "النقص", e.short_seconds ? el("span", "alert-text", `${durationText(e.short_seconds)}`) : "—", e.short_seconds ? "" : "dim");
    cell(tr, "الإضافي", e.overtime_seconds ? el("span", null, `${durationText(e.overtime_seconds)}` + (e.overtime_status === "approved" ? ` ✓ ${durationText(e.overtime_approved_seconds)}` : " (غير معتمد)")) : "—", e.overtime_seconds ? "" : "dim");
    cell(tr, "تجاوز الاستراحة", e.break_over_count ? el("span", "alert-text", `${e.break_over_count} مرة`) : "—", e.break_over_count ? "" : "dim");
    const b = el("button", "btn btn-ghost btn-sm", "الأيام");
    b.addEventListener("click", () => openMonthDays(e));
    cell(tr, "", b, "row-action");
    tbody.append(tr);
  }
}

const DAY_STATUS = {
  absent: "غائب", off_day: "عطلة", holiday: "عطلة رسمية", on_leave: "إجازة",
  working: "على رأس العمل", on_break: "في الاستراحة", left_complete: "مكتمل", left_short: "ناقص",
};
const DAY_BADGE = { left_complete: "left_complete", left_short: "left_short", absent: "absent", working: "working", on_break: "on_break", on_leave: "on_leave", holiday: "off_day", off_day: "off_day" };

async function openMonthDays(e) {
  try {
    const r = await api(`/api/admin/monthly/employee/${e.id}?month=${month}`);
    $("md-title").textContent = `${e.name} — ${MONTHS[r.month - 1]} ${r.year}`;
    $("md-meta").textContent = `حضور ${e.present_days}/${e.workdays} · غياب ${e.absent_days} · إجازات ${e.leave_days} · ساعات العمل ${hoursText(e.worked_seconds)}`;
    const tbody = $("md-rows");
    tbody.replaceChildren();
    for (const d of r.employee.days.slice().reverse()) {
      const tr = document.createElement("tr");
      if (!d.workday) tr.className = "is-off";
      cell(tr, "التاريخ", fmtShortDate(d.date), "num");
      const label = d.status === "absent" && d.date === isoDate(new Date()) ? "لم يحضر بعد" : DAY_STATUS[d.status];
      cell(tr, "الحالة", el("span", "badge " + DAY_BADGE[d.status], label));
      cell(tr, "الحضور", d.first_check_in ? fmtTime(new Date(d.first_check_in)) : "—", "num" + (d.first_check_in ? "" : " dim"));
      cell(tr, "الانصراف", d.last_check_out ? fmtTime(new Date(d.last_check_out)) : "—", "num" + (d.last_check_out ? "" : " dim"));
      cell(tr, "العمل", d.first_check_in ? `${hm(d.worked_seconds)} / ${hm(d.required_seconds)}` : "—", "num" + (d.first_check_in ? "" : " dim"));
      cell(tr, "الاستراحة", d.break_seconds ? (d.break_over_seconds ? el("span", "alert-text", hm(d.break_seconds)) : hm(d.break_seconds)) : "—", "num" + (d.break_seconds ? "" : " dim"));
      cell(tr, "التأخير", d.late_seconds ? el("span", "alert-text", `+${durationText(d.late_seconds)}`) : "—", d.late_seconds ? "" : "dim");
      const notes = [];
      if (d.holiday) notes.push(d.holiday);
      for (const p of d.permissions) notes.push(`استئذان ${p.from}–${p.to}`);
      if (d.overtime_seconds) notes.push(`إضافي ${durationText(d.overtime_seconds)}`);
      const ab = (r.employee.absences || []).find((a) => a.date === d.date);
      const nc = el("div");
      nc.append(notes.join(" · "));
      if (ab) nc.append(absenceControls(e, ab));
      cell(tr, "ملاحظات", nc, "src");
      tbody.append(tr);
    }
    $("md-dlg").showModal();
  } catch (err) { toast(err.message, true); }
}

// غياب يوم: بإشعار (خصم يوم) أو بدون إشعار (أجر اليوم + جزاء يختاره المدير)
function absenceControls(e, ab) {
  const box = el("div", "absence-box");
  box.append(el("div", ab.notice ? "req-meta" : "req-meta alert-text", ab.label));
  const refresh = async () => { await views.monthly(); openMonthDays(e); };
  const b = el("button", "btn btn-ghost btn-sm", ab.notice ? "إلغاء الإشعار" : "تسجيل إشعار غياب");
  b.type = "button";
  b.addEventListener("click", async () => {
    try {
      if (ab.notice) await api(`/api/admin/absence-notices?employee_id=${e.id}&date=${ab.date}`, { method: "DELETE" });
      else await api("/api/admin/absence-notices", { method: "POST", body: JSON.stringify({ employee_id: e.id, date: ab.date }) });
      await refresh();
    } catch (err) { toast(err.message, true); }
  });
  box.append(b);
  if (!ab.notice) {
    const sel = el("select", "input-sm");
    for (const [k, v] of Object.entries({ regulation: "الجزاء حسب اللائحة", fixed: "مبلغ ثابت", none: "بدون جزاء (أجر اليوم فقط)" })) {
      const o = el("option", null, v); o.value = k; o.selected = ab.mode === k; sel.append(o);
    }
    sel.addEventListener("change", async () => {
      try { await api("/api/admin/absence-rulings", { method: "PUT", body: JSON.stringify({ employee_id: e.id, date: ab.date, mode: sel.value }) }); await refresh(); }
      catch (err) { toast(err.message, true); }
    });
    box.append(sel);
  }
  return box;
}

function shiftMonth(delta) {
  const [y, m] = month.split("-").map(Number);
  const d = new Date(Date.UTC(y, m - 1 + delta, 1));
  month = d.toISOString().slice(0, 7);
  views.monthly();
}
$("m-prev").addEventListener("click", () => shiftMonth(-1));
$("m-next").addEventListener("click", () => shiftMonth(1));
$("m-input").addEventListener("change", (ev) => { if (ev.target.value) { month = ev.target.value; views.monthly(); } });
$("m-search").addEventListener("input", () => monthly && renderMonthlyRows());

$("m-export").addEventListener("click", async () => {
  const btn = $("m-export");
  btn.disabled = true;
  try {
    const res = await fetch(`/api/admin/monthly.xlsx?month=${month}`, { headers: { Authorization: `Bearer ${token}` } });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || "تعذّر التصدير");
    const url = URL.createObjectURL(await res.blob());
    const a = document.createElement("a");
    a.href = url; a.download = `picker-attendance-${month}.xlsx`;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    toast("تم تصدير الملف");
  } catch (err) { toast(err.message, true); }
  finally { btn.disabled = false; }
});

// ---------- طلبات الحضور ----------
let attData = { requests: [] };
function renderAttRequests() {
  const box = $("att-admin-list");
  box.replaceChildren();
  $("att-admin-h").hidden = attData.requests.length === 0;
  for (const r of attData.requests) {
    const card = el("article", "card req-card" + (r.status === "pending" ? " is-pending" : ""));
    const top = el("div", "req-top");
    const who = el("div");
    who.append(el("div", "emp-name", r.employee_name), el("div", "emp-meta", [r.employee_code, r.department].filter(Boolean).join(" · ")));
    top.append(who, el("span", "status " + r.status, r.status_label));
    card.append(top);
    const what = el("div", "req-what");
    what.append(el("strong", null, r.kind_label), ` · ${r.work_date} ${r.time_from}${r.time_to ? "–" + r.time_to : ""}`);
    card.append(what, el("p", "req-reason", `"${r.reason}"`),
      el("p", "req-meta", `طلبات هذا الشهر: ${r.month_count}`));
    if (r.manager_decided_by_name) card.append(el("p", "req-meta", `✓ وافق المدير المباشر: ${r.manager_decided_by_name}`));
    if (r.status !== "pending" && r.decided_by_name) card.append(el("p", "req-meta", `${r.status_label} بواسطة ${r.decided_by_name}` + (r.decision_note ? ` — ${r.decision_note}` : "")));
    if (r.status === "pending" && r.can_decide) {
      const acts = el("div", "req-actions");
      const mgrStage = r.stage === "manager" && me.role !== "hr";
      const ok = el("button", "btn btn-secondary btn-sm", mgrStage ? "موافقة وتحويل للموارد البشرية" : "اعتماد نهائي");
      const no = el("button", "btn btn-ghost btn-sm", "رفض");
      for (const [b, dec] of [[ok, "approved"], [no, "rejected"]]) {
        b.addEventListener("click", async () => {
          const note = dec === "rejected" ? prompt("سبب الرفض (اختياري)", "") : null;
          if (dec === "rejected" && note === null) return;
          try {
            await api(`/api/admin/attendance-requests/${r.id}/decide`, { method: "POST", body: JSON.stringify({ decision: dec, note: note || null }) });
            toast(dec === "approved" ? (mgrStage ? "حُوِّل للموارد البشرية" : "تم الاعتماد وتسجيل البصمة") : "تم الرفض");
            views.requests();
          } catch (e) { toast(e.message, true); }
        });
        acts.append(b);
      }
      card.append(acts);
    } else if (r.status === "pending") card.append(el("span", "muted small", r.status_label));
    box.append(card);
  }
}

// ---------- اعتماد الإضافي الشهري ----------
async function openOvertime() {
  try {
    const r = await api(`/api/admin/overtime?month=${month}`);
    $("ot-title").textContent = `اعتماد الإضافي — ${month}`;
    const tbody = $("ot-rows");
    tbody.replaceChildren();
    $("ot-empty").hidden = r.rows.length > 0;
    const LABEL = { none: "لم يُراجع", pending: "بانتظار الموارد البشرية", approved: "معتمد", rejected: "مرفوض" };
    for (const x of r.rows) {
      const tr = document.createElement("tr");
      const who = el("div");
      who.append(el("div", "emp-name", x.name), el("div", "emp-meta", [x.code, x.department].filter(Boolean).join(" · ")));
      cell(tr, "", who);
      cell(tr, "المحسوب", durationText(x.computed_seconds), "num");
      const inp = el("input"); inp.type = "number"; inp.min = 0; inp.step = 15; inp.className = "input-sm";
      inp.value = Math.round((x.status === "pending" || x.status === "approved" ? x.approved_seconds : x.computed_seconds) / 60);
      inp.disabled = !x.can_decide;
      cell(tr, "المعتمد (دقيقة)", x.can_decide ? inp : (x.status === "approved" || x.status === "pending" ? durationText(x.approved_seconds) : "—"), "num");
      cell(tr, "الحالة", el("span", "status " + (x.status === "approved" ? "approved" : x.status === "rejected" ? "rejected" : "pending"),
        x.status === "none" || x.status === "pending" ? (x.stage === "manager" ? "بانتظار المدير المباشر" : LABEL[x.status] || "بانتظار الموارد البشرية") : LABEL[x.status]));
      const acts = el("div", "req-actions");
      if (x.can_decide) {
        const ok = el("button", "btn btn-secondary btn-sm", x.final ? "اعتماد نهائي" : "موافقة وتحويل للموارد");
        const no = el("button", "btn btn-ghost btn-sm", "رفض");
        for (const [b, dec] of [[ok, "approved"], [no, "rejected"]]) {
          b.addEventListener("click", async () => {
            try {
              await api("/api/admin/overtime/decide", { method: "POST", body: JSON.stringify({
                employee_id: x.employee_id, month, decision: dec, approved_minutes: dec === "approved" ? Number(inp.value) : null }) });
              toast(dec === "approved" ? (x.final ? "تم اعتماد الإضافي" : "حُوِّل للموارد البشرية") : "تم الرفض");
              await openOvertime(); views.monthly();
            } catch (e) { toast(e.message, true); }
          });
          acts.append(b);
        }
      } else if (!r.closed) acts.append(el("span", "muted small", "بعد انتهاء الشهر"));
      cell(tr, "", acts, "row-action");
      tbody.append(tr);
    }
    if (!$("ot-dlg").open) $("ot-dlg").showModal();
  } catch (e) { toast(e.message, true); }
}
$("m-overtime").addEventListener("click", openOvertime);

// ---------- طلبات الانتداب ----------
let asgData = { requests: [] };
function renderAssignments() {
  const box = $("asg-admin-list");
  box.replaceChildren();
  $("asg-admin-h").hidden = asgData.requests.length === 0;
  for (const r of asgData.requests) {
    const card = el("article", "card req-card" + (r.status === "pending" ? " is-pending" : ""));
    const top = el("div", "req-top");
    const who = el("div");
    who.append(el("div", "emp-name", r.employee_name), el("div", "emp-meta", [r.employee_code, r.department].filter(Boolean).join(" · ")));
    top.append(who, el("span", "status " + r.status, r.status_label));
    const what = el("div", "req-what");
    what.append(el("strong", null, `انتداب إلى ${r.destination}`), ` · ${r.start_date} إلى ${r.end_date} (${r.days} يوم)`);
    card.append(top, what, el("p", "req-meta", `${r.level_name || ""}: ${r.daily_allowance} ريال/يوم ← الإجمالي ${r.total} ريال`));
    if (r.reason) card.append(el("p", "req-reason", `"${r.reason}"`));
    if (r.status !== "pending" && r.decided_by_name) card.append(el("p", "req-meta", `${r.status_label} بواسطة ${r.decided_by_name}` + (r.decision_note ? ` — ${r.decision_note}` : "")));
    if (r.status === "pending" && r.can_decide) {
      const acts = el("div", "req-actions");
      const ok = el("button", "btn btn-secondary btn-sm", "اعتماد");
      const no = el("button", "btn btn-ghost btn-sm", "رفض");
      for (const [b, dec] of [[ok, "approved"], [no, "rejected"]]) {
        b.addEventListener("click", async () => {
          const note = dec === "rejected" ? prompt("سبب الرفض (اختياري)", "") : null;
          if (dec === "rejected" && note === null) return;
          try {
            await api(`/api/admin/assignments/${r.id}/decide`, { method: "POST", body: JSON.stringify({ decision: dec, note: note || null }) });
            toast(dec === "approved" ? "تم اعتماد الانتداب" : "تم الرفض"); views.requests();
          } catch (e) { toast(e.message, true); }
        });
        acts.append(b);
      }
      card.append(acts);
    }
    box.append(card);
  }
}
