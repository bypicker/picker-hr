"use strict";
// واجهة المساءلات المشتركة بين لوحة التحكم ولوحة المشرف (التيم ليدر)
// تحتاج: api, el, toast, fmtTime, fmtShortDate, durationText (من common.js والصفحة)

const INQ_STATUS_CLASS = { awaiting_reply: "s-wait", replied: "s-reply", decided: "s-done", cancelled: "s-cancel" };
const INQ_CATEGORIES = {
  late: "تأخير عن بداية الدوام", break_over: "تجاوز وقت البريك", exit_overdue: "تأخر في الرجوع للصالة",
  absence: "غياب", early_leave: "انصراف قبل إكمال الساعات", behavior: "سلوك أو مخالفة تعليمات", other: "أخرى",
};

function inqDialog() {
  let d = document.getElementById("inq-dlg");
  if (!d) {
    d = document.createElement("dialog");
    d.id = "inq-dlg";
    d.className = "dialog inq-dlg";
    d.setAttribute("dir", "rtl");
    document.body.append(d);
    d.addEventListener("click", (e) => { if (e.target === d) d.close(); });
  }
  d.replaceChildren();
  return d;
}

const minsTxt = (sec) => (sec == null ? "—" : durationText(Math.max(0, sec)));

function factsGrid(f) {
  const g = el("div", "inq-facts");
  const add = (label, value, hot) => {
    const c = el("div", "inq-fact" + (hot ? " is-hot" : ""));
    c.append(el("span", null, label), el("b", null, value));
    g.append(c);
  };
  add("أول حضور", f.first_check_in ? fmtTime(new Date(f.first_check_in)) : "—", false);
  add("الانصراف", f.last_check_out ? fmtTime(new Date(f.last_check_out)) : "—", false);
  add("العمل", f.worked_seconds != null ? `${minsTxt(f.worked_seconds)}` : "—", false);
  add("التأخير", f.late_seconds ? minsTxt(f.late_seconds) : "لا", (f.late_seconds || 0) > 0);
  add("البريك", minsTxt(f.break_seconds), false);
  add("تجاوز البريك", f.break_over_seconds ? minsTxt(f.break_over_seconds) : "لا", (f.break_over_seconds || 0) > 0);
  add("مرات الخروج", String(f.exit_count ?? 0), false);
  if (f.shift_start) add("بداية الدوام", f.shift_start, false);
  const wrap = el("div");
  wrap.append(g);
  if (f.overdue_exits && f.overdue_exits.length) {
    const ul = el("ul", "inq-exits");
    for (const x of f.overdue_exits) {
      ul.append(el("li", null, `${x.reason}: ${x.minutes} دقيقة (المسموح ${x.allowed}) — طلع ${fmtTime(new Date(x.at))}` +
        (x.counts_as_work ? " · مهمة عمل" : "")));
    }
    wrap.append(el("p", "inq-sub", "خروج تجاوز الوقت المسموح:"), ul);
  }
  return wrap;
}

/** بطاقة مساءلة في قائمة. */
function inquiryCard(q, onOpen) {
  const b = el("button", "inq-card");
  b.type = "button";
  const top = el("div", "inq-top");
  const who = el("div");
  who.append(el("strong", null, q.employee_name), el("span", "inq-meta", `${q.employee_code} · ${fmtShortDate(q.work_date)}`));
  top.append(who, el("span", "inq-status " + INQ_STATUS_CLASS[q.status], q.status_label + (q.reply_overdue ? " · انتهت المهلة" : "")));
  b.append(top, el("span", "inq-cat", q.category_label), el("p", "inq-details", q.details));
  const foot = el("div", "inq-foot");
  foot.append(el("span", null, `فتحها ${q.created_by_name}`));
  if (q.previous_count) foot.append(el("span", "inq-prev", `سبق ${q.previous_count} خلال سنة`));
  if (q.decision_label) foot.append(el("span", "inq-dec", q.decision_label + (q.deduction_days ? ` ${q.deduction_days} يوم` : "")));
  b.append(foot);
  b.addEventListener("click", () => onOpen(q));
  return b;
}

/** تفاصيل المساءلة + الرد + القرار (لمدير الموارد البشرية) + الإلغاء. */
function openInquiry(q, { onChanged, decisions }) {
  const d = inqDialog();
  const head = el("div", "inq-head");
  const t = el("div");
  t.append(el("h2", null, `مساءلة: ${q.employee_name}`),
    el("p", "inq-meta", `${q.category_label} · ${fmtShortDate(q.work_date)} · فتحها ${q.created_by_name}`));
  const close = el("button", "btn btn-ghost", "إغلاق");
  close.type = "button";
  close.addEventListener("click", () => d.close());
  head.append(t, close);
  d.append(head, el("span", "inq-status " + INQ_STATUS_CLASS[q.status], q.status_label));
  d.append(el("h3", "inq-h", "المخالفة"), el("p", "inq-text", q.details));
  d.append(el("h3", "inq-h", "أرقام البصمة لذاك اليوم"), factsGrid(q.facts || {}));
  if (q.previous_count) d.append(el("p", "inq-prev-line", `⚠️ سبق عليه ${q.previous_count} مساءلة بقرار على نفس المخالفة خلال سنة`));

  d.append(el("h3", "inq-h", "رد الموظف"));
  if (q.reply) {
    d.append(el("p", "inq-text inq-reply", q.reply), el("p", "inq-meta", `ردّ ${fmtShortDate(q.replied_at.slice(0, 10))} ${fmtTime(new Date(q.replied_at))}`));
  } else {
    d.append(el("p", "inq-meta", q.status === "awaiting_reply"
      ? `ما رد للحين — المهلة إلى ${fmtShortDate(q.reply_due.slice(0, 10))} ${fmtTime(new Date(q.reply_due))}` + (q.reply_overdue ? " (انتهت)" : "")
      : "ما رد"));
  }

  if (q.status === "decided") {
    d.append(el("h3", "inq-h", "القرار"),
      el("p", "inq-text", q.decision_label + (q.deduction_days ? ` ${q.deduction_days} يوم` : "") + (q.decision_note ? ` — ${q.decision_note}` : "")),
      el("p", "inq-meta", `بواسطة ${q.decided_by_name}`));
  }

  if (q.can_decide) {
    const f = el("form", "inq-decide");
    f.append(el("h3", "inq-h", "القرار"));
    const seg = el("div", "inq-dec-grid");
    for (const [k, label] of Object.entries(decisions)) {
      const lab = el("label", "inq-dec-opt");
      const inp = el("input"); inp.type = "radio"; inp.name = "decision"; inp.value = k;
      lab.append(inp, el("span", null, label));
      seg.append(lab);
    }
    const days = el("label", "field inq-days");
    days.hidden = true;
    const di = el("input"); di.type = "number"; di.name = "days"; di.min = "0.25"; di.max = "5"; di.step = "0.25"; di.value = "1";
    days.append(el("span", null, "أيام الخصم (حتى 5 للمخالفة الواحدة)"), di);
    const note = el("label", "field");
    const ni = el("textarea"); ni.name = "note"; ni.rows = 2; ni.maxLength = 1000; ni.placeholder = "ملاحظة للموظف (اختياري)";
    note.append(el("span", null, "ملاحظة"), ni);
    const err = el("p", "form-error"); err.hidden = true;
    const go = el("button", "btn btn-secondary", "اعتماد القرار");
    f.append(seg, days, note, err, go);
    seg.addEventListener("change", () => { days.hidden = f.decision.value !== "deduction"; });
    f.addEventListener("submit", async (ev) => {
      ev.preventDefault();
      err.hidden = true;
      if (!f.decision.value) { err.textContent = "اختر القرار"; err.hidden = false; return; }
      go.disabled = true;
      try {
        await api(`/api/inquiries/${q.id}/decide`, { method: "POST", body: JSON.stringify({
          decision: f.decision.value, deduction_days: f.decision.value === "deduction" ? Number(di.value) : null,
          note: ni.value.trim() || null }) });
        d.close(); toast("تم اعتماد القرار"); onChanged && onChanged();
      } catch (e2) { err.textContent = e2.message; err.hidden = false; go.disabled = false; }
    });
    d.append(f);
  }
  if (q.can_cancel) {
    const c = el("button", "btn btn-ghost btn-sm danger inq-cancel", "إلغاء المساءلة");
    c.type = "button";
    c.addEventListener("click", async () => {
      if (!(await confirmDialog("إلغاء المساءلة", `إلغاء مساءلة ${q.employee_name}؟ ينبلغ الموظف بالإلغاء.`, "إلغاء المساءلة"))) return;
      try { await api(`/api/inquiries/${q.id}/cancel`, { method: "POST" }); toast("انلغت المساءلة"); onChanged && onChanged(); }
      catch (e2) { toast(e2.message, true); }
    });
    d.append(c);
  }
  d.showModal();
}

/** فتح مساءلة جديدة. employees: [{id, name, code}] — أو موظف محدد في prefill. */
function createInquiry(prefill, { employees = [], onCreated }) {
  const d = inqDialog();
  const f = el("form", "inq-create");
  f.append(el("h2", null, "مساءلة جديدة"));
  const today = new Date().toLocaleDateString("en-CA", { timeZone: TZ });

  const empField = el("label", "field");
  let sel = null;
  if (prefill.employee_id) {
    empField.append(el("span", null, "الموظف"), el("strong", "inq-emp", prefill.name));
  } else {
    sel = el("select"); sel.required = true;
    sel.append(new Option("اختر الموظف", ""));
    for (const e of employees) sel.append(new Option(`${e.name} (${e.code})`, e.id));
    empField.append(el("span", null, "الموظف"), sel);
  }
  const dateField = el("label", "field");
  const di = el("input"); di.type = "date"; di.max = today; di.value = prefill.work_date || today; di.required = true;
  dateField.append(el("span", null, "يوم المخالفة"), di);
  const catField = el("label", "field");
  const cs = el("select");
  for (const [k, v] of Object.entries(INQ_CATEGORIES)) cs.append(new Option(v, k));
  cs.value = prefill.category || "behavior";
  catField.append(el("span", null, "نوع المخالفة"), cs);
  const detField = el("label", "field");
  const ta = el("textarea"); ta.rows = 3; ta.maxLength = 1000; ta.required = true; ta.value = prefill.details || "";
  ta.placeholder = "اكتب وش صار بالضبط";
  detField.append(el("span", null, "التفاصيل"), ta);
  const note = el("p", "muted small", "أرقام البصمة لذاك اليوم تنحفظ مع المساءلة تلقائياً. الموظف يوصله إشعار ويرد من جواله، والقرار لمدير الموارد البشرية.");
  const err = el("p", "form-error"); err.hidden = true;
  const acts = el("div", "dialog-actions");
  const cancel = el("button", "btn btn-ghost", "رجوع"); cancel.type = "button";
  cancel.addEventListener("click", () => d.close());
  const go = el("button", "btn btn-secondary", "فتح المساءلة");
  acts.append(cancel, go);
  f.append(empField, dateField, catField, detField, note, err, acts);
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    err.hidden = true;
    const employee_id = prefill.employee_id || Number(sel.value);
    if (!employee_id) { err.textContent = "اختر الموظف"; err.hidden = false; return; }
    if (ta.value.trim().length < 3) { err.textContent = "اكتب التفاصيل"; err.hidden = false; return; }
    go.disabled = true;
    try {
      const q = await api("/api/inquiries", { method: "POST", body: JSON.stringify({
        employee_id, work_date: di.value, category: cs.value, details: ta.value.trim() }) });
      d.close(); toast(`انفتحت مساءلة على ${q.employee_name} ووصله إشعار`); onCreated && onCreated(q);
    } catch (e2) { err.textContent = e2.message; err.hidden = false; go.disabled = false; }
  });
  d.append(f);
  d.showModal();
  ta.focus();
}

/** قائمة مخالفات اليوم المقترحة (من البصمة). */
function suggestionRow(s, onCreate) {
  const li = el("li", "sug-item");
  const info = el("div");
  const top = el("div", "sug-top");
  top.append(el("strong", null, s.name), el("span", "inq-cat", s.category_label));
  if (s.previous_count) top.append(el("span", "inq-prev", `سبق ${s.previous_count}`));
  info.append(top, el("span", "sug-text", s.details));
  const b = el("button", "btn btn-outline btn-sm", "فتح مساءلة");
  b.type = "button";
  b.addEventListener("click", () => onCreate(s));
  li.append(info, b);
  return li;
}
