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
    ? "أنت تقرر: حفظ، تنبيه، إنذار، أو خصم. الموظف يرد أول من جواله."
    : "القرار لمدير الموارد البشرية. تقدر تفتح مساءلة وتتابعها هنا.";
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
