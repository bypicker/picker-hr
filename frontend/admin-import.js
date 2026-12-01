"use strict";
// استيراد الموظفين من Excel: معاينة ← استيراد ← نتيجة (والرموز العشوائية للي ما عندهم جوال)

const IMP_ACTION = { create: "جديد", update: "تحديث", skip: "تجاهل", error: "خطأ" };
let impFile = null;

function importDialog() {
  const d = inqDialog();
  d.classList.add("imp-dlg");
  const wrap = el("div", "imp");
  wrap.append(el("h2", null, "استيراد الموظفين من Excel"),
    el("p", "muted small", "ارفع \"سجل الموظفين\" (ورقة نشط وغير نشط) أو ملف بيزات. الرمز الأول لكل موظف = آخر 4 أرقام من جواله، ويغيّره عند أول دخول. الموظف الموجود بالرقم نفسه تُحدَّث بياناته دون تغيير رمزه."));
  const file = el("input"); file.type = "file"; file.accept = ".xlsx";
  const inc = el("label", "check");
  const ic = el("input"); ic.type = "checkbox"; ic.checked = true;
  inc.append(ic, el("span", null, " استيراد غير النشطين كأرشيف"));
  const err = el("p", "form-error"); err.hidden = true;
  const out = el("div", "imp-out");
  const acts = el("div", "dialog-actions");
  const close = el("button", "btn btn-ghost", "إغلاق"); close.type = "button";
  close.addEventListener("click", () => d.close());
  const go = el("button", "btn btn-secondary", "استيراد"); go.type = "button"; go.hidden = true;
  acts.append(close, go);
  wrap.append(file, inc, err, out, acts);
  d.append(wrap);

  const send = async (dry) => {
    err.hidden = true;
    const res = await fetch(`/api/admin/import/employees?dry_run=${dry}&include_inactive=${ic.checked}`, {
      method: "POST", body: impFile,
      headers: { "Content-Type": "application/octet-stream", Authorization: `Bearer ${token}` },
    });
    const body = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(typeof body.detail === "string" ? body.detail : "تعذّر قراءة الملف");
    return body;
  };
  const preview = async () => {
    if (!file.files[0]) return;
    impFile = await file.files[0].arrayBuffer();
    out.replaceChildren(el("p", "muted", "جارٍ القراءة…"));
    try { renderImport(out, await send(true), false); go.hidden = false; }
    catch (e) { out.replaceChildren(); err.textContent = e.message; err.hidden = false; go.hidden = true; }
  };
  file.addEventListener("change", preview);
  ic.addEventListener("change", preview);
  go.addEventListener("click", async () => {
    go.disabled = true; go.textContent = "جارٍ الاستيراد…";
    try {
      const r = await send(false);
      renderImport(out, r, true);
      go.hidden = true;
      toast(`تم: ${r.totals.create} جديد، ${r.totals.update} تحديث`);
      if (views.employees) views.employees();
    } catch (e) { err.textContent = e.message; err.hidden = false; }
    finally { go.disabled = false; go.textContent = "استيراد"; }
  });
  d.showModal();
}

function renderImport(box, r, done) {
  box.replaceChildren();
  const t = r.totals;
  const sum = el("div", "imp-sum");
  const chip = (label, n, cls) => { if (n) sum.append(el("span", "imp-chip " + cls, `${label}: ${n}`)); };
  chip(done ? "أُضيف" : "جديد", t.create, "c-new"); chip(done ? "حُدِّث" : "تحديث", t.update, "c-upd");
  chip("منها أرشيف", t.archive, "c-arc"); chip("تجاهل", t.skip, "c-skip"); chip("أخطاء", t.error, "c-err");
  box.append(sum);
  if (done && r.random_pins && r.random_pins.length) {
    const pins = el("div", "imp-pins");
    pins.append(el("strong", null, "رموز مؤقتة (لا يوجد لهم رقم جوال في الملف) — سلّمها لهم، وسيغيّرونها عند أول دخول:"));
    const ul = el("ul");
    for (const p of r.random_pins) ul.append(el("li", null, `${p.name} (${p.code}): ${p.pin}`));
    const pr = el("button", "btn btn-ghost btn-sm", "طباعة"); pr.type = "button";
    pr.addEventListener("click", () => window.print());
    pins.append(ul, pr);
    box.append(pins);
  }
  const tbl = el("table", "imp-tbl");
  const hr = el("tr");
  for (const h of ["", "الرقم", "الاسم", "القسم", "المسمى", "الجوال", "ملاحظات"]) hr.append(el("th", null, h));
  tbl.append(hr);
  const order = { error: 0, create: 1, update: 2, skip: 3 };
  for (const x of [...r.rows].sort((a, b) => order[a.action] - order[b.action])) {
    const tr = el("tr", "a-" + x.action);
    tr.append(el("td", null, IMP_ACTION[x.action] + (x.active ? "" : " · أرشيف")), el("td", null, x.code || "—"),
      el("td", null, x.name), el("td", null, x.department || "—"), el("td", null, x.job_title || "—"),
      el("td", null, x.mobile || "—"), el("td", "imp-note", [...x.errors, ...x.warnings].join(" · ")));
    tbl.append(tr);
  }
  const sc = el("div", "imp-scroll"); sc.append(tbl);
  box.append(sc);
}

$("emp-import").addEventListener("click", importDialog);
