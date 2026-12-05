import fs from "node:fs";

const repo = "/tmp/ba";
const files = {
  "config.json": fs.readFileSync(`${repo}/config.json`, "utf8"),
  "state.json": fs.readFileSync(`${repo}/state.json`, "utf8"),
  "watchlist.txt": fs.readFileSync(`${repo}/watchlist.txt`, "utf8"),
  "history.json": fs.existsSync("/tmp/ba/panel/history.sample.json")
    ? fs.readFileSync("/tmp/ba/panel/history.sample.json", "utf8")
    : JSON.stringify({ alerts: {} }),
};

const sent = [];
const store = new Map();

globalThis.caches = { default: { match: async () => undefined, put: async () => {} } };

globalThis.fetch = async (url, opts) => {
  const u = String(url);
  if (u.includes("raw.githubusercontent.com")) {
    const name = u.split("/").pop().split("?")[0];
    const body = files[name];
    return new Response(body ?? "", { status: body ? 200 : 404 });
  }
  if (u.includes("api.github.com")) {
    return new Response(JSON.stringify({ workflow_runs: [{ run_started_at: new Date(Date.now() - 4 * 60000).toISOString(), status: "completed", conclusion: "success" }] }), { status: 200 });
  }
  if (u.includes("data-api.binance.vision")) {
    const now = Date.now();
    const mk = (n, step, base) => Array.from({ length: n }, (_, i) => {
      const o = now - (n - i) * step;
      const c = base * (1 + 0.001 * Math.sin(i / 3) + (i > n - 6 ? 0.01 : 0));
      return [o, String(c * 0.999), String(c * 1.004), String(c * 0.996), String(c), String(i === n - 2 ? 500 : 100), o + step - 1];
    });
    if (u.includes("ticker/24hr")) return new Response(JSON.stringify({ priceChangePercent: "2.34" }), { status: 200 });
    if (u.includes("ticker/price")) return new Response(JSON.stringify({ price: "91234.5" }), { status: 200 });
    if (u.includes("interval=4h")) return new Response(JSON.stringify(mk(60, 4 * 3600000, 90000)), { status: 200 });
    return new Response(JSON.stringify(mk(200, 3600000, 90000)), { status: 200 });
  }
  if (u.includes("api.telegram.org")) {
    const method = u.split("/").pop();
    sent.push({ method, payload: JSON.parse(opts.body) });
    return new Response(JSON.stringify({ ok: true, result: { message_id: 1 } }), { status: 200 });
  }
  return new Response("{}", { status: 200 });
};

const env = {
  BOT_TOKEN: "TEST",
  WEBHOOK_SECRET: "sek",
  ALLOWED_ID: "42",
  REPO: "mahmoud-kamel883/binance-alerts",
  BRANCH: "main",
  PANEL: {
    get: async (k) => store.get(k) ?? null,
    put: async (k, v) => store.set(k, v),
  },
};

const worker = (await import("./worker.js")).default;

const call = (path, body) =>
  worker.fetch(
    new Request(`https://panel.example${path}`, {
      method: body ? "POST" : "GET",
      headers: { "content-type": "application/json" },
      body: body ? JSON.stringify(body) : undefined,
    }),
    env
  );

const show = (label) => {
  const last = sent.filter((s) => s.method === "sendMessage" || s.method === "editMessageText").pop();
  const kb = last.payload.reply_markup.inline_keyboard.map((row) => row.map((b) => b.text).join("  |  ")).join("\n");
  console.log(`\n===== ${label} (${last.method}) =====`);
  console.log(last.payload.text.replace(/<[^>]+>/g, ""));
  console.log("---- buttons ----\n" + kb);
};

// /start
await call("/tg/sek", { update_id: 1, message: { message_id: 5, from: { id: 42 }, chat: { id: 42 }, text: "/start" } });
show("START / home");

for (const d of ["s", "l", "w", "o", "c"]) {
  await call("/tg/sek", { update_id: 2, callback_query: { id: "q", from: { id: 42 }, data: d, message: { message_id: 5, chat: { id: 42 } } } });
  show(`callback ${d}`);
}

// week detail: pick the second button's data from the weeks screen
const weeksMsg = sent.filter((s) => s.method === "editMessageText").find((s) => s.payload.text.includes("النتائج الأسبوعية"));
const weekData = weeksMsg.payload.reply_markup.inline_keyboard[1][0].callback_data;
await call("/tg/sek", { update_id: 3, callback_query: { id: "q", from: { id: 42 }, data: weekData, message: { message_id: 5, chat: { id: 42 } } } });
show(`week detail ${weekData}`);

// pause toggle
await call("/tg/sek", { update_id: 4, callback_query: { id: "q", from: { id: 42 }, data: "p", message: { message_id: 5, chat: { id: 42 } } } });
show("after pause tap");
const st = await (await call("/state")).json();
console.log("\n/state ->", JSON.stringify(st));

// analyze a coin by typing its name
sent.length = 0;
await call("/tg/sek", { update_id: 9, message: { message_id: 8, from: { id: 42 }, chat: { id: 42 }, text: "BTC" } });
show("analyze BTC");

// analyze with a bad symbol
await call("/tg/sek", { update_id: 10, message: { message_id: 9, from: { id: 42 }, chat: { id: 42 }, text: "ZZZZ" } });
show("analyze ZZZZ");

// unauthorized user
sent.length = 0;
await call("/tg/sek", { update_id: 5, message: { message_id: 6, from: { id: 999 }, chat: { id: 999 }, text: "/start" } });
console.log("unauthorized produced messages:", sent.length, sent[0] ? sent[0].payload.text : "");

// wrong secret
sent.length = 0;
await call("/tg/nope", { update_id: 6, message: { message_id: 7, from: { id: 42 }, chat: { id: 42 }, text: "/start" } });
console.log("wrong secret produced messages:", sent.length);
