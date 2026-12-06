/**
 * Control panel for the Binance alerts bot (Telegram inline keyboard).
 *
 * Runs as a Cloudflare Worker:
 *   POST /tg/<WEBHOOK_SECRET>   Telegram webhook (messages + button taps)
 *   GET  /state                 {"paused":bool} — polled by alert_bot.py before scanning
 *   GET  /                      health text
 *
 * Bindings / vars (set with `wrangler secret put` or in wrangler.toml):
 *   BOT_TOKEN       (secret)  panel bot token from BotFather
 *   WEBHOOK_SECRET  (secret)  random string in the webhook path
 *   ALLOWED_ID      (var)     Telegram numeric user id allowed to use the panel
 *   REPO            (var)     "mahmoud-kamel883/binance-alerts"
 *   BRANCH          (var)     "main"
 *   PANEL           (kv)      namespace that stores the paused flag
 *
 * The panel only reads the repo (config.json, state.json, history.json) and writes the
 * paused flag. It never posts to the channel.
 */

const TZ = "Africa/Cairo";

const BTN = {
  home: "🏠 الرئيسية",
  back: "◀️ رجوع",
};

// ---------- small helpers ----------

const json = (o, status = 200) =>
  new Response(JSON.stringify(o), { status, headers: { "content-type": "application/json" } });

const fmtNum = (x, digits = 2) => {
  if (x === null || x === undefined || Number.isNaN(x)) return "-";
  if (Math.abs(x) >= 1000) return x.toFixed(2).replace(/\.00$/, "").replace(/(\.\d)0$/, "$1");
  if (Math.abs(x) >= 1) return x.toFixed(4).replace(/0+$/, "").replace(/\.$/, "");
  return x.toPrecision(4).replace(/e[-+]?\d+$/, "");
};

const cairoDay = (ms) =>
  new Intl.DateTimeFormat("en-CA", { timeZone: TZ, year: "numeric", month: "2-digit", day: "2-digit" }).format(new Date(ms));

const cairoTime = (ms) =>
  new Intl.DateTimeFormat("en-GB", { timeZone: TZ, hour: "2-digit", minute: "2-digit", hour12: false }).format(new Date(ms));

/** Egyptian colloquial count words: 1 / 2 / 3-10 / 11+. */
function count(n, one, two, few, many) {
  if (n === 1) return one;
  if (n === 2) return two;
  if (n >= 3 && n <= 10) return `${n} ${few}`;
  return `${n} ${many}`;
}

const ago = (ms, now) => {
  const m = Math.max(0, Math.round((now - ms) / 60000));
  if (m < 2) return "دلوقتي";
  if (m < 60) return `من ${count(m, "دقيقة", "دقيقتين", "دقايق", "دقيقة")}`;
  const h = Math.round(m / 60);
  if (h < 24) return `من ${count(h, "ساعة", "ساعتين", "ساعات", "ساعة")}`;
  return `من ${count(Math.round(h / 24), "يوم", "يومين", "أيام", "يوم")}`;
};

/** Saturday 00:00 (Cairo date) of the week that contains ms, as YYYY-MM-DD. */
function weekStartOf(dayStr) {
  const [y, m, d] = dayStr.split("-").map(Number);
  const dt = new Date(Date.UTC(y, m - 1, d));
  const back = (dt.getUTCDay() + 1) % 7; // Saturday = 6 -> 0
  return new Date(dt.getTime() - back * 86400000).toISOString().slice(0, 10);
}

function addDays(dayStr, n) {
  const [y, m, d] = dayStr.split("-").map(Number);
  return new Date(Date.UTC(y, m - 1, d) + n * 86400000).toISOString().slice(0, 10);
}

const ddmm = (dayStr) => {
  const [, m, d] = dayStr.split("-");
  return `${d}/${m}`;
};

const weekLabel = (start) => `${ddmm(start)} - ${ddmm(addDays(start, 6))}`;

// ---------- repo data ----------

async function rawFile(env, name) {
  const url = `https://raw.githubusercontent.com/${env.REPO}/${env.BRANCH}/${name}?t=${Math.floor(Date.now() / 60000)}`;
  const r = await fetch(url, { cf: { cacheTtl: 30, cacheEverything: false } });
  if (!r.ok) throw new Error(`${name}: HTTP ${r.status}`);
  return r.json();
}

async function loadAll(env) {
  const [cfg, state, hist, wl] = await Promise.allSettled([
    rawFile(env, "config.json"),
    rawFile(env, "state.json"),
    rawFile(env, "history.json"),
    fetch(`https://raw.githubusercontent.com/${env.REPO}/${env.BRANCH}/watchlist.txt`).then((r) => (r.ok ? r.text() : "")),
  ]);
  const wlText = wl.status === "fulfilled" ? wl.value : "";
  return {
    cfg: cfg.status === "fulfilled" ? cfg.value : null,
    state: state.status === "fulfilled" ? state.value : null,
    hist: hist.status === "fulfilled" ? hist.value : { alerts: {} },
    watchlist: wlText.split("\n").filter((l) => l.trim() && !l.trim().startsWith("#")).length,
  };
}

async function lastRun(env) {
  // Liveness of the 5-minute job. Unauthenticated GitHub API, cached for 5 minutes;
  // if it fails the panel simply omits the line.
  const key = new Request(`https://panel-cache/lastrun/${env.REPO}`, { method: "GET" });
  const cache = caches.default;
  const hit = await cache.match(key);
  if (hit) return hit.json();
  try {
    const r = await fetch(
      `https://api.github.com/repos/${env.REPO}/actions/workflows/alert.yml/runs?per_page=1`,
      { headers: { accept: "application/vnd.github+json", "user-agent": "panel" } }
    );
    if (!r.ok) return null;
    const j = await r.json();
    const run = (j.workflow_runs || [])[0];
    if (!run) return null;
    const out = { at: Date.parse(run.run_started_at || run.created_at), status: run.status, ok: run.conclusion === "success" };
    const res = json(out, 200);
    res.headers.set("cache-control", "max-age=300");
    await cache.put(key, res.clone());
    return out;
  } catch {
    return null;
  }
}

// ---------- aggregation ----------

function alertRows(hist) {
  return Object.entries((hist && hist.alerts) || {}).map(([id, r]) => ({
    id,
    sym: r.sym || id.split("|")[0],
    entry: r.p,
    posted: r.posted || 0,
    levels: r.levels || {},
    sl: r.sl || null,
    best: r.best || 0,
    closed: !!r.closed,
    approx: !!r.approx,
  }));
}

function hit(row, pct) {
  return !!row.levels[String(pct)];
}

function summarize(rows) {
  const n = rows.length;
  const lv = (p) => rows.filter((r) => hit(r, p)).length;
  const firstWin = rows.filter((r) => hit(r, 2) && (!r.sl || r.levels["2"] < r.sl)).length;
  const sl = rows.filter((r) => r.sl).length;
  const open = rows.filter((r) => !r.closed).length;
  const best = n ? rows.reduce((s, r) => s + (r.best || 0), 0) / n : 0;
  return { n, l2: lv(2), l4: lv(4), l10: lv(10), l25: lv(25), firstWin, sl, open, best };
}

function weeks(rows, now) {
  const map = new Map();
  for (const r of rows) {
    const w = weekStartOf(cairoDay(r.posted));
    if (!map.has(w)) map.set(w, []);
    map.get(w).push(r);
  }
  const out = [...map.entries()].sort((a, b) => (a[0] < b[0] ? 1 : -1));
  return out;
}


// ---------- on-demand coin analysis (same rules as alert_bot.py) ----------

const BIN = "https://api.mexc.com";

async function binGet(path) {
  const r = await fetch(BIN + path, { cf: { cacheTtl: 20 } });
  if (!r.ok) throw new Error(`binance ${r.status}`);
  return r.json();
}

function rsiSeries(closes, n) {
  const out = new Array(closes.length).fill(null);
  if (closes.length <= n) return out;
  let ag = 0, al = 0;
  for (let i = 1; i <= n; i++) {
    const d = closes[i] - closes[i - 1];
    ag += Math.max(d, 0); al += Math.max(-d, 0);
  }
  ag /= n; al /= n;
  const val = () => (al === 0 ? 100 : 100 - 100 / (1 + ag / al));
  out[n] = val();
  for (let i = n + 1; i < closes.length; i++) {
    const d = closes[i] - closes[i - 1];
    ag = (ag * (n - 1) + Math.max(d, 0)) / n;
    al = (al * (n - 1) + Math.max(-d, 0)) / n;
    out[i] = val();
  }
  return out;
}

const sma = (v, n, i) => v.slice(i - n + 1, i + 1).reduce((a, b) => a + b, 0) / n;

function normalizeSymbol(raw) {
  const s = String(raw || "").toUpperCase().replace(/[^A-Z0-9]/g, "");
  if (!s) return "";
  if (s.endsWith("USDT")) return s;
  if (/^(USDT|USDC|BUSD|FDUSD)$/.test(s)) return "";
  return s + "USDT";
}

/** Same four conditions the alert bot uses, on the last CLOSED 1h candle. */
function conditionsOf(k, cfg) {
  const closes = k.map((x) => +x[4]);
  const highs = k.map((x) => +x[2]);
  const vols = k.map((x) => +x[5]);
  const i = closes.length - 1;
  const rsi = rsiSeries(closes, cfg.rsi_period || 14);
  const look = cfg.rsi_lookback || 6;
  const lvl = cfg.rsi_cross_level || 40;
  const window = rsi.slice(i - look, i).filter((x) => x !== null);
  const ma = sma(closes, cfg.ma_period || 50, i);
  const vAvg = sma(vols, cfg.volume_period || 20, i - 1);
  const boN = cfg.breakout_period || 10;
  const bo = Math.max(...highs.slice(i - boN, i));
  return {
    close: closes[i],
    rsi: rsi[i],
    ma,
    volX: vols[i] / vAvg,
    bo,
    rsiPass: window.length > 0 && Math.min(...window) < lvl && rsi[i] > lvl,
    maPass: closes[i] > ma,
    volPass: vols[i] > (cfg.volume_multiple || 2) * vAvg,
    boPass: closes[i] > bo,
    boN,
  };
}

async function analyzeCoin(env, raw) {
  const sym = normalizeSymbol(raw);
  if (!sym) return { text: "اكتب اسم العملة زي BTC أو ETH أو SOL." };
  let k1h, k4h, t24, price;
  try {
    [k1h, k4h, t24, price] = await Promise.all([
      binGet(`/api/v3/klines?symbol=${sym}&interval=60m&limit=200`),
      binGet(`/api/v3/klines?symbol=${sym}&interval=4h&limit=60`),
      binGet(`/api/v3/ticker/24hr?symbol=${sym}`),
      binGet(`/api/v3/ticker/price?symbol=${sym}`),
    ]);
  } catch (e) {
    const msg = String((e && e.message) || e);
    if (/invalid symbol|400/i.test(msg)) {
      return { text: `مش لاقي زوج ${sym}. اكتب زي BTC أو ETH أو SOL.` };
    }
    return { text: `مش قادر أجيب بيانات ${sym} دلوقتي (${msg}). جرّب تاني بعد شوية.` };
  }
  const cfg = (await loadAll(env)).cfg || {};
  const closed = k1h.filter((x) => +x[6] < Date.now());
  const c = conditionsOf(closed, cfg);
  const live = +price.price;
  const pct = (p) => fmtNum(live * (1 + p / 100));
  const passed = [c.rsiPass, c.maPass, c.volPass, c.boPass].filter(Boolean).length;
  const mark = (ok) => (ok ? "✅" : "❌");

  // wider read
  const closes4 = k4h.map((x) => +x[4]);
  const ma4 = closes4.length >= 50 ? sma(closes4, 50, closes4.length - 1) : null;
  const highs7 = closed.slice(-168).map((x) => +x[2]);
  const lows7 = closed.slice(-168).map((x) => +x[3]);
  const hi7 = Math.max(...highs7), lo7 = Math.min(...lows7);
  const pos = hi7 > lo7 ? Math.round(((c.close - lo7) / (hi7 - lo7)) * 100) : 50;
  const maPrev = closed.length >= 60 ? sma(closed.map((x) => +x[4]), 50, closed.length - 11) : null;
  const trend1h = c.close > c.ma ? (maPrev !== null && c.ma > maPrev ? "فوق المتوسط وصاعد" : "فوق المتوسط") : "تحت المتوسط";
  const trend4h = ma4 === null ? "مش متاح" : c.close > ma4 ? "فوق متوسط 4 ساعات" : "تحت متوسط 4 ساعات";
  const chg = +t24.priceChangePercent;

  const text =
    `<b>🔎 ${sym.replace(/USDT$/, "")}/USDT — تحليل الآن</b>\n` +
    `💰 السعر: ${fmtNum(live)} | 24س: ${chg >= 0 ? "+" : ""}${chg.toFixed(1)}%\n` +
    `🕯️ على فريم الساعة (آخر شمعة مقفولة)\n\n` +
    `<b>شروط البوت:</b>\n` +
    `${mark(c.rsiPass)} RSI بيرتد: ${c.rsi ? c.rsi.toFixed(0) : "-"} (المطلوب يرتد فوق ${cfg.rsi_cross_level || 40})\n` +
    `${mark(c.maPass)} فوق متوسط ${cfg.ma_period || 50}: ${fmtNum(c.ma)}\n` +
    `${mark(c.volPass)} فوليوم عالي: ${c.volX.toFixed(1)}× (المطلوب ${cfg.volume_multiple || 2}×)\n` +
    `${mark(c.boPass)} اختراق آخر ${c.boN} شموع: ${fmtNum(c.bo)}\n` +
    `النتيجة: ${passed} من 4 — ${passed === 4 ? "كل الشروط اتحققت ✅" : "مش إشارة دلوقتي"}\n\n` +
    `<b>الأهداف من السعر الحالي:</b>\n` +
    (cfg.reference_levels_pct || [2, 4, 10, 25]).map((p) => `+${p}% ➜ ${pct(p)}`).join(" | ") + `\n` +
    `🛑 ستوب -${cfg.stop_loss_pct || 7}% ➜ ${pct(-(cfg.stop_loss_pct || 7))}\n\n` +
    `<b>قراءة أوسع:</b>\n` +
    `الاتجاه: ${trend1h} | ${trend4h}\n` +
    `الموقع في مدى 7 أيام: ${pos}% (أعلى ${fmtNum(hi7)} / أقل ${fmtNum(lo7)})\n\n` +
    `<i>الأسعار من MEXC — بينانس بتمنع سيرفرات كلاودفلير.</i>\n` +
    `<i>رصد فني، مش توصية شراء أو بيع.</i>`;
  return { text, keyboard: [[{ text: "🔎 عملة تانية", callback_data: "a" }, { text: BTN.back, callback_data: "h" }]] };
}

// ---------- screens ----------

function homeScreen(data, paused, last) {
  const now = Date.now();
  const rows = alertRows(data.hist);
  const today = cairoDay(now);
  const todays = rows.filter((r) => cairoDay(r.posted) === today).length;
  const cap = (data.cfg && data.cfg.max_alerts_per_day) || 5;
  const open = rows.filter((r) => !r.closed).length;
  const wk = weekStartOf(today);
  const wkRows = rows.filter((r) => weekStartOf(cairoDay(r.posted)) === wk);
  const s = summarize(wkRows);
  const state = paused ? "⏸️ متوقف مؤقتاً" : "🟢 شغال | المراقبة نشطة";
  const live = last ? `\n⚙️ آخر تشغيل: ${cairoTime(last.at)} (${ago(last.at, now)})${last.ok ? "" : " ⚠️"}` : "";
  const text =
    `<b>بوت الإشارات — لوحة التحكم</b>\n` +
    `${state}\n\n` +
    `🔔 إشارات النهاردة: ${todays} من ${cap}\n` +
    `🔥 تحت المتابعة: ${open}\n` +
    `📅 الأسبوع الحالي (${weekLabel(wk)}): ${count(s.n, "إشارة واحدة", "إشارتين", "إشارات", "إشارة")} — ${s.firstWin} وصلوا الهدف الأول` +
    live;
  return {
    text,
    keyboard: [
      [{ text: "📊 حالة النظام", callback_data: "s" }, { text: "📈 آخر الإشارات", callback_data: "l" }],
      [{ text: "🏆 النتائج الأسبوعية", callback_data: "w" }],
      [{ text: "🔥 الصفقات المفتوحة", callback_data: "o" }, { text: paused ? "▶️ تشغيل" : "⏸️ إيقاف مؤقت", callback_data: "p" }],
      [{ text: "🔎 حلل عملة الآن", callback_data: "a" }],
      [{ text: "⚙️ الإعدادات", callback_data: "c" }],
    ],
  };
}

function statusScreen(data, paused, last) {
  const now = Date.now();
  const rows = alertRows(data.hist);
  const today = cairoDay(now);
  const todays = rows.filter((r) => cairoDay(r.posted) === today).length;
  const cap = (data.cfg && data.cfg.max_alerts_per_day) || 5;
  const newest = rows.sort((a, b) => b.posted - a.posted)[0];
  const lines = [
    `<b>📊 حالة النظام</b>`,
    ``,
    `الحالة: ${paused ? "⏸️ متوقف مؤقتاً (مفيش إشارات جديدة)" : "🟢 شغال"}`,
    last ? `آخر تشغيل: ${cairoTime(last.at)} — ${ago(last.at, now)}${last.ok ? "" : " ⚠️ آخر تشغيل ما نجحش"}` : `آخر تشغيل: مش متاح`,
    `إشارات النهاردة: ${todays} من ${cap}`,
    `تحت المتابعة: ${rows.filter((r) => !r.closed).length}`,
    newest ? `آخر إشارة: ${newest.sym.replace(/USDT$/, "")} — ${ago(newest.posted, now)}` : `آخر إشارة: مفيش`,
    `إجمالي الإشارات المسجلة: ${rows.length}`,
  ];
  return {
    text: lines.join("\n"),
    keyboard: [[{ text: "🔄 تحديث", callback_data: "s" }, { text: BTN.back, callback_data: "h" }]],
  };
}

function lastScreen(data) {
  const rows = alertRows(data.hist).sort((a, b) => b.posted - a.posted).slice(0, 5);
  if (!rows.length) {
    return { text: `<b>📈 آخر الإشارات</b>\n\nلسه مفيش إشارات مسجلة.`, keyboard: [[{ text: BTN.back, callback_data: "h" }]] };
  }
  const now = Date.now();
  const parts = rows.map((r) => {
    const base = r.sym.replace(/USDT$/, "");
    const hitTop = [25, 10, 4, 2].find((p) => hit(r, p));
    const reached = hitTop ? `وصل +${hitTop}%` : r.sl ? `ضرب الستوب` : `لسه`;
    const cur = r.best ? `أعلى ${r.best.toFixed(1)}%` : "";
    return `<b>${base}</b> — دخول ${fmtNum(r.entry)}\n   ${reached}${cur ? " | " + cur : ""} | ${ago(r.posted, now)}`;
  });
  return {
    text: `<b>📈 آخر الإشارات</b>\n\n` + parts.join("\n\n"),
    keyboard: [[{ text: "🔄 تحديث", callback_data: "l" }, { text: BTN.back, callback_data: "h" }]],
  };
}

function weeksScreen(data, now) {
  const rows = alertRows(data.hist);
  const ws = weeks(rows, now);
  if (!ws.length) return { text: `<b>🏆 النتائج الأسبوعية</b>\n\nمفيش بيانات لسه.`, keyboard: [[{ text: BTN.back, callback_data: "h" }]] };
  const thisWeek = weekStartOf(cairoDay(now));
  const keyboard = ws.slice(0, 8).map(([w, rs]) => {
    const s = summarize(rs);
    const tag = w === thisWeek ? " (الحالي)" : "";
    const approx = rs.some((r) => r.approx) ? " ~" : "";
    return [{ text: `${weekLabel(w)}${tag}${approx} — ${count(s.n, "إشارة", "إشارتين", "إشارات", "إشارة")}`, callback_data: `w:${w}` }];
  });
  keyboard.push([{ text: BTN.back, callback_data: "h" }]);
  return { text: `<b>🏆 النتائج الأسبوعية</b>\nكل أسبوع لوحده — اختار الأسبوع:`, keyboard };
}

function weekScreen(data, start) {
  const rows = alertRows(data.hist).filter((r) => weekStartOf(cairoDay(r.posted)) === start);
  const s = summarize(rows);
  if (!s.n) return { text: `مفيش إشارات في الأسبوع ده.`, keyboard: [[{ text: BTN.back, callback_data: "w" }]] };
  const pct = (x) => (s.n ? Math.round((x / s.n) * 100) : 0);
  const text =
    `<b>📅 ${weekLabel(start)}</b>\n\n` +
    `🔔 الإشارات: ${s.n}\n` +
    `✅ الهدف الأول قبل الستوب: ${s.firstWin} (${pct(s.firstWin)}%)\n` +
    `📈 وصلوا +2%: ${s.l2} | +4%: ${s.l4}\n` +
    `      +10%: ${s.l10} | +25%: ${s.l25}\n` +
    `🛑 ضربوا الستوب -7%: ${s.sl} (${pct(s.sl)}%)\n` +
    `⏳ لسه مفتوحة: ${s.open}\n` +
    `📊 متوسط أعلى نتيجة: ${s.best >= 0 ? "+" : ""}${s.best.toFixed(1)}%\n\n` +
    `<i>أرقام رصد فني لأعلى سعر وصله الزوج، مش أرباح محققة.</i>` +
    (rows.some((r) => r.approx)
      ? `\n<i>~ جزء من الأسبوع ده تقديري: اتحسب من شموع بينانس قبل ما اللوحة تبدأ تسجل.</i>`
      : "");
  return { text, keyboard: [[{ text: "◀️ الأسابيع", callback_data: "w" }]] };
}

function openScreen(data, now) {
  const rows = alertRows(data.hist).filter((r) => !r.closed).sort((a, b) => b.posted - a.posted);
  if (!rows.length) {
    return { text: `<b>🔥 الصفقات المفتوحة</b>\n\nمفيش صفقات تحت المتابعة دلوقتي.`, keyboard: [[{ text: BTN.back, callback_data: "h" }]] };
  }
  const parts = rows.slice(0, 10).map((r) => {
    const left = Math.max(0, 168 - Math.round((now - r.posted) / 3600000));
    const top = [25, 10, 4, 2].find((p) => hit(r, p));
    return `<b>${r.sym.replace(/USDT$/, "")}</b> — دخول ${fmtNum(r.entry)}\n   أعلى ${r.best.toFixed(1)}%${top ? ` | وصل +${top}%` : ""}${r.sl ? " | ضرب ستوب" : ""} | فاضل ${left} ساعة`;
  });
  return {
    text: `<b>🔥 الصفقات المفتوحة (${rows.length})</b>\n\n` + parts.join("\n\n"),
    keyboard: [[{ text: "🔄 تحديث", callback_data: "o" }, { text: BTN.back, callback_data: "h" }]],
  };
}

function configScreen(data) {
  const c = data.cfg || {};
  const conds = {
    rsi_recovery: "RSI بيرتد",
    above_ma: "فوق المتوسط",
    volume_spike: "فوليوم عالي",
    breakout: "اختراق قمة",
  };
  const names = (c.required_conditions || []).map((k) => conds[k] || k).join(" + ");
  const text =
    `<b>⚙️ الإعدادات الحالية</b>\n\n` +
    `🔔 أقصى إشارات في اليوم: ${c.max_alerts_per_day || 5}\n` +
    `⏱️ الفريم: ${c.interval || "1h"}\n` +
    `🧮 الشروط المطلوبة (${(c.required_conditions || []).length}): ${names || "-"}\n` +
    `📈 الاختراق: آخر ${c.breakout_period || "-"} شمعة\n` +
    `🎯 الأهداف: ${(c.reference_levels_pct || []).map((p) => "+" + p + "%").join(" / ")}\n` +
    `🛑 الستوب: -${c.stop_loss_pct || 7}%\n` +
    `⏳ مدة المتابعة: ٧ أيام\n` +
    `🪙 العملات المتابعة: ${data.watchlist || "-"}\n\n` +
    `<i>التعديل من لوحة التحكم لسه مش مفعّل — بقولك لو عايز نضيفه.</i>`;
  return { text, keyboard: [[{ text: BTN.back, callback_data: "h" }]] };
}

// ---------- telegram ----------

async function tg(env, method, payload) {
  const r = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(payload),
  });
  const out = await r.json().catch(() => ({}));
  if (!out || out.ok !== true) {
    console.error(`tg ${method} failed`, r.status, JSON.stringify(out).slice(0, 300));
  }
  return out;
}

async function show(env, chatId, messageId, screen) {
  const body = { chat_id: chatId, text: screen.text, parse_mode: "HTML", reply_markup: { inline_keyboard: screen.keyboard }, disable_web_page_preview: true };
  if (messageId) {
    const r = await tg(env, "editMessageText", { ...body, message_id: messageId });
    if (r.ok || (r.description || "").includes("not modified")) return;
  }
  await tg(env, "sendMessage", body);
}

async function getPaused(env) {
  const v = await env.PANEL.get("paused");
  return v === "1";
}

async function setPaused(env, val) {
  await env.PANEL.put("paused", val ? "1" : "0");
}

// ---------- router ----------

export default {
  async fetch(request, env) {
    const url = new URL(request.url);

    if (url.pathname === "/state") {
      const paused = await getPaused(env);
      return json({ paused, updated: new Date().toISOString() }, 200);
    }

    if (request.method !== "POST" || url.pathname !== `/tg/${env.WEBHOOK_SECRET}`) {
      return new Response("panel ok", { status: 200 });
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return new Response("bad json", { status: 400 });
    }

    const fromId = String(
      (update.callback_query && update.callback_query.from && update.callback_query.from.id) ||
        (update.message && update.message.from && update.message.from.id) ||
        ""
    );
    if (!fromId) return json({ ok: true, ignored: "no sender" });
    if (!env.ALLOWED_ID) {
      // First run before the owner id is configured: say who you are, do nothing else.
      const chat = (update.message && update.message.chat && update.message.chat.id) ||
        (update.callback_query && update.callback_query.message && update.callback_query.message.chat.id);
      if (chat) await tg(env, "sendMessage", { chat_id: chat, text: `ALLOWED_ID مش متظبط. الـ id بتاعك: ${fromId}` });
      return json({ ok: true, ignored: "ALLOWED_ID unset" });
    }
    if (fromId !== String(env.ALLOWED_ID)) {
      // Unknown sender: no panel access, but say which id it is so the owner can fix the allowlist.
      const chat = (update.message && update.message.chat && update.message.chat.id) ||
        (update.callback_query && update.callback_query.message && update.callback_query.message.chat.id);
      if (chat) await tg(env, "sendMessage", { chat_id: chat, text: `اللوحة مقفولة على صاحبها. الـ id بتاعك: ${fromId}` });
      return json({ ok: true, ignored: "not allowed" });
    }

    const data = await loadAll(env);
    const paused = await getPaused(env);
    const last = await lastRun(env);

    if (update.callback_query) {
      const cq = update.callback_query;
      const msg = cq.message || {};
      const chatId = msg.chat && msg.chat.id;
      const messageId = msg.message_id;
      const d = cq.data || "h";
      let answer = "";
      let screen;
      if (d === "h") screen = homeScreen(data, paused, last);
      else if (d === "s") screen = statusScreen(data, paused, last);
      else if (d === "l") screen = lastScreen(data);
      else if (d === "w") screen = weeksScreen(data, Date.now());
      else if (d.startsWith("w:")) screen = weekScreen(data, d.slice(2));
      else if (d === "o") screen = openScreen(data, Date.now());
      else if (d === "c") screen = configScreen(data);
      else if (d === "a") screen = { text: "🔎 اكتب اسم العملة اللي عايز تحللها (زي BTC أو ETH أو SOL).", keyboard: [[{ text: BTN.back, callback_data: "h" }]] };
      else if (d === "p") {
        const now = !paused;
        await setPaused(env, now);
        answer = now ? "تم الإيقاف المؤقت: مفيش إشارات جديدة" : "تم التشغيل: الإشارات رجعت";
        screen = homeScreen(data, now, last);
      } else screen = homeScreen(data, paused, last);

      await tg(env, "answerCallbackQuery", { callback_query_id: cq.id, text: answer });
      await show(env, chatId, messageId, screen);
      return json({ ok: true });
    }

    if (update.message) {
      const chatId = update.message.chat.id;
      const text = (update.message.text || "").trim();
      if (text.startsWith("/start") || text.startsWith("/panel") || text === "") {
        await show(env, chatId, null, homeScreen(data, paused, last));
      } else {
        const res = await analyzeCoin(env, text);
        await tg(env, "sendMessage", {
          chat_id: chatId,
          text: res.text,
          parse_mode: "HTML",
          reply_markup: { inline_keyboard: res.keyboard || [[{ text: BTN.back, callback_data: "h" }]] },
          disable_web_page_preview: true,
        });
      }
      return json({ ok: true });
    }

    return json({ ok: true, ignored: "unknown update" });
  },
};
