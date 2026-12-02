"use strict";
// صفحة البصمة من الجوال — تتحقق من الموقع (GPS) قبل كل حركة

const RING_LEN = 2 * Math.PI * 88;
const store = makeStore("picker_hr_token");

let token = store.get();
let data = null;        // آخر رد من السيرفر
let receivedAt = 0;     // performance.now() لحظة استلامه
let clockOffset = 0;    // فرق ساعة السيرفر عن الجهاز (ms)
let busy = false;
let busyLabel = "";

const api = makeApi(() => (token ? { Authorization: `Bearer ${token}` } : {}), () => token && logout(false));
const serverNow = () => new Date(Date.now() + clockOffset);

function accept(payload) {
  data = payload;
  receivedAt = performance.now();
  setTZ(payload.timezone);
  clockOffset = new Date(payload.server_time).getTime() - Date.now();
  render();
  if (payload.employee && payload.employee.must_change_pin) {
    requirePinChange(api, (res) => { token = res.token; store.set(token); refresh(); });
  }
}

// ---------- الموقع ----------
function getPosition() {
  return new Promise((resolve, reject) => {
    if (!("geolocation" in navigator)) return reject(new Error("المتصفح لا يدعم تحديد الموقع"));
    if (!window.isSecureContext) return reject(new Error("يتطلب تحديد الموقع اتصالاً آمناً (https)"));
    navigator.geolocation.getCurrentPosition(
      (pos) => resolve({ lat: pos.coords.latitude, lng: pos.coords.longitude, accuracy: pos.coords.accuracy }),
      (err) => reject(new Error({
        1: "رفضت إذن الموقع — فعّله من إعدادات المتصفح لتتمكن من تسجيل البصمة",
        2: "تعذّر تحديد موقعك — تأكد من تشغيل GPS",
        3: "استغرق تحديد الموقع وقتاً طويلاً — حاول مرة أخرى",
      }[err.code] || "تعذّر تحديد موقعك")),
      { enableHighAccuracy: true, timeout: 15000, maximumAge: 0 },
    );
  });
}

function showLocationStatus(text, ok) {
  const el = $("location-status");
  el.textContent = text;
  el.className = "location-status " + (ok ? "ok" : "bad");
  el.hidden = false;
}

// ---------- العرض ----------
function render() {
  if (!data) return;
  const e = data.employee;
  $("emp-name").textContent = e.name;
  $("emp-code").textContent = `EMPLOYEE · ${e.code}`;
  $("emp-title").textContent = e.job_title || "";
  $("admin-link").hidden = !["manager", "hr", "hr_specialist"].includes(e.role);
  $("sup-link").hidden = e.role !== "supervisor";
  $("required-label").textContent = data.required_seconds ? `من ${hm(data.required_seconds)} ساعات` : "لا يوجد دوام مطلوب اليوم";
  $("first-in").textContent = data.first_check_in ? fmtTime(new Date(data.first_check_in)) : "—";
  $("break-count").textContent = data.break_count ? `(${data.break_count})` : "";

  const pill = $("state-pill");
  const finished = data.state === "off" && data.events.length > 0;
  pill.className = "pill " + (finished ? "done" : data.state);
  pill.textContent = finished ? "انصرفت"
    : data.current_exit ? `خارج الصالة · ${data.current_exit.reason}` : STATE_UI[data.state];
  if (data.current_exit && data.current_exit.counts_as_work) pill.className = "pill working";
  $("hero").classList.toggle("is-break", data.state === "on_break" && !(data.current_exit && data.current_exit.counts_as_work));
  $("state-since").textContent =
    data.current_since ? `منذ ${fmtTime(new Date(data.current_since))}` :
    data.last_check_out ? `الانصراف ${fmtTime(new Date(data.last_check_out))}` : "";

  const day = data.day || {};
  const notice = $("day-notice");
  const perms = (day.permissions || []).map((p) => `${p.from}–${p.to}`).join("، ");
  notice.textContent =
    day.leave ? `لديك ${day.leave} اليوم — أي ساعات عمل تُحتسب عملاً إضافياً.`
    : day.holiday ? `اليوم عطلة رسمية (${day.holiday}) — أي ساعات عمل تُحتسب عملاً إضافياً.`
    : day.workday === false ? "اليوم عطلة أسبوعية — أي ساعات عمل تُحتسب عملاً إضافياً."
    : perms ? `لديك استئذان معتمد ${perms} — المطلوب اليوم ${durationText(data.required_seconds)}.`
    : "";
  notice.hidden = !notice.textContent;

  renderActions();
  renderTimeline();
  tick();
}

function renderActions() {
  const box = $("actions");
  box.replaceChildren();
  if (!data.employee.allow_mobile) {
    $("action-hint").textContent = "تسجيل بصمتك متاح من جهاز المصنع فقط. يمكنك متابعة ساعاتك من هنا.";
    return;
  }
  const order = orderedActions(data);
  order.forEach((action, i) => {
    const b = document.createElement("button");
    b.className = "btn " + (i === 0 ? "btn-primary" : "btn-outline");
    b.textContent = busy && busyLabel && i === 0 ? busyLabel : ACTION_UI[action].label;
    b.dataset.action = action;
    b.disabled = busy;
    b.addEventListener("click", () => onAction(action));
    box.append(b);
  });
  const { breakLeft } = liveValues(data, receivedAt);
  $("action-hint").textContent = {
    off: data.events.length ? "يمكنك تسجيل حضور جديد إذا عدت إلى العمل اليوم." : "ابدأ يومك بتسجيل الحضور. يجب أن تكون داخل موقع العمل.",
    working: data.completed ? "أكملت ساعات الدوام المطلوبة 👏"
      : breakLeft <= 0 ? "استنفدت ساعة الاستراحة لهذا اليوم."
      : `تبقّى لك ${durationText(breakLeft)} من الاستراحة اليوم.`,
    on_break: data.current_exit && data.current_exit.counts_as_work
      ? `خارج الصالة لـ"${data.current_exit.reason}" · يُحتسب الوقت عملاً. سجّل عودتك فور رجوعك.`
      : "سجّل العودة من الاستراحة ليُستأنف العداد.",
  }[data.state];
}

function renderTimeline() {
  const list = $("timeline");
  list.replaceChildren();
  $("timeline-empty").hidden = data.events.length > 0;
  data.events.forEach((ev, i) => {
    const li = document.createElement("li");
    li.className = ev.action;
    const meta = document.createElement("div");
    const label = document.createElement("div");
    label.className = "t-label";
    label.textContent = ev.label;
    meta.append(label);
    if (ev.reason || ev.recorded_by) {
      const m = document.createElement("div");
      m.className = "t-reason";
      m.textContent = [ev.reason, ev.counts_as_work ? "مهمة عمل" : null, ev.recorded_by ? `سجّلها ${ev.recorded_by}` : null]
        .filter(Boolean).join(" · ");
      meta.append(m);
    }
    if (ev.action === "break_end" && i > 0 && data.events[i - 1].action === "break_start") {
      const m = document.createElement("div");
      m.className = "t-meta";
      m.textContent = `مدة الاستراحة ${durationText((new Date(ev.ts) - new Date(data.events[i - 1].ts)) / 1000)}`;
      meta.append(m);
    }
    const time = document.createElement("span");
    time.className = "t-time";
    time.textContent = fmtTime(new Date(ev.ts));
    li.append(meta, time);
    list.append(li);
  });
}

function tick() {
  const now = serverNow();
  $("clock-time").textContent = fmtTime(now);
  $("clock-date").textContent = fmtDate(now);
  if (!data) return;

  const { worked, brk, breakLeft } = liveValues(data, receivedAt);
  const req = data.required_seconds;
  $("worked").textContent = hms(worked);

  // البريك: المستخدم + المتبقي من الساعة أو التجاوز
  const over = breakLeft < 0;
  $("break").textContent = data.state === "on_break" ? ms(Math.max(0, breakLeft)) : hm(brk);
  $("break-stat").classList.toggle("is-over", over);
  $("break-stat").classList.toggle("is-live", data.state === "on_break" && !over);
  $("break-sub").textContent = over ? `تجاوز ${durationText(-breakLeft)}`
    : data.state === "on_break" ? "المتبقي من الاستراحة"
    : `من ${hm(data.break_limit_seconds)}`;
  const note = $("break-note");
  note.classList.toggle("is-alert", over);
  note.textContent = over
    ? `تجاوزت الحد المسموح للاستراحة (${durationText(data.break_limit_seconds)}) بـ ${durationText(-breakLeft)}.`
    : "لا تُحتسب الاستراحة من ساعات الدوام. الحد الأقصى ساعة في اليوم.";

  const extra = worked - req;
  $("remaining").parentElement.classList.toggle("is-done", extra >= 0);
  $("remaining-label").textContent = extra >= 0 ? "إضافي" : "المتبقي";
  $("remaining").textContent = extra >= 0 ? "+" + hm(extra) : hm(-extra);
  const pct = req > 0 ? Math.min(1, worked / req) : worked > 0 ? 1 : 0;
  $("ring-bar").style.strokeDashoffset = String(RING_LEN * (1 - pct));

  if (data.state === "working" && !data.completed && extra >= 0) {
    data.completed = true;
    renderActions();
  }
}

// ---------- الحركات ----------
async function onAction(action) {
  if (busy) return;
  if (action === "check_out" && !(await confirmCheckout(liveValues(data, receivedAt).worked, data.required_seconds))) return;

  let reason = null;
  if (action === "break_start") {
    reason = await pickReason(data.exit_reasons || [], "سبب الخروج");
    if (!reason) return;
  }
  busy = true; busyLabel = "جارٍ تحديد موقعك…";
  renderActions();
  try {
    const pos = await getPosition();
    busyLabel = "جارٍ التسجيل…"; renderActions();
    const payload = await api("/api/attendance/punch", { method: "POST", body: JSON.stringify({ action, ...pos, reason_id: reason?.id ?? null }) });
    const ev = payload.events[payload.events.length - 1];
    accept(payload);
    showLocationStatus("📍 تم التحقق من موقعك", true);
    toast(`${ACTION_UI[action].toast} · ${fmtTime(new Date(ev.ts))}`);
  } catch (err) {
    if (err.status === 403 || !err.status) showLocationStatus("📍 " + err.message, false);
    toast(err.message, true);
    refresh();
  } finally {
    busy = false; busyLabel = "";
    if (data) renderActions();
  }
}

// ---------- التنقل ----------
async function refresh() {
  if (!token) return;
  try { accept(await api("/api/attendance/today")); } catch (err) { if (token) toast(err.message, true); }
  loadRequests();
  loadMyInquiries();
}

// ---------- المساءلات ----------
function mk(tag, cls, text) {
  const e = document.createElement(tag);
  if (cls) e.className = cls;
  if (text != null) e.textContent = text;
  return e;
}
async function loadMyInquiries() {
  if (!token) return;
  try {
    const r = await api("/api/my/inquiries");
    const box = $("my-inq");
    box.replaceChildren();
    $("inquiries-card").hidden = r.inquiries.length === 0;
    for (const q of r.inquiries) {
      const item = mk("div", "inq-mine-item" + (q.status === "awaiting_reply" ? " is-wait" : ""));
      const top = mk("div", "inq-top");
      top.append(mk("span", "inq-cat", q.category_label), mk("span", "inq-status " +
        ({ awaiting_reply: "s-wait", replied: "s-reply", decided: "s-done" }[q.status] || ""),
        q.status === "awaiting_reply" ? "مطلوب ردك" : q.status === "replied" ? "تم الرد — بانتظار القرار" : q.status_label));
      item.append(top, mk("p", "inq-meta", `${fmtShortDate(q.work_date)} · من ${q.created_by_name}`), mk("p", "inq-text", q.details));
      if (q.reply) item.append(mk("p", "inq-text inq-reply", `ردك: ${q.reply}`));
      if (q.status === "decided") {
        item.append(mk("p", "inq-text", `القرار: ${q.decision_label}` + (q.deduction_days ? ` ${q.deduction_days} يوم` : "") +
          (q.decision_note ? ` — ${q.decision_note}` : "")));
      }
      if (q.status === "awaiting_reply") {
        const f = mk("form", "inq-reply-form");
        const ta = mk("textarea");
        ta.rows = 3; ta.maxLength = 2000; ta.required = true; ta.placeholder = "اكتب ردك أو عذرك";
        const due = mk("p", "inq-meta", `آخر موعد للرد: ${fmtShortDate(q.reply_due.slice(0, 10))} ${fmtTime(new Date(q.reply_due))}`);
        const go = mk("button", "btn btn-primary btn-block", "إرسال الرد");
        f.append(ta, due, go);
        f.addEventListener("submit", async (ev) => {
          ev.preventDefault();
          if (ta.value.trim().length < 2) return toast("اكتب ردك", true);
          go.disabled = true;
          try {
            await api(`/api/my/inquiries/${q.id}/reply`, { method: "POST", body: JSON.stringify({ reply: ta.value.trim() }) });
            toast("تم إرسال ردك"); loadMyInquiries();
          } catch (err) { toast(err.message, true); go.disabled = false; }
        });
        item.append(f);
      }
      box.append(item);
    }
  } catch {}
}

// ---------- طلباتي ----------
let leaveTypes = {};
let leaveTypesFull = [];
async function loadRequests() {
  if (!token) return;
  try {
    const r = await api("/api/leaves");
    leaveTypes = r.leave_types;
    leaveTypesFull = r.types || [];
    renderRequests(r);
    loadAttRequests();
    loadAssignments();
  } catch {}
}

function renderRequests(r) {
  const list = $("req-list");
  list.replaceChildren();
  $("req-empty").hidden = r.requests.length > 0;
  const b = r.annual_balance;
  const bal = $("req-balance");
  bal.replaceChildren();
  const big = document.createElement("div");
  big.className = "bal-num";
  big.textContent = fmtDays(Math.max(0, b.available));
  const lbl = document.createElement("div");
  lbl.className = "bal-text";
  lbl.append(`يوم متاح من رصيد الإجازة السنوية ${r.year}`);
  const sub = document.createElement("div");
  sub.className = "bal-sub";
  const parts = [`الرصيد ${fmtDays(b.total)}`, `المستخدم ${fmtDays(b.used)}`];
  if (b.pending) parts.push(`محجوز لطلبات معلقة ${fmtDays(b.pending)}`);
  sub.textContent = parts.join(" · ");
  const txt = document.createElement("div");
  txt.append(lbl, sub);
  bal.append(big, txt);
  bal.classList.toggle("is-empty", b.available <= 0);
  const hasBal = new Set((r.types || []).filter((t) => t.balance).map((t) => t.code));
  const used = Object.entries(r.used_this_year).filter(([k]) => !hasBal.has(k))
    .map(([k, v]) => `${leaveTypes[k] || k}: ${v} يوم`).join(" · ");
  const limited = (r.types || []).filter((t) => !t.uses_annual && t.balance)
    .map((t) => `${t.name}: متبقٍ ${fmtDays(Math.max(0, t.balance.remaining))} من ${fmtDays(t.balance.total)}`);
  $("req-used").textContent = [...limited, used ? `إجازات أخرى في ${r.year}: ${used}` : ""].filter(Boolean).join(" · ");
  const today = isoDate(serverNow());
  for (const q of r.requests.slice(0, 8)) {
    const li = document.createElement("li");
    li.className = "req-item";
    const top = document.createElement("div");
    top.className = "req-top";
    const title = document.createElement("span");
    title.className = "req-title";
    title.textContent = q.type_label;
    const st = document.createElement("span");
    st.className = "status " + q.status;
    st.textContent = q.status_label;
    top.append(title, st);
    const meta = document.createElement("div");
    meta.className = "req-meta";
    meta.textContent = requestText(q);
    li.append(top, meta);
    if (q.decision_note) {
      const n = document.createElement("div");
      n.className = "req-note";
      n.textContent = q.decision_note;
      li.append(n);
    }
    if (q.attachments && q.attachments.length) {
      const a = document.createElement("div");
      a.className = "req-meta";
      a.textContent = `📎 ${q.attachments.map((x) => x.filename).join("، ")}`;
      li.append(a);
    }
    if (q.status === "pending" || (q.status === "approved" && q.start_date > today)) {
      const acts = document.createElement("div");
      acts.className = "req-actions";
      const b = document.createElement("button");
      b.className = "btn btn-ghost btn-sm danger";
      b.textContent = "إلغاء الطلب";
      b.addEventListener("click", () => cancelRequest(q));
      acts.append(b);
      if (q.kind === "leave") {
        const up = document.createElement("label");
        up.className = "btn btn-ghost btn-sm";
        up.textContent = "إرفاق ملف";
        const inp = document.createElement("input");
        inp.type = "file"; inp.hidden = true; inp.accept = "application/pdf,image/jpeg,image/png,image/webp,image/heic";
        inp.addEventListener("change", async () => {
          if (!inp.files[0]) return;
          try { await uploadAttachment(q.id, inp.files[0]); toast("تم إرفاق الملف"); loadRequests(); }
          catch (e) { toast(e.message, true); }
        });
        up.append(inp);
        acts.append(up);
      }
      li.append(acts);
    }
    list.append(li);
  }
}

async function cancelRequest(q) {
  if (!(await confirmDialog("إلغاء الطلب", `إلغاء طلب ${q.type_label} (${requestText(q)})؟`, "إلغاء الطلب"))) return;
  try { await api(`/api/leaves/${q.id}/cancel`, { method: "POST" }); toast("تم إلغاء الطلب"); loadRequests(); refresh(); }
  catch (err) { toast(err.message, true); }
}

const fmtDays = (n) => (Math.round(n * 2) / 2).toString();

function reqKind() { return $("req-form").querySelector("[name=kind]:checked").value; }

function typeHint() {
  const f = $("req-form");
  const t = leaveTypesFull.find((x) => x.code === f.leave_type.value);
  const parts = [];
  if (t) {
    if (t.notice_days) parts.push(`تُقدَّم قبل ${t.notice_days} أيام على الأقل`);
    if (!t.needs_approval) parts.push("تُعتمد تلقائياً ويُبلَّغ مديرك");
    if (t.deduct_percent >= 100) parts.push("تُخصم من الراتب");
    else if (t.deduct_percent > 0) parts.push(`يُخصم ${t.deduct_percent}% من أجر أيامها`);
    if (t.balance && !t.uses_annual) parts.push(`المتبقي ${fmtDays(Math.max(0, t.balance.available))} من ${fmtDays(t.balance.total)}`);
    if (t.needs_attachment) parts.push("يلزم إرفاق مستند (مثل التقرير الطبي)");
  }
  $("req-type-hint").textContent = parts.join(" · ");
  $("req-attach-field").hidden = !(t && t.needs_attachment);
}

async function uploadAttachment(requestId, file) {
  const res = await fetch(`/api/leaves/${requestId}/attachments`, {
    method: "POST", body: file,
    headers: { "Content-Type": file.type || "application/octet-stream", "X-Filename": encodeURIComponent(file.name),
               Authorization: `Bearer ${token}` },
  });
  if (!res.ok) {
    const b = await res.json().catch(() => ({}));
    throw new Error(typeof b.detail === "string" ? b.detail : "تعذّر رفع المرفق");
  }
}
let previewSeq = 0;
async function previewLeave() {
  const f = $("req-form");
  const seq = ++previewSeq;
  const start = f.start_date.value, end = f.end_date.value || start;
  if (!start || end < start) { $("req-summary").textContent = ""; return; }
  try {
    const p = await api(`/api/leaves/preview?start=${start}&end=${end}&leave_type=${f.leave_type.value}`);
    if (seq !== previewSeq) return;  // رد قديم
    const el2 = $("req-summary");
    el2.classList.remove("is-alert");
    if (!p.days) { el2.textContent = "الفترة كلها أيام عطلة — لا حاجة إلى إجازة"; el2.classList.add("is-alert"); return; }
    const counted = p.count_mode === "workdays" && p.days !== p.calendar_days
      ? `${daysWord(p.days)} دوام (من أصل ${daysWord(p.calendar_days)} — لا تُحتسب العطل)` : daysWord(p.days);
    let txt = `المدة: ${counted}`;
    if (p.years) {
      const bad = p.years.find((y) => y.after < 0);
      if (bad) {
        txt += ` · رصيدك المتاح في ${bad.year} ${daysWord(Math.max(0, bad.available))} والطلب فيها ${daysWord(bad.days)}`;
        el2.classList.add("is-alert");
      } else if (p.years.length === 1) {
        txt += ` · يتبقى من رصيدك ${daysWord(p.years[0].after)}`;
      } else {
        txt += " · يتبقى من رصيدك " + p.years.map((y) => `${y.year}: ${daysWord(y.after)}`).join("، ");
      }
    }
    el2.textContent = txt;
  } catch { /* المعاينة اختيارية */ }
}

function updateReqForm() {
  const f = $("req-form"), leave = reqKind() === "leave";
  $("req-leave-fields").hidden = !leave;
  $("req-perm-fields").hidden = leave;
  let txt = "";
  if (leave) { typeHint(); previewLeave(); return; }
  $("req-summary").classList.remove("is-alert");
  if (f.from_time.value && f.to_time.value) {
    const [h1, m1] = f.from_time.value.split(":").map(Number), [h2, m2] = f.to_time.value.split(":").map(Number);
    const mins = h2 * 60 + m2 - (h1 * 60 + m1);
    if (mins > 0) txt = `المدة: ${durationText(mins * 60)}`;
  }
  $("req-summary").textContent = txt;
}

$("req-new").addEventListener("click", () => {
  const f = $("req-form");
  f.reset();
  $("req-error").hidden = true;
  f.leave_type.replaceChildren(...Object.entries(leaveTypes).map(([k, v]) => { const o = document.createElement("option"); o.value = k; o.textContent = v; return o; }));
  const today = isoDate(serverNow());
  f.start_date.value = today; f.end_date.value = today; f.perm_date.value = today;
  updateReqForm();
  $("req-dlg").showModal();
});
$("req-form").addEventListener("input", updateReqForm);
$("req-form").addEventListener("change", (ev) => {
  const f = $("req-form");
  if (ev.target.name === "start_date" && (!f.end_date.value || f.end_date.value < f.start_date.value)) f.end_date.value = f.start_date.value;
  updateReqForm();
});
$("req-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target, err = $("req-error");
  err.hidden = true;
  const body = reqKind() === "leave"
    ? { kind: "leave", leave_type: f.leave_type.value, start_date: f.start_date.value, end_date: f.end_date.value || f.start_date.value }
    : { kind: "permission", start_date: f.perm_date.value, from_time: f.from_time.value, to_time: f.to_time.value };
  body.reason = f.reason.value.trim() || null;
  if (!body.start_date) { err.textContent = "حدد التاريخ"; err.hidden = false; return; }
  if (body.kind === "permission" && (!body.from_time || !body.to_time)) { err.textContent = "حدد وقت البداية والنهاية"; err.hidden = false; return; }
  try {
    const created = await api("/api/leaves", { method: "POST", body: JSON.stringify(body) });
    const file = body.kind === "leave" && f.attachment.files[0];
    if (file) {
      try { await uploadAttachment(created.id, file); }
      catch (e) { toast(`أُرسل الطلب، لكن تعذّر رفع المرفق: ${e.message}`, true); }
    }
    $("req-dlg").close();
    if (!file || created.status === "approved") {
      toast(created.status === "approved" ? "تم تسجيل الإجازة" : "تم إرسال الطلب — بانتظار اعتماد مديرك");
    }
    loadRequests();
  } catch (e) { err.textContent = e.message; err.hidden = false; }
});

function showLogin() {
  $("punch-view").hidden = true;
  $("login-view").hidden = false;
  $("code").focus();
}
let bell = null;
function showPunch() {
  $("login-view").hidden = true;
  $("punch-view").hidden = false;
  if (!bell) {
    bell = initBell($("bell-slot"), api, {
      isActive: () => !!token,
      onOpenLink(link) {
        if (link === "/#requests") { $("requests-card").scrollIntoView({ behavior: "smooth" }); loadRequests(); return true; }
        if (link === "/#inquiries") {
          loadMyInquiries().then(() => $("inquiries-card").scrollIntoView({ behavior: "smooth" })); return true;
        }
        if (link === "/") { window.scrollTo({ top: 0, behavior: "smooth" }); refresh(); return true; }
        return false;
      },
    });
  }
}

async function logout(callServer = true) {
  if (callServer && token) { try { await api("/api/auth/logout", { method: "POST" }); } catch {} }
  token = null; data = null; store.clear();
  if (bell) { bell.destroy(); bell = null; }
  $("location-status").hidden = true;
  showLogin();
}

$("login-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const err = $("login-error");
  err.hidden = true;
  const btn = ev.submitter;
  btn.disabled = true;
  try {
    const res = await api("/api/auth/login", {
      method: "POST",
      body: JSON.stringify({ code: $("code").value.trim(), pin: $("pin").value }),
    });
    token = res.token;
    store.set(token);
    $("login-form").reset();
    showPunch();
    await refresh();
  } catch (e) {
    err.textContent = e.message;
    err.hidden = false;
  } finally {
    btn.disabled = false;
  }
});
$("logout").addEventListener("click", () => logout());

setInterval(tick, 1000);
setInterval(refresh, 60_000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refresh(); });

if (token) {
  showPunch();
  refresh().then(() => {
    if (location.hash === "#requests") $("requests-card").scrollIntoView();
    if (location.hash === "#inquiries") loadMyInquiries().then(() => $("inquiries-card").scrollIntoView());
  });
} else { showLogin(); }
tick();


// ---------- طلبات الحضور وإبلاغ الغياب ----------
const ATT_HINTS = {
  forgot_in: "يُعتمد من مديرك المباشر ثم الموارد البشرية، وتُضاف بصمة الحضور بالوقت الذي تحدده.",
  forgot_out: "يُعتمد من مديرك المباشر ثم الموارد البشرية، وتُضاف بصمة الانصراف.",
  correct: "يُعدَّل وقت البصمة الموجودة بعد الاعتماد.",
  offsite: "حدّد وقت بداية العمل خارج الموقع ونهايته؛ يُحتسب حضوراً بعد الاعتماد.",
  absence: "يُقبل إشعار اليوم حتى مضي ساعة على بداية دوامك. الغياب بإشعار يُخصم يوماً، وبدونه يُخصم أجر اليوم مع جزاء.",
};
const ATT_STATUS_CLASS = { pending: "pending", approved: "approved", rejected: "rejected", cancelled: "rejected" };

function updateAttForm() {
  const f = $("att-form");
  const k = f.kind.value;
  $("att-action-f").hidden = k !== "correct";
  $("att-t2f").hidden = k !== "offsite";
  $("att-times").hidden = k === "absence";
  $("att-t1").textContent = k === "offsite" ? "من" : "الوقت الصحيح";
  $("att-reason-l").textContent = k === "absence" ? "سبب الغياب (اختياري)" : "السبب";
  $("att-hint").textContent = ATT_HINTS[k];
}
$("att-form").kind.addEventListener("change", updateAttForm);

$("att-new").addEventListener("click", () => {
  const f = $("att-form");
  f.reset();
  $("att-error").hidden = true;
  f.work_date.value = isoDate(serverNow());
  f.work_date.max = isoDate(new Date(serverNow().getTime() + 30 * 86400000));
  updateAttForm();
  $("att-dlg").showModal();
});

$("att-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  const k = f.kind.value;
  const err = $("att-error");
  err.hidden = true;
  try {
    if (k === "absence") {
      await api("/api/my/absence-notices", { method: "POST", body: JSON.stringify({ date: f.work_date.value, note: f.reason.value.trim() || null }) });
      toast("تم تسجيل إشعار الغياب وإبلاغ مديرك");
    } else {
      await api("/api/my/attendance-requests", { method: "POST", body: JSON.stringify({
        kind: k, work_date: f.work_date.value, time_from: f.time_from.value, time_to: k === "offsite" ? f.time_to.value : null,
        action: k === "correct" ? f.action.value : null, reason: f.reason.value.trim() }) });
      toast("أُرسل طلبك إلى مديرك المباشر");
    }
    $("att-dlg").close();
    loadAttRequests();
  } catch (e) { err.textContent = e.message; err.hidden = false; }
});

async function loadAttRequests() {
  if (!token) return;
  try {
    const r = await api("/api/my/attendance-requests");
    const ul = $("att-list");
    ul.replaceChildren();
    $("att-h").hidden = r.requests.length === 0;
    $("att-month").textContent = `· هذا الشهر: ${r.month_count}`;
    for (const q of r.requests.slice(0, 10)) {
      const li = document.createElement("li");
      li.className = "req-item";
      const t = document.createElement("div");
      t.textContent = `${q.kind_label} — ${q.work_date} ${q.time_from}${q.time_to ? "–" + q.time_to : ""}`;
      const st = document.createElement("span");
      st.className = "status " + (ATT_STATUS_CLASS[q.status] || "");
      st.textContent = q.status_label;
      li.append(t, st);
      if (q.status === "pending") {
        const b = document.createElement("button");
        b.className = "btn btn-ghost btn-sm"; b.type = "button"; b.textContent = "إلغاء";
        b.addEventListener("click", async () => { try { await api(`/api/my/attendance-requests/${q.id}/cancel`, { method: "POST" }); loadAttRequests(); } catch (e) { toast(e.message, true); } });
        li.append(b);
      }
      ul.append(li);
    }
  } catch {}
}

// ---------- الانتداب ----------
let asgInfo = null;
function updateAsgSummary() {
  const f = $("asg-form");
  if (!asgInfo || !f.start_date.value || !f.end_date.value) { $("asg-summary").textContent = ""; return; }
  const days = Math.round((new Date(f.end_date.value) - new Date(f.start_date.value)) / 86400000) + 1;
  $("asg-summary").textContent = days > 0 ? `${days} يوم × ${asgInfo.daily_allowance} ريال = ${days * asgInfo.daily_allowance} ريال (${asgInfo.level})` : "";
}
$("asg-form").addEventListener("input", updateAsgSummary);
$("asg-new").addEventListener("click", () => {
  const f = $("asg-form");
  f.reset(); $("asg-error").hidden = true;
  f.start_date.value = f.end_date.value = isoDate(serverNow());
  updateAsgSummary();
  $("asg-dlg").showModal();
});
$("asg-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  const f = ev.target;
  try {
    await api("/api/my/assignments", { method: "POST", body: JSON.stringify({
      destination: f.destination.value.trim(), start_date: f.start_date.value, end_date: f.end_date.value, reason: f.reason.value.trim() || null }) });
    $("asg-dlg").close(); toast("أُرسل طلب الانتداب إلى مديرك المباشر"); loadAssignments();
  } catch (e) { $("asg-error").textContent = e.message; $("asg-error").hidden = false; }
});
async function loadAssignments() {
  if (!token) return;
  try {
    const r = await api("/api/my/assignments");
    asgInfo = r;
    $("asg-new").hidden = !r.enabled;
    $("asg-h").hidden = !r.requests.length;
    $("asg-now").hidden = !r.active_now;
    if (r.active_now) $("asg-now").textContent = `أنت منتدب الآن إلى ${r.active_now} — يمكنك البصمة من أي مكان (يُحفظ موقعك).`;
    const ul = $("asg-list");
    ul.replaceChildren();
    for (const q of r.requests.slice(0, 8)) {
      const li = document.createElement("li"); li.className = "req-item";
      const t = document.createElement("div");
      t.textContent = `${q.destination} — ${q.start_date} إلى ${q.end_date} (${q.total} ريال)`;
      const st = document.createElement("span");
      st.className = "status " + (q.status === "approved" ? "approved" : q.status === "pending" ? "pending" : "rejected");
      st.textContent = q.status_label;
      li.append(t, st);
      if (q.status === "pending") {
        const b = document.createElement("button"); b.className = "btn btn-ghost btn-sm"; b.type = "button"; b.textContent = "إلغاء";
        b.addEventListener("click", async () => { try { await api(`/api/my/assignments/${q.id}/cancel`, { method: "POST" }); loadAssignments(); } catch (e) { toast(e.message, true); } });
        li.append(b);
      }
      ul.append(li);
    }
  } catch {}
}
