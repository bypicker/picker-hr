"use strict";
// تبويب المساءلات في لوحة التحكم: مدير الموارد البشرية يقرر، والأخصائي ومدير القسم يتابعون ويفتحون

let inqFilter = "replied";
let inqData = null;

async function refreshInqBadge() {
  try {
    const r = await api("/api/inquiries?status=replied");
    const n = (r.counts.replied || 0);
    $("inq-badge").textContent = n;
    $("inq-badge").hidden = !n || me.role !== "hr";   // الشارة لمن يقرر
  } catch {}
}
window.refreshInqBadge = refreshInqBadge;

views.inquiries = async function loadInquiries() {
  $("inq-note").textContent = me.role === "hr"
    ? "أنت صاحب القرار: حفظ، أو تنبيه، أو إنذار، أو خصم. يرد الموظف أولاً من جواله."
    : "القرار لمدير الموارد البشرية. يمكنك فتح مساءلة ومتابعتها هنا.";
  if (!$("inq-day").value) $("inq-day").value = new Date().toLocaleDateString("en-CA", { timeZone: TZ });
  $("inq-day").max = new Date().toLocaleDateString("en-CA", { timeZone: TZ });
  try {
    const [list, sug] = await Promise.all([
      api(`/api/inquiries?status=${inqFilter}`),
      api(`/api/inquiries/suggestions?day=${$("inq-day").value}`),
    ]);
    inqData = list;
    for (const k of ["replied", "awaiting_reply"]) $(`inq-c-${k}`).textContent = list.counts[k] ? `(${list.counts[k]})` : "";
    $("inq-badge").textContent = list.counts.replied || 0;
    $("inq-badge").hidden = !list.counts.replied || me.role !== "hr";
    renderInqList();
    renderInqSug(sug.suggestions);
    if (isHR(me)) loadRules();
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
};

function renderInqList() {
  const box = $("inq-list");
  box.replaceChildren();
  $("inq-empty").hidden = inqData.inquiries.length > 0;
  for (const q of inqData.inquiries) {
    box.append(inquiryCard(q, (x) => openInquiry(x, { decisions: inqData.decisions, onChanged: () => views.inquiries() })));
  }
}

function renderInqSug(list) {
  const ul = $("inq-sug");
  ul.replaceChildren();
  $("inq-sug-empty").hidden = list.length > 0;
  for (const s of list) {
    ul.append(suggestionRow(s, (x) => createInquiry({ ...x, work_date: $("inq-day").value },
      { onCreated: () => views.inquiries() })));
  }
}

for (const c of document.querySelectorAll("[data-inq-filter]")) {
  c.addEventListener("click", () => {
    inqFilter = c.dataset.inqFilter;
    for (const x of document.querySelectorAll("[data-inq-filter]")) x.classList.toggle("is-active", x === c);
    views.inquiries();
  });
}
$("inq-day").addEventListener("change", () => views.inquiries());

$("inq-new").addEventListener("click", async () => {
  try {
    // قائمة الموظفين في نطاقك (من تقرير اليوم)
    const rep = await api("/api/admin/daily");
    const emps = rep.employees.filter((e) => e.id !== me.id).map((e) => ({ id: e.id, name: e.name, code: e.code }));
    createInquiry({}, { employees: emps, onCreated: () => views.inquiries() });
  } catch (err) { toast(err.message, true); }
});


// ---------- لائحة الجزاءات (الموارد البشرية) ----------
// البنود اللي تطلع لها مقترحات تلقائياً من البصمة
const DETECTED = new Set(["late_15", "late_30", "late_60", "late_over_60", "early_15", "early_over_15", "absence_1", "out_of_place"]);
async function loadRules() {
  try {
    RULES_CACHE = null;
    const r = await api("/api/violation-rules?include_inactive=true");
    const f = $("inq-settings");
    f.repeat_days.value = r.repeat_days; f.reply_workdays.value = r.reply_workdays;
    const box = $("rules-list");
    box.replaceChildren();
    const groups = {};
    for (const x of r.rules) (groups[x.grp] = groups[x.grp] || []).push(x);
    for (const [g, list] of Object.entries(groups)) {
      const det = el("details", "card rules-grp");
      const sum = el("summary", null, `${g} (${list.length})`);
      const tbl = el("table", "rules-tbl");
      const head = el("tr");
      for (const h of ["المخالفة", "أول مرة", "الثانية", "الثالثة", "الرابعة", ""]) head.append(el("th", null, h));
      tbl.append(head);
      for (const x of list) {
        const tr = el("tr", x.active ? "" : "is-off");
        const td = el("td", null, x.text);
        if (DETECTED.has(x.auto_key)) td.append(el("span", "rule-auto", " · يُكتشف من البصمة"));
        tr.append(td);
        for (const st of x.steps) tr.append(el("td", "rule-step", st || "—"));
        const e = el("td");
        const b = el("button", "btn btn-ghost btn-sm", "تعديل");
        b.type = "button";
        b.addEventListener("click", () => editRule(x));
        e.append(b); tr.append(e);
        tbl.append(tr);
      }
      const wrap = el("div", "rules-scroll"); wrap.append(tbl);
      det.append(sum, wrap);
      box.append(det);
    }
  } catch (err) { if (err.status !== 401) toast(err.message, true); }
}

$("inq-settings").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  try {
    await api("/api/admin/inquiry-settings", { method: "PUT", body: JSON.stringify({
      repeat_days: Number(f.repeat_days.value), reply_workdays: Number(f.reply_workdays.value) }) });
    toast("تم الحفظ");
  } catch (err) { toast(err.message, true); }
});

function editRule(x) {
  const d = inqDialog();
  const f = el("form", "inq-create");
  f.append(el("h2", null, x ? "تعديل بند" : "بند جديد"));
  const field = (label, name, value, tag = "input") => {
    const l = el("label", "field");
    const i = el(tag); i.name = name; i.value = value || "";
    if (tag === "textarea") i.rows = 3;
    l.append(el("span", null, label), i);
    f.append(l);
    return i;
  };
  field("الفئة", "grp", x ? x.grp : "مخالفات تتعلق بتنظيم العمل");
  field("المخالفة", "text", x && x.text, "textarea");
  const hint = el("p", "muted small", "اكتب الجزاء: \"إنذار كتابي\"، \"5%\" (من أجر يوم)، \"يوم\"، \"يومان\"، \"ثلاثة أيام\"، أو إجراء مثل \"فصل مع المكافأة\".");
  f.append(hint);
  ["أول مرة", "المرة الثانية", "المرة الثالثة", "المرة الرابعة"].forEach((l, i) => field(l, `p${i + 1}`, x && x.steps[i]));
  const act = el("label", "check");
  const ai = el("input"); ai.type = "checkbox"; ai.name = "active"; ai.checked = !x || x.active;
  act.append(ai, el("span", null, " البند فعّال"));
  f.append(act);
  const err = el("p", "form-error"); err.hidden = true;
  const acts = el("div", "dialog-actions");
  const c = el("button", "btn btn-ghost", "رجوع"); c.type = "button"; c.addEventListener("click", () => d.close());
  acts.append(c, el("button", "btn btn-secondary", "حفظ"));
  f.append(err, acts);
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    const body = { grp: f.grp.value.trim(), text: f.text.value.trim(), p1: f.p1.value.trim(), p2: f.p2.value.trim(),
                   p3: f.p3.value.trim(), p4: f.p4.value.trim(), active: ai.checked };
    try {
      await api(x ? `/api/admin/violation-rules/${x.id}` : "/api/admin/violation-rules",
                { method: x ? "PUT" : "POST", body: JSON.stringify(body) });
      d.close(); toast("تم الحفظ"); loadRules();
    } catch (e2) { err.textContent = e2.message; err.hidden = false; }
  });
  d.append(f);
  d.showModal();
}
$("rule-add").addEventListener("click", () => editRule(null));
