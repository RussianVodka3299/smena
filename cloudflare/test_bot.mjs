/**
 * Локальный тест bot.js — без сети, без Telegram, без KV.
 * Подменяем fetch (Telegram API) и SMENA_KV.
 *
 * Запуск: node test_bot.mjs
 */
import assert from "node:assert";
import bot from "./bot.js";

/* ---------- фейковый KV ---------- */
function makeKV() {
  const m = new Map();
  return {
    m,
    async get(k) { return m.has(k) ? m.get(k) : null; },
    async put(k, v) { m.set(k, v); },
    async delete(k) { m.delete(k); },
  };
}

/* ---------- фейковый Telegram ---------- */
const calls = [];
let nextMsgId = 900;
globalThis.fetch = async (url, init) => {
  const method = String(url).split("/").pop();
  const params = JSON.parse(init.body || "{}");
  calls.push({ method, params });
  if (method === "getChatMember") {
    return { json: async () => ({ ok: true, result: { status: "creator" } }) };
  }
  if (method === "sendMessage") {
    return { json: async () => ({ ok: true, result: { message_id: nextMsgId++ } }) };
  }
  return { json: async () => ({ ok: true, result: true }) };
};

const envOf = (kv) => ({
  BOT_TOKEN: "TEST:TOKEN",
  WEBHOOK_SECRET: "sec",
  WEBAPP_URL: "https://example.com/",
  SMENA_KV: kv,
});

const CHAT = -1004370543784;

function msg(text, opts = {}) {
  return {
    message_id: opts.id ?? nextMsgId++,
    date: opts.date ?? Math.floor(Date.now() / 1000),
    chat: { id: opts.chatId ?? CHAT, type: opts.chatType ?? "supergroup" },
    from: { id: opts.uid ?? 1063367691, first_name: opts.name ?? "Ася", is_bot: false },
    text,
    ...(opts.reply ? { reply_to_message: { message_id: opts.reply } } : {}),
  };
}

async function send(botEnv, message) {
  calls.length = 0;
  const body = JSON.stringify({ update_id: 1, message });
  const req = new Request("https://x/webhook", {
    method: "POST", headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "sec" },
    body,
  });
  const res = await bot.fetch(req, botEnv, { waitUntil() {} });
  assert.equal(res.status, 200);
  return calls.filter((c) => c.method === "sendMessage").map((c) => c.params.text);
}

let pass = 0, fail = 0;
async function t(name, fn) {
  try { await fn(); pass++; console.log("  ✅", name); }
  catch (e) { fail++; console.log("  ❌", name, "\n     ", e.message); }
}

console.log("\n=== 1. Приём сумм ===");
await t("сумма числом записывается", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("1250", { id: 501 }));
  const rec = JSON.parse(kv.m.get(`svc:chat:${CHAT}`));
  assert.equal(rec.e.length, 1);
  assert.equal(rec.e[0].a, 1250);
  const user = JSON.parse(kv.m.get("svc:1063367691"));
  assert.equal(user.length, 1, "должно попасть и в svc:<uid> для приложения");
  assert.deepEqual(user[0], { c: CHAT, m: 501, a: 1250, d: user[0].d, t: user[0].t, n: "Ася" });
});

await t("«1 250 ₽» с пробелом и валютой", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("1 250 ₽", { id: 502 }));
  assert.equal(JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e[0].a, 1250);
});

await t("«18:00» и «1250+800» НЕ считаются суммой", async () => {
  const kv = makeKV(), env = envOf(kv);
  for (const s of ["18:00", "1250+800", "приду в 9", "завтра 2000"]) {
    await send(env, msg(s));
  }
  assert.equal(kv.m.has(`svc:chat:${CHAT}`), false, "ничего не должно записаться");
});

await t("двойная доставка не создаёт дубль", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("800", { id: 503 }));
  await send(env, msg("800", { id: 503 })); // Telegram повторил
  assert.equal(JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e.length, 1);
  assert.equal(JSON.parse(kv.m.get("svc:1063367691")).length, 1);
});

await t("сообщение от бота игнорируется", async () => {
  const kv = makeKV(), env = envOf(kv);
  const m = msg("500", { id: 504 });
  m.from.is_bot = true;
  await send(env, m);
  assert.equal(kv.m.has(`svc:chat:${CHAT}`), false);
});

console.log("\n=== 2. Команды-отчёты ===");
await t("/итог считает только сегодня", async () => {
  const kv = makeKV(), env = envOf(kv);
  const now = Math.floor(Date.now() / 1000);
  await send(env, msg("1000", { id: 601, date: now - 40 * 86400, name: "Старая" }));
  await send(env, msg("2500", { id: 602, date: now, name: "Ася" }));
  calls.length = 0;
  const texts = await send(env, msg("/итог", { uid: 999 }));
  assert.match(texts[0], /2 500 ₽/);
  assert.doesNotMatch(texts[0], /Старая/);
});

await t("/месяц с рейтингом и медалями", async () => {
  const kv = makeKV(), env = envOf(kv);
  const now = Math.floor(Date.now() / 1000);
  await send(env, msg("2346", { id: 611, date: now - 600, uid: 1, name: "Ася" }));
  await send(env, msg("1482", { id: 612, date: now - 500, uid: 1, name: "Ася" }));
  await send(env, msg("2329", { id: 613, date: now - 400, uid: 2, name: "Лерчик" }));
  const texts = await send(env, msg("/месяц@RaveSmenaBot", { uid: 3 }));
  assert.match(texts[0], /Всего: <b>6 157 ₽<\/b>/);
  assert.match(texts[0], /🥇 Ася — <b>3 828 ₽<\/b> \(2\)/);
  assert.match(texts[0], /🥈 Лерчик — <b>2 329 ₽<\/b> \(1\)/);
});

await t("/неделя за 7 дней", async () => {
  const kv = makeKV(), env = envOf(kv);
  const now = Math.floor(Date.now() / 1000);
  await send(env, msg("100", { id: 621, date: now - 10 * 86400 }));
  await send(env, msg("300", { id: 622, date: now - 2 * 86400 }));
  const texts = await send(env, msg("/неделя"));
  assert.match(texts[0], /Всего: <b>300 ₽<\/b>/);
});

console.log("\n=== 3. Удаление ===");
await t("/удалить ответом — автор может", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("700", { id: 701, uid: 42, name: "Ася" }));
  const texts = await send(env, msg("/удалить", { uid: 42, reply: 701 }));
  assert.match(texts[0], /Удалил: Ася — <b>700 ₽<\/b>/);
  assert.equal(JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e.length, 0);
  assert.equal(JSON.parse(kv.m.get("svc:42")).length, 0, "и из облака приложения");
});

await t("/отмена убирает свою последнюю", async () => {
  const kv = makeKV(), env = envOf(kv);
  const now = Math.floor(Date.now() / 1000);
  await send(env, msg("100", { id: 711, uid: 42, date: now - 100 }));
  await send(env, msg("200", { id: 712, uid: 42, date: now }));
  await send(env, msg("999", { id: 713, uid: 77, date: now }));
  const texts = await send(env, msg("/отмена", { uid: 42 }));
  assert.match(texts[0], /200 ₽/);
  const left = JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e;
  assert.equal(left.length, 2);
  assert.ok(left.some((e) => e.m === 711));
  assert.ok(left.some((e) => e.m === 713));
});

await t("/сброс без «да» — только предупреждение", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("500", { id: 721 }));
  const texts = await send(env, msg("/сброс", { uid: 55 }));
  assert.match(texts[0], /удалит/);
  assert.equal(JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e.length, 1);
});

await t("/сброс да — чистит беседу и облако участников", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("500", { id: 731, uid: 42 }));
  await send(env, msg("600", { id: 732, uid: 43 }));
  const texts = await send(env, msg("/сброс да", { uid: 55 }));
  assert.match(texts[0], /Удалено записей: 2/);
  assert.equal(JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e.length, 0);
  assert.equal(JSON.parse(kv.m.get("svc:42")).length, 0);
  assert.equal(JSON.parse(kv.m.get("svc:43")).length, 0);
});

console.log("\n=== 4. Личка ===");
await t("/start даёт кнопку приложения", async () => {
  const kv = makeKV(), env = envOf(kv);
  calls.length = 0;
  const res = await bot.fetch(new Request("https://x/webhook", {
    method: "POST", headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "sec" },
    body: JSON.stringify({ update_id: 5, message: msg("/start", { chatType: "private", chatId: 111, uid: 111 }) }),
  }), env, { waitUntil() {} });
  assert.equal(res.status, 200);
  const sm = calls.find((c) => c.method === "sendMessage");
  assert.match(sm.params.text, /Смена/);
  assert.equal(sm.params.reply_markup.inline_keyboard[0][0].web_app.url, "https://example.com/");
});

await t("/remind 22:30 сохраняется в KV", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("/remind 22:30", { chatType: "private", chatId: 111, uid: 111 }));
  const rem = JSON.parse(kv.m.get("bot:reminders"));
  assert.deepEqual(rem["111"], { enabled: true, time: "22:30", tz: "Europe/Samara" });
});

await t("/remind off выключает", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("/remind 23:00", { chatType: "private", chatId: 111, uid: 111 }));
  await send(env, msg("/remind off", { chatType: "private", chatId: 111, uid: 111 }));
  assert.equal(JSON.parse(kv.m.get("bot:reminders"))["111"].enabled, false);
});

await t("кривое время не принимается", async () => {
  const kv = makeKV(), env = envOf(kv);
  const texts = await send(env, msg("/remind 25:99", { chatType: "private", chatId: 111, uid: 111 }));
  assert.match(texts[0], /Не понял время/);
  assert.equal(kv.m.get("bot:reminders"), undefined);
});

console.log("\n=== 5. Безопасность и устойчивость ===");
await t("чужой секрет — 403", async () => {
  const kv = makeKV(), env = envOf(kv);
  const res = await bot.fetch(new Request("https://x/webhook", {
    method: "POST", headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "wrong" },
    body: "{}",
  }), env, { waitUntil() {} });
  assert.equal(res.status, 403);
});

await t("битый JSON — отвечаем 200, не падаем", async () => {
  const kv = makeKV(), env = envOf(kv);
  const res = await bot.fetch(new Request("https://x/webhook", {
    method: "POST", headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "sec" },
    body: "{не json",
  }), env, { waitUntil() {} });
  assert.equal(res.status, 200);
});

await t("ошибка в обработчике — 200 (иначе Telegram зациклит)", async () => {
  const kv = makeKV(), env = envOf(kv);
  env.SMENA_KV.get = async () => { throw new Error("KV упал"); };
  const res = await bot.fetch(new Request("https://x/webhook", {
    method: "POST", headers: { "content-type": "application/json", "X-Telegram-Bot-Api-Secret-Token": "sec" },
    body: JSON.stringify({ update_id: 9, message: msg("100") }),
  }), env, { waitUntil() {} });
  assert.equal(res.status, 200);
});

await t("чат без типа не ломает /itog", async () => {
  const kv = makeKV(), env = envOf(kv);
  const texts = await send(env, msg("/итог"));
  assert.match(texts[0], /Пока пусто|Всего/);
});

console.log("\n=== 6. Совместимость с приложением ===");
await t("формат svc:<uid> — как у Python (c,m,a,d,t,n)", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("1764", { id: 737, uid: 304805716, chatId: CHAT, name: "сашенька" }));
  const arr = JSON.parse(kv.m.get("svc:304805716"));
  assert.equal(arr.length, 1);
  assert.deepEqual(Object.keys(arr[0]).sort(), ["a", "c", "d", "m", "n", "t"]);
  assert.equal(arr[0].m, 737);
  assert.equal(arr[0].a, 1764);
});

await t("часовой пояс беседы уважается при датировании", async () => {
  const kv = makeKV(), env = envOf(kv);
  await send(env, msg("/tz Asia/Vladivostok", { uid: 55 }));
  // 23:00 UTC 10 декабря = 09:00 11 декабря во Владивостоке
  const ts = Math.floor(Date.UTC(2026, 11, 10, 23, 0, 0) / 1000);
  await send(env, msg("500", { id: 902, date: ts, uid: 42 }));
  const e = JSON.parse(kv.m.get(`svc:chat:${CHAT}`)).e[0];
  assert.equal(e.d, "2026-12-11", "должно быть 11-е по Владивостоку");
});

console.log(`\n===== ${pass} прошли, ${fail} упали =====\n`);
process.exit(fail ? 1 : 0);
