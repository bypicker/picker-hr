"use strict";
// أدوات مشتركة بين صفحة الجوال وجهاز المصنع ولوحة المدير

const $ = (id) => document.getElementById(id);

const ACTION_UI = {
  check_in:    { label: "تسجيل حضور",    toast: "تم تسجيل الحضور" },
  break_start: { label: "بدء الاستراحة",   toast: "بدأت الاستراحة — العداد متوقف" },
  break_end:   { label: "العودة من الاستراحة", toast: "أهلاً بعودتك — استُؤنف العداد" },
  check_out:   { label: "انصراف",         toast: "تم تسجيل الانصراف" },
};
const STATE_UI = { off: "خارج الدوام", working: "على رأس العمل", on_break: "في الاستراحة" };

function makeStore(key) {
  return {
    get() { try { return localStorage.getItem(key); } catch { return null; } },
    set(v) { try { localStorage.setItem(key, v); } catch {} },
    clear() { try { localStorage.removeItem(key); } catch {} },
  };
}

const pad = (n) => String(Math.floor(n)).padStart(2, "0");
function hms(sec) { sec = Math.max(0, Math.floor(sec)); return `${pad(sec / 3600)}:${pad((sec % 3600) / 60)}:${pad(sec % 60)}`; }
function hm(sec)  { sec = Math.max(0, Math.floor(sec)); return `${pad(sec / 3600)}:${pad((sec % 3600) / 60)}`; }
function ms(sec)  { sec = Math.max(0, Math.floor(sec)); return `${pad(sec / 60)}:${pad(sec % 60)}`; }
function durationText(sec) {
  sec = Math.max(0, sec);
  if (sec < 60) return "أقل من دقيقة";
  const h = Math.floor(sec / 3600), m = Math.floor((sec % 3600) / 60);
  if (h && m) return `${h} س ${m} د`;
  if (h) return `${h} ساعة`;
  return `${m} دقيقة`;
}

const LOCALE = "ar-SA-u-nu-latn-ca-gregory";
let TZ = "Asia/Riyadh";
const setTZ = (tz) => { if (tz) TZ = tz; };
const fmtTime = (d) => new Intl.DateTimeFormat(LOCALE, { timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: true }).format(d);
const fmtDate = (d) => new Intl.DateTimeFormat(LOCALE, { timeZone: TZ, weekday: "long", day: "numeric", month: "long", year: "numeric" }).format(d);

/** طلب للسيرفر. headers() ترجع الهيدرات الحالية (توكن/جهاز). */
function makeApi(headers, onUnauthorized) {
  return async function api(path, options = {}) {
    let res;
    try {
      res = await fetch(path, { ...options, headers: { "Content-Type": "application/json", ...headers() } });
    } catch {
      throw new Error("تعذّر الاتصال بالخادم — تحقق من اتصال الإنترنت");
    }
    const body = await res.json().catch(() => ({}));
    if (res.status === 401 && onUnauthorized) onUnauthorized(body);
    if (!res.ok) {
      const msg = typeof body.detail === "string" ? body.detail
        : Array.isArray(body.detail) ? "تحقق من البيانات المدخلة" : "حدث خطأ غير متوقع، حاول مرة أخرى";
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return body;
  };
}

let toastTimer;
function toast(msg, isError = false) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.toggle("error", isError);
  t.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => (t.hidden = true), isError ? 5000 : 3500);
}

function confirmDialog(title, body, okLabel) {
  const dlg = $("confirm");
  $("confirm-title").textContent = title;
  $("confirm-body").textContent = body;
  $("confirm-ok").textContent = okLabel;
  return new Promise((resolve) => {
    dlg.addEventListener("close", () => resolve(dlg.returnValue === "ok"), { once: true });
    dlg.showModal();
  });
}

/** رسالة تأكيد الانصراف (مع تنبيه إذا ما اكتملت الساعات). */
function confirmCheckout(worked, required) {
  const left = required - worked;
  return left > 60
    ? confirmDialog("لم تكتمل ساعات الدوام",
        `عملت ${durationText(worked)} من ${required / 3600} ساعات. المتبقي ${durationText(left)}. هل تريد الانصراف الآن؟`,
        "انصراف")
    : confirmDialog("تأكيد الانصراف", `إجمالي عملك اليوم ${durationText(worked)}.`, "انصراف");
}

/** القيم الحية بين تحديثات السيرفر. */
function liveValues(data, receivedAt) {
  const elapsed = (performance.now() - receivedAt) / 1000;
  // الخروج لمهمة عمل: الوقت ينحسب عمل مو بريك
  const workExit = data.state === "on_break" && data.current_exit && data.current_exit.counts_as_work;
  const worked = data.worked_seconds + (data.state === "working" || workExit ? elapsed : 0);
  const brk = data.break_seconds + (data.state === "on_break" && !workExit ? elapsed : 0);
  return { worked, brk, breakLeft: data.break_limit_seconds - brk };
}

/** الزر الرئيسي (مرجاني) — نقطة تركيز واحدة حسب دليل الهوية. */
function orderedActions(data) {
  const allowed = data.allowed_actions;
  let primary = allowed[0];
  if (data.state === "working") {
    const noBreakLeft = data.break_seconds >= data.break_limit_seconds;
    primary = data.completed || noBreakLeft ? "check_out" : "break_start";
  }
  return [primary, ...allowed.filter((a) => a !== primary)];
}

// إغلاق أي نافذة بزر [data-close]
document.addEventListener("click", (ev) => {
  const b = ev.target.closest("[data-close]");
  if (b) b.closest("dialog").close();
});

/** تاريخ YYYY-MM-DD بتوقيت الشركة. */
function isoDate(d) {
  return new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" }).format(d);
}
const fmtShortDate = (iso) => new Intl.DateTimeFormat(LOCALE, { timeZone: "UTC", weekday: "short", day: "numeric", month: "short" })
  .format(new Date(iso + "T00:00:00Z"));

/** وصف مختصر لطلب إجازة/استئذان. */
function requestText(r) {
  if (r.kind === "permission") return `${fmtShortDate(r.start_date)} · ${r.from_time}–${r.to_time} (${durationText(r.minutes * 60)})`;
  const span = r.start_date === r.end_date ? fmtShortDate(r.start_date) : `${fmtShortDate(r.start_date)} ← ${fmtShortDate(r.end_date)}`;
  return r.days === undefined ? span : `${span} · ${r.days ? daysWord(r.days) : "بدون أيام دوام"}`;
}

/** "يوم" بصيغة عربية صحيحة: 1 يوم، يومين، 3 أيام، 11 يوم. */
function daysWord(n) {
  const v = Math.round(n * 2) / 2;
  if (v === 1) return "يوم واحد";
  if (v === 2) return "يومان";
  if (Number.isInteger(v) && v >= 3 && v <= 10) return `${v} أيام`;
  return `${v} يوم`;
}

// ======================================================
// جرس الإشعارات (صفحة الموظف ولوحة التحكم)
// ======================================================
const BELL_SVG = '<svg viewBox="0 0 24 24" width="22" height="22" aria-hidden="true"><path fill="currentColor" d="M12 22a2.5 2.5 0 0 0 2.45-2h-4.9A2.5 2.5 0 0 0 12 22Zm7-6V11a7 7 0 0 0-5.5-6.84V3.5a1.5 1.5 0 0 0-3 0v.66A7 7 0 0 0 5 11v5l-1.7 1.7A1 1 0 0 0 4 19.4h16a1 1 0 0 0 .7-1.7Z"/></svg>';

function timeAgo(iso) {
  const s = (Date.now() - new Date(iso).getTime()) / 1000;
  if (s < 60) return "الآن";
  if (s < 3600) return `قبل ${Math.floor(s / 60)} د`;
  if (s < 86400) return `قبل ${Math.floor(s / 3600)} س`;
  return fmtShortDate(new Date(iso).toISOString().slice(0, 10));
}

/**
 * initBell(slot, api, {onOpenLink, isActive})
 * onOpenLink(link) يرجع true إذا عالج الرابط داخل الصفحة.
 */
function initBell(slot, api, opts = {}) {
  slot.innerHTML = "";
  const wrap = document.createElement("div");
  wrap.className = "bell";
  const btn = document.createElement("button");
  btn.className = "bell-btn";
  btn.type = "button";
  btn.setAttribute("aria-label", "الإشعارات");
  btn.innerHTML = BELL_SVG;
  const badge = document.createElement("span");
  badge.className = "bell-badge";
  badge.hidden = true;
  btn.append(badge);
  const panel = document.createElement("div");
  panel.className = "bell-panel";
  panel.hidden = true;
  wrap.append(btn, panel);
  slot.append(wrap);

  let lastSeenId = null;
  let items = [];

  async function load(first = false) {
    if (opts.isActive && !opts.isActive()) return;
    try {
      const r = await api("/api/notifications");
      items = r.items;
      badge.textContent = r.unread > 9 ? "9+" : r.unread;
      badge.hidden = !r.unread;
      const newest = items[0]?.id ?? 0;
      // إشعار المتصفح للجديد فقط، والصفحة مو قدام المستخدم
      if (!first && lastSeenId !== null && newest > lastSeenId && document.hidden && "Notification" in window
          && Notification.permission === "granted") {
        for (const n of items.filter((x) => x.id > lastSeenId && !x.read_at).slice(0, 3)) {
          try { new Notification(n.title, { body: n.body || "", icon: "/static/logo.png", tag: `picker-${n.id}`, lang: "ar", dir: "rtl" }); } catch {}
        }
      }
      lastSeenId = newest;
      if (!panel.hidden) render();
    } catch {}
  }

  function render() {
    panel.replaceChildren();
    const head = document.createElement("div");
    head.className = "bell-head";
    const h = document.createElement("strong");
    h.textContent = "الإشعارات";
    head.append(h);
    if (items.some((x) => !x.read_at)) {
      const all = document.createElement("button");
      all.className = "bell-link";
      all.textContent = "تحديد الكل كمقروء";
      all.addEventListener("click", async () => { await api("/api/notifications/read", { method: "POST", body: "{}" }); load(); });
      head.append(all);
    }
    panel.append(head);
    if ("Notification" in window && Notification.permission === "default") {
      const ask = document.createElement("button");
      ask.className = "bell-enable";
      ask.textContent = "🔔 فعّل إشعارات المتصفح لتصلك وأنت على صفحة أخرى";
      ask.addEventListener("click", async () => { try { await Notification.requestPermission(); } catch {} render(); });
      panel.append(ask);
    }
    const list = document.createElement("ul");
    list.className = "bell-list";
    if (!items.length) {
      const li = document.createElement("li");
      li.className = "bell-empty";
      li.textContent = "لا توجد إشعارات";
      list.append(li);
    }
    for (const n of items) {
      const li = document.createElement("li");
      li.className = "bell-item" + (n.read_at ? "" : " is-unread") + ` k-${n.kind}`;
      const t = document.createElement("div");
      t.className = "bell-title";
      t.textContent = n.title;
      const b = document.createElement("div");
      b.className = "bell-body";
      b.textContent = n.body || "";
      const w = document.createElement("div");
      w.className = "bell-time";
      w.textContent = timeAgo(n.created_at);
      li.append(t, b, w);
      li.tabIndex = 0;
      const open = async () => {
        if (!n.read_at) { try { await api("/api/notifications/read", { method: "POST", body: JSON.stringify({ ids: [n.id] }) }); } catch {} }
        panel.hidden = true;
        load();
        if (n.link && !(opts.onOpenLink && opts.onOpenLink(n.link))) location.href = n.link;
      };
      li.addEventListener("click", open);
      li.addEventListener("keydown", (e) => { if (e.key === "Enter") open(); });
      list.append(li);
    }
    panel.append(list);
  }

  btn.addEventListener("click", (e) => {
    e.stopPropagation();
    panel.hidden = !panel.hidden;
    if (!panel.hidden) { render(); load(); }
  });
  document.addEventListener("click", (e) => { if (!wrap.contains(e.target)) panel.hidden = true; });
  document.addEventListener("keydown", (e) => { if (e.key === "Escape") panel.hidden = true; });
  document.addEventListener("visibilitychange", () => { if (!document.hidden) load(); });
  load(true);
  const timer = setInterval(load, 60_000);
  return { reload: load, destroy() { clearInterval(timer); slot.innerHTML = ""; } };
}

// ======================================================
// اختيار سبب الخروج (جهاز الصالة وصفحة الموظف)
// ======================================================
function pickReason(reasons, title = "سبب الخروج") {
  let dlg = document.getElementById("reason-dlg");
  if (!dlg) {
    dlg = document.createElement("dialog");
    dlg.id = "reason-dlg";
    dlg.className = "dialog reason-dlg";
    dlg.setAttribute("dir", "rtl");
    document.body.append(dlg);
  }
  dlg.replaceChildren();
  const h = document.createElement("h2");
  h.textContent = title;
  const grid = document.createElement("div");
  grid.className = "reason-grid";
  const cancel = document.createElement("button");
  cancel.className = "btn btn-ghost";
  cancel.type = "button";
  cancel.textContent = "إلغاء";
  dlg.append(h, grid, cancel);
  return new Promise((resolve) => {
    let picked = null;
    for (const r of reasons) {
      const b = document.createElement("button");
      b.type = "button";
      b.className = "reason-btn" + (r.counts_as_work ? " is-work" : "");
      b.innerHTML = "<strong></strong><small></small>";
      b.querySelector("strong").textContent = r.name;
      b.querySelector("small").textContent = r.counts_as_work ? "مهمة عمل · لا تُخصم" : `حتى ${r.alert_minutes} دقيقة`;
      b.addEventListener("click", () => { picked = r; dlg.close(); });
      grid.append(b);
    }
    cancel.addEventListener("click", () => dlg.close());
    dlg.addEventListener("close", () => resolve(picked), { once: true });
    dlg.showModal();
  });
}

/** تغيير الرمز الإجباري (أول دخول بعد الاستيراد، أو بعد ما تعيّنه الموارد البشرية). ما ينقفل إلا بعد التغيير. */
function requirePinChange(api, onDone) {
  if (document.getElementById("pin-dlg")?.open) return;
  let d = document.getElementById("pin-dlg");
  if (!d) {
    d = document.createElement("dialog");
    d.id = "pin-dlg";
    d.className = "dialog pin-dlg";
    d.setAttribute("dir", "rtl");
    d.addEventListener("cancel", (e) => e.preventDefault());   // Esc ما يقفله
    document.body.append(d);
  }
  d.innerHTML = `
    <form class="pin-form" autocomplete="off">
      <h2>غيّر رمزك السري</h2>
      <p class="muted small">رمزك الحالي مؤقت (آخر 4 أرقام من جوالك أو رمز من الموارد البشرية). اختر رمزاً تحفظه أنت فقط — من 4 إلى 8 أرقام، ليس من رقم جوالك وليس سهلاً مثل 1234.</p>
      <label class="field"><span>الرمز الحالي</span><input name="cur" type="password" inputmode="numeric" required minlength="4" maxlength="12"></label>
      <label class="field"><span>الرمز الجديد</span><input name="new1" type="password" inputmode="numeric" required minlength="4" maxlength="8" autocomplete="new-password"></label>
      <label class="field"><span>أعد كتابة الرمز الجديد</span><input name="new2" type="password" inputmode="numeric" required minlength="4" maxlength="8" autocomplete="new-password"></label>
      <p class="form-error" hidden></p>
      <button class="btn btn-primary btn-block">حفظ الرمز الجديد</button>
    </form>`;
  const f = d.querySelector("form"), err = d.querySelector(".form-error");
  f.addEventListener("submit", async (ev) => {
    ev.preventDefault();
    err.hidden = true;
    if (f.new1.value !== f.new2.value) { err.textContent = "الرمزان الجديدان غير متطابقين"; err.hidden = false; return; }
    const b = f.querySelector("button"); b.disabled = true;
    try {
      const res = await api("/api/auth/pin", { method: "POST", body: JSON.stringify({ current_pin: f.cur.value, new_pin: f.new1.value }) });
      d.close();
      toast("تم تغيير رمزك ✓");
      onDone(res);
    } catch (e) { err.textContent = e.message; err.hidden = false; b.disabled = false; }
  });
  d.showModal();
  f.cur.focus();
}

/** اسم النطاق: "all" = كل الشركة، "فريقي" كما هو، والباقي اسم قسم. */
function scopeText(scope) {
  if (!scope || scope === "all") return "كل الشركة";
  return scope === "فريقي" ? "فريقي" : `قسم ${scope}`;
}
