"use strict";
// جهاز البصمة الثابت في المصنع: رقم وظيفي ← رمز سري ← حركة ← رجوع تلقائي

const IDLE_MS = 30_000;     // يرجع للوحة الأرقام إذا ما ضغط الموظف شي
const DONE_MS = 4_000;      // مدة عرض رسالة النجاح
const deviceStore = makeStore("picker_kiosk_device");

let deviceToken = deviceStore.get();
let session = null;         // توكن قصير للموظف الحالي
let data = null, receivedAt = 0;
let clockOffset = 0;
let step = "code", code = "", pin = "";
let busy = false;
let idleTimer, doneTimer;

const api = makeApi(() => ({
  ...(deviceToken ? { "X-Device-Token": deviceToken } : {}),
  ...(session ? { Authorization: `Bearer ${session}` } : {}),
}));

function show(id) {
  for (const s of ["k-setup", "k-pad", "k-emp", "k-done"]) $(s).hidden = s !== id;
}

// ---------- الساعة ----------
function tickClock() {
  const now = new Date(Date.now() + clockOffset);
  $("k-clock").textContent = fmtTime(now);
  $("k-date").textContent = fmtDate(now);
  if (data && !$("k-emp").hidden) renderEmpLive();
}

// ---------- إعداد الجهاز ----------
async function activate(tokenValue) {
  deviceToken = tokenValue.trim();
  const me = await api("/api/kiosk/me");
  deviceStore.set(deviceToken);
  setTZ(me.timezone);
  clockOffset = new Date(me.server_time).getTime() - Date.now();
  $("k-device").textContent = `📍 ${me.location || me.name}`;
  resetPad();
}

$("setup-form").addEventListener("submit", async (ev) => {
  ev.preventDefault();
  $("setup-error").hidden = true;
  try {
    await activate($("setup-code").value);
  } catch (err) {
    deviceToken = null;
    $("setup-error").textContent = err.message;
    $("setup-error").hidden = false;
  }
});

// ---------- لوحة الأرقام ----------
const KEYS = ["1", "2", "3", "4", "5", "6", "7", "8", "9", "del", "0", "ok"];
for (const k of KEYS) {
  const b = document.createElement("button");
  b.className = "key" + (k === "del" ? " key-fn" : k === "ok" ? " key-ok" : "");
  b.textContent = k === "del" ? "مسح" : k === "ok" ? "التالي" : k;
  b.dataset.key = k;
  b.addEventListener("click", () => press(k));
  $("keypad").append(b);
}

function resetPad(error = "") {
  const rd = document.getElementById("reason-dlg");
  if (rd && rd.open) rd.close();
  session = null; data = null;
  step = "code"; code = ""; pin = "";
  clearTimeout(idleTimer); clearTimeout(doneTimer);
  $("pad-error").textContent = error;
  renderPad();
  show("k-pad");
}

function renderPad() {
  $("pad-title").textContent = step === "code" ? "أدخل رقمك الوظيفي" : "أدخل الرمز السري";
  $("pad-sub").textContent = step === "code" ? "ثم الرمز السري" : `الرقم الوظيفي ${code}`;
  $("keypad").querySelector('[data-key="ok"]').textContent = step === "code" ? "التالي" : "دخول";
  const d = $("pad-display");
  d.replaceChildren();
  const value = step === "code" ? code : pin;
  if (!value) {
    const p = document.createElement("span");
    p.className = "placeholder";
    p.textContent = step === "code" ? "الرقم الوظيفي" : "••••";
    d.append(p);
  } else if (step === "code") {
    d.textContent = value;
  } else {
    for (let i = 0; i < value.length; i++) { const s = document.createElement("span"); s.className = "dot"; d.append(s); }
  }
  for (const b of $("keypad").children) b.disabled = busy;
}

async function press(k) {
  if (busy || $("k-pad").hidden) return;
  $("pad-error").textContent = "";
  if (k === "del") {
    if (step === "code") code = code.slice(0, -1);
    else if (pin) pin = pin.slice(0, -1);
    else step = "code";           // مسح على رمز فاضي = رجوع للرقم الوظيفي
  } else if (k === "ok") {
    if (step === "code") { if (code) step = "pin"; }
    else if (pin.length >= 4) return login();
    else $("pad-error").textContent = "الرمز السري 4 أرقام على الأقل";
  } else {
    if (step === "code" && code.length < 12) code += k;
    else if (step === "pin" && pin.length < 12) pin += k;
  }
  renderPad();
  armIdle();
}

document.addEventListener("keydown", (ev) => {
  if ($("k-pad").hidden || $("confirm").open) return;
  if (/^[0-9]$/.test(ev.key)) press(ev.key);
  else if (ev.key === "Backspace") press("del");
  else if (ev.key === "Enter") press("ok");
  else if (ev.key === "Escape") resetPad();
});

async function login() {
  busy = true; renderPad();
  try {
    const res = await api("/api/kiosk/login", { method: "POST", body: JSON.stringify({ code, pin }) });
    session = res.token;
    accept(res);
    busy = false;
    show("k-emp");
    renderEmp();
    armIdle();
  } catch (err) {
    if (err.status === 401 && /الجهاز/.test(err.message)) return deviceLost(err.message);
    step = "code"; code = ""; pin = "";
    $("pad-error").textContent = err.message;
  } finally {
    busy = false; renderPad();
  }
}

function deviceLost(msg) {
  deviceStore.clear(); deviceToken = null;
  $("setup-error").textContent = msg; $("setup-error").hidden = false;
  show("k-setup");
}

// ---------- الموظف ----------
function accept(payload) {
  data = payload; receivedAt = performance.now();
  setTZ(payload.timezone);
  clockOffset = new Date(payload.server_time).getTime() - Date.now();
}

function renderEmp() {
  $("ke-name").textContent = data.employee.name;
  $("ke-code").textContent = `EMPLOYEE · ${data.employee.code}`;
  const pill = $("ke-pill");
  const finished = data.state === "off" && data.events.length > 0;
  pill.className = "pill " + (finished ? "done" : data.state);
  pill.textContent = finished ? "انصرفت"
    : data.current_exit ? `خارج الصالة · ${data.current_exit.reason}` : STATE_UI[data.state];
  if (data.current_exit && data.current_exit.counts_as_work) pill.className = "pill working";

  const box = $("ke-actions");
  box.replaceChildren();
  orderedActions(data).forEach((action, i) => {
    const b = document.createElement("button");
    b.className = "btn " + (i === 0 ? "btn-primary" : "btn-outline");
    b.textContent = KIOSK_LABELS[action] || ACTION_UI[action].label;
    b.disabled = busy;
    b.addEventListener("click", () => onAction(action));
    box.append(b);
  });
  renderEmpLive();
}

function renderEmpLive() {
  const { worked, brk, breakLeft } = liveValues(data, receivedAt);
  $("ke-worked").textContent = hm(worked);
  const left = data.required_seconds - worked;
  $("ke-worked-sub").textContent = left > 0 ? `المتبقي ${hm(left)} من ${data.required_seconds / 3600} ساعات` : `أكملت الساعات · إضافي ${hm(-left)}`;
  const over = breakLeft < 0;
  $("ke-break").textContent = data.state === "on_break" && !over ? ms(breakLeft) : hm(brk);
  $("ke-break-sub").textContent = over ? `تجاوز ${durationText(-breakLeft)}` : data.state === "on_break" ? "المتبقي من الاستراحة" : `من ${hm(data.break_limit_seconds)}`;
  $("ke-break-stat").classList.toggle("is-over", over);
}

function armIdle() {
  clearTimeout(idleTimer);
  const bar = $("ke-timeout-bar");
  bar.style.transition = "none"; bar.style.transform = "scaleX(1)";
  requestAnimationFrame(() => requestAnimationFrame(() => {
    bar.style.transition = `transform ${IDLE_MS}ms linear`; bar.style.transform = "scaleX(0)";
  }));
  idleTimer = setTimeout(() => { if (!$("confirm").open) resetPad(); }, IDLE_MS);
}

// على جهاز الصالة: البريك = خروج من الصالة
const KIOSK_LABELS = { break_start: "خروج من الصالة", break_end: "العودة إلى الصالة" };

async function onAction(action) {
  if (busy) return;
  armIdle();
  if (action === "check_out" && !(await confirmCheckout(liveValues(data, receivedAt).worked, data.required_seconds))) return armIdle();
  let reason = null;
  if (action === "break_start") {
    reason = await pickReason(data.exit_reasons || [], "ما سبب الخروج؟");
    armIdle();
    if (!reason) return;
  }
  busy = true; renderEmp();
  try {
    const payload = await api("/api/attendance/punch", { method: "POST", body: JSON.stringify({ action, reason_id: reason?.id ?? null }) });
    accept(payload);
    const ev = payload.events[payload.events.length - 1];
    clearTimeout(idleTimer);
    $("kd-title").textContent = action === "break_start" ? `خروج · ${reason.name}`
      : action === "break_end" ? "أهلاً بعودتك إلى الصالة" : ACTION_UI[action].toast;
    $("kd-name").textContent = payload.employee.name;
    $("kd-meta").textContent = action === "check_out"
      ? `${fmtTime(new Date(ev.ts))} · عملت اليوم ${durationText(payload.worked_seconds)}`
      : action === "break_start"
        ? `${fmtTime(new Date(ev.ts))} · تبقّى لك ${durationText(payload.break_remaining_seconds)} من الاستراحة`
        : fmtTime(new Date(ev.ts));
    $("k-done").classList.toggle("is-break", action === "break_start");
    show("k-done");
    try { await api("/api/auth/logout", { method: "POST" }); } catch {}
    doneTimer = setTimeout(() => resetPad(), DONE_MS);
  } catch (err) {
    if (err.status === 401) return resetPad("انتهت المهلة — أدخل رقمك مرة أخرى");
    toast(err.message, true);
  } finally {
    busy = false;
    if (!$("k-emp").hidden) renderEmp();
  }
}

$("ke-cancel").addEventListener("click", async () => {
  try { await api("/api/auth/logout", { method: "POST" }); } catch {}
  resetPad();
});

// ---------- البداية ----------
setInterval(tickClock, 1000);
tickClock();
(async () => {
  const fromUrl = new URLSearchParams(location.search).get("setup");
  if (fromUrl) history.replaceState(null, "", "/kiosk");  // لا نترك الرمز في شريط العنوان
  const candidate = fromUrl || deviceToken;
  if (!candidate) return show("k-setup");
  const start = async () => {
    try { await activate(candidate); }
    catch (err) {
      if (err.status === 401) return deviceLost(err.message);
      // انقطاع مؤقت: لا نلغي تسجيل الجهاز، نعيد المحاولة
      resetPad("تعذّر الاتصال بالخادم — جارٍ إعادة المحاولة…");
      setTimeout(start, 10_000);
    }
  };
  start();
})();
