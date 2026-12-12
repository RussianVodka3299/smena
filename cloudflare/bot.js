/**
 * Смена — бот для Cloudflare Workers (webhook, 0 ₽/мес).
 *
 * Заменяет bot_gh.py (GitHub Actions + long polling + 5.5-часовые смены).
 * Здесь нет ни смен, ни сторожа, ни git-коммитов: Telegram сам присылает
 * каждое сообщение POST-запросом, ответ уходит за миллисекунды.
 *
 * Что перенесено один-в-один из Python:
 *   • приём сумм обслуживания в беседе + реакция 👌
 *   • /итог /неделя /месяц /удалить /отмена /сброс /tz /сервис
 *   • /start /help /remind /tz в личке
 *   • запись в Cloudflare KV (svc:<uid>) — приложение читает оттуда
 *
 * Состояние (в KV, не в git):
 *   bot:offset        — не нужен при webhook (Telegram не переспрашивает)
 *   bot:reminders     — {uid: {enabled,time,tz,last_sent}}
 *   svc:chat:<id>     — {tz, entries:[...]} записи беседы для отчётов
 *   svc:<uid>         — суммы конкретного официанта для приложения (старый формат)
 *
 * Все секреты — через env: BOT_TOKEN, WEBHOOK_SECRET, WEBAPP_URL, DEFAULT_TZ.
 */

const TZ_DEFAULT = "Europe/Samara";

/* ------------------------------------------------------------------ */
/* helpers                                                             */
/* ------------------------------------------------------------------ */

const json = (obj, status = 200, extra = {}) =>
  new Response(JSON.stringify(obj), {
    status,
    headers: { "content-type": "application/json; charset=utf-8", ...extra },
  });

async function tg(env, method, params = {}) {
  const res = await fetch(`https://api.telegram.org/bot${env.BOT_TOKEN}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json" },
    body: JSON.stringify(params),
  });
  try {
    return await res.json();
  } catch {
    return { ok: false };
  }
}

const esc = (s) =>
  String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;");

const fmtMoney = (v) => {
  const r = Math.round(v * 100) / 100;
  const s = Number.isInteger(r) ? String(r) : r.toFixed(2).replace(".", ",");
  return s.replace(/\B(?=(\d{3})+(?!\d))/g, " ") + " ₽";
};

/** Сумма из сообщения ЦЕЛИКОМ. «18:00», «1250+800» — не суммы. */
const AMOUNT_RE = /^(?:[0-9]{1,3}(?: [0-9]{3})+|[0-9]+)(?:[.,][0-9]{1,2})?$/;
const CURRENCY_RE = /(₽|руб\.?|рублей|р\.|р)$/;

function parseAmount(text) {
  if (!text) return null;
  let s = String(text).trim().toLowerCase().replace(/\u00a0/g, " ");
  s = s.replace(CURRENCY_RE, "").trim();
  if (!AMOUNT_RE.test(s)) return null;
  const v = parseFloat(s.replace(/ /g, "").replace(",", "."));
  if (!isFinite(v) || v <= 0 || v > 10_000_000) return null;
  return v;
}

/** '/итог@RaveSmenaBot 5' -> ['итог', '5'] */
function cmdOf(text) {
  if (!text || !text.startsWith("/")) return [null, ""];
  const m = text.match(/^\/([^\s@]+)(?:@\S+)?\s*([\s\S]*)$/);
  if (!m) return [null, ""];
  return [m[1].toLowerCase(), (m[2] || "").trim()];
}

function displayName(user) {
  const n = (user?.first_name || "").trim();
  if (n) return n;
  if (user?.username) return "@" + user.username;
  return "Участник";
}

/** Дата YYYY-MM-DD в часовом поясе беседы. */
function dateInTz(ts, tzName) {
  const tz = tzName || TZ_DEFAULT;
  try {
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: tz, year: "numeric", month: "2-digit", day: "2-digit",
    }).format(new Date(ts * 1000));
  } catch {
    return new Intl.DateTimeFormat("en-CA", {
      timeZone: TZ_DEFAULT, year: "numeric", month: "2-digit", day: "2-digit",
    }).format(new Date(ts * 1000));
  }
}

const shiftDays = (iso, days) => {
  const d = new Date(iso + "T12:00:00Z");
  d.setUTCDate(d.getUTCDate() + days);
  return d.toISOString().slice(0, 10);
};

function todayInTz(tzName) {
  return dateInTz(Math.floor(Date.now() / 1000), tzName);
}

function monthTitle(iso) {
  const [y, m] = iso.split("-").map(Number);
  const months = ["января","февраля","марта","апреля","мая","июня",
    "июля","августа","сентября","октября","ноября","декабря"];
  return `${months[m - 1]} ${y}`;
}

const appKeyboard = (chatType, webappUrl) => {
  const btn = chatType === "private"
    ? { text: "📅 Открыть Смена", web_app: { url: webappUrl } }
    : { text: "📅 Открыть Смена", url: "https://t.me/RaveSmenaBot?startapp" };
  return { inline_keyboard: [[btn]] };
};

/* ------------------------------------------------------------------ */
/* тексты (перенесены дословно)                                        */
/* ------------------------------------------------------------------ */

const SVC_HELP =
  "<b>Учёт обслуживания</b>\n\n" +
  "Пришлите сумму <b>просто числом</b> — например <code>1 250</code>.\n" +
  "Я запомню и поставлю 👍. Ничего писать не надо.\n\n" +
  "<b>Команды</b>\n" +
  "/итог — за сегодня\n" +
  "/неделя — за 7 дней\n" +
  "/месяц — за месяц с рейтингом\n" +
  "/удалить — ответом на сообщение с суммой\n" +
  "/отмена — убрать свою последнюю запись\n" +
  "/сброс да — очистить всё (админ)\n" +
  "/tz Europe/Samara — часовой пояс беседы\n\n" +
  "Считаются только сообщения, состоящие из числа целиком: " +
  "«18:00» или «в 9 приду» суммой не считаются.";

const WELCOME =
  "<b>Смена</b> — твой календарь заработка.\n\n" +
  "• Ставь смены: часы × ставка\n" +
  "• Добавляй чаевые и доп. заработок\n" +
  "• Вноси кассу — она считается отдельно от дохода\n" +
  "• Смотри итоги за смену и месяц\n\n" +
  "Данные хранятся на устройстве и привязаны к аккаунту.\n" +
  "Бэкап — в настройках приложения.\n\n" +
  "/remind 22:30 — напоминание внести смену\n" +
  "/remind off — выключить\n" +
  "/tz Europe/Samara — часовой пояс\n" +
  "/сервис — учёт обслуживания в беседе";

const WELCOME_GROUP =
  "<b>Привет! Я считаю обслуживание в этой беседе.</b>\n\n" +
  "Пришлите сумму просто числом — например <code>1 250</code> — " +
  "я запомню и поставлю 👍.\n\n" +
  "/итог — за сегодня\n" +
  "/неделя — за 7 дней\n" +
  "/месяц — за месяц с рейтингом\n" +
  "/сервис — все команды\n\n" +
  "Чтобы я видел сообщения, админ беседы должен один раз выключить " +
  "приватный режим в @BotFather (/setprivacy).";

/* ------------------------------------------------------------------ */
/* хранение                                                           */
/* ------------------------------------------------------------------ */

const getJson = async (env, key, fallback) => {
  try {
    const raw = await env.SMENA_KV.get(key);
    return raw ? JSON.parse(raw) : fallback;
  } catch {
    return fallback;
  }
};
const putJson = (env, key, obj) => env.SMENA_KV.put(key, JSON.stringify(obj));

const chatKey = (chatId) => `svc:chat:${chatId}`;

async function chatRec(env, chatId) {
  return getJson(env, chatKey(chatId), { tz: null, e: [] });
}

/** Суммы официанта для приложения — тот же формат, что писал Python. */
async function addToUserCloud(env, e) {
  const key = `svc:${e.u}`;
  const list = await getJson(env, key, []);
  if (!list.some((x) => x.c === e.c && x.m === e.m)) {
    list.push({ c: e.c, m: e.m, a: e.a, d: e.d, t: e.t, n: e.n });
    if (list.length > 5000) list.splice(0, list.length - 5000);
    await putJson(env, key, list);
  }
}

async function delFromUserCloud(env, uid, chatId, msgId) {
  const key = `svc:${uid}`;
  const list = await getJson(env, key, []);
  const kept = list.filter((x) => !(x.c === chatId && x.m === msgId));
  await putJson(env, key, kept);
}

/* ------------------------------------------------------------------ */
/* отчёты                                                             */
/* ------------------------------------------------------------------ */

function periodStats(entries, since, until) {
  let total = 0;
  const per = {};
  for (const e of entries) {
    if (!e.d || e.d < since || e.d > until) continue;
    total += e.a || 0;
    const rec = (per[e.u] ||= { n: e.n, s: 0, c: 0 });
    rec.s += e.a || 0;
    rec.c += 1;
  }
  const people = Object.values(per).sort((x, y) =>
    y.s - x.s || x.n.toLowerCase().localeCompare(y.n.toLowerCase()));
  return { total, people };
}

function renderStats(title, total, people, withRating = true) {
  const count = people.reduce((s, p) => s + p.c, 0);
  const lines = [`<b>${esc(title)}</b>`, `Всего: <b>${fmtMoney(total)}</b> · записей: ${count}`];
  if (!people.length) {
    lines.push("\nПока пусто — пришлите сумму числом.");
    return lines.join("\n");
  }
  lines.push("");
  people.forEach((p, i) => {
    let medal = "";
    if (withRating && people.length > 1) {
      medal = { 1: "🥇 ", 2: "🥈 ", 3: "🥉 " }[i + 1] || `${i + 1}. `;
    }
    lines.push(`${medal}${esc(p.n)} — <b>${fmtMoney(p.s)}</b> (${p.c})`);
  });
  return lines.join("\n");
}

async function isAdmin(env, chatId, userId) {
  const res = await tg(env, "getChatMember", { chat_id: chatId, user_id: userId });
  if (!res?.ok) return false;
  return ["creator", "administrator"].includes(res.result?.status);
}

/* ------------------------------------------------------------------ */
/* обработка сообщений                                                */
/* ------------------------------------------------------------------ */

async function handleGroup(env, msg) {
  const chatId = msg.chat.id;
  const user = msg.from || {};
  if (user.is_bot) return;
  const text = (msg.text || msg.caption || "").trim();
  const rec = await chatRec(env, chatId);
  const tz = rec.tz || TZ_DEFAULT;

  const [name, arg] = cmdOf(text);
  if (name) {
    const handled = await handleServiceCommand(env, name, arg, msg, rec, tz);
    if (handled) await putJson(env, chatKey(chatId), rec);
    return;
  }

  const amount = parseAmount(text);
  if (amount === null) return;

  const ts = msg.date || Math.floor(Date.now() / 1000);
  const date = dateInTz(ts, tz);

  rec.e ||= [];
  if (rec.e.some((e) => e.m === msg.message_id && e.u === user.id)) return;

  const entry = {
    m: msg.message_id, u: user.id, n: displayName(user),
    a: amount, d: date, t: ts, c: chatId,
  };
  rec.e.push(entry);
  await putJson(env, chatKey(chatId), rec);
  await addToUserCloud(env, entry);

  // тихое подтверждение
  await tg(env, "setMessageReaction", {
    chat_id: chatId, message_id: msg.message_id,
    reaction: [{ type: "emoji", emoji: "👍" }],
  });
}

async function handleServiceCommand(env, name, arg, msg, rec, tz) {
  const chatId = msg.chat.id;
  const reply = (text) =>
    tg(env, "sendMessage", { chat_id: chatId, text, parse_mode: "HTML" });
  const today = todayInTz(tz);
  const entries = rec.e || [];

  if (["сервис", "service", "обслуживание", "help", "помощь", "start"].includes(name)) {
    await reply(name === "start" ? WELCOME_GROUP : SVC_HELP);
    return true;
  }

  if (["итог", "itog", "сегодня", "today"].includes(name)) {
    const { total, people } = periodStats(entries, today, today);
    await reply(renderStats(`Обслуживание · ${today.split("-").reverse().join(".")}`, total, people));
    return false; // состояние не менялось
  }

  if (["неделя", "week"].includes(name)) {
    const since = shiftDays(today, -6);
    const { total, people } = periodStats(entries, since, today);
    await reply(renderStats("Обслуживание · 7 дней", total, people));
    return false;
  }

  if (["месяц", "month", "топ"].includes(name)) {
    const since = today.slice(0, 8) + "01";
    const { total, people } = periodStats(entries, since, today);
    await reply(renderStats(`Обслуживание · ${monthTitle(today)}`, total, people));
    return false;
  }

  if (["удалить", "delete"].includes(name)) {
    const rep = msg.reply_to_message;
    if (!rep) {
      await reply("Ответьте этой командой на сообщение с суммой — я удалю запись.");
      return false;
    }
    const target = entries.find((e) => e.m === rep.message_id);
    if (!target) {
      await reply("Не нашёл запись по этому сообщению.");
      return false;
    }
    const uid = msg.from?.id;
    if (uid !== target.u && !(await isAdmin(env, chatId, uid))) {
      await reply("Удалить может автор записи или админ беседы.");
      return false;
    }
    rec.e = entries.filter((e) => e !== target);
    await delFromUserCloud(env, target.u, chatId, target.m);
    await reply(`Удалил: ${esc(target.n)} — <b>${fmtMoney(target.a)}</b>`);
    return true;
  }

  if (["отмена", "undo"].includes(name)) {
    const uid = msg.from?.id;
    const mine = entries.filter((e) => e.u === uid);
    if (!mine.length) {
      await reply("У тебя пока нет записей.");
      return false;
    }
    const last = mine.reduce((a, b) => (b.t > a.t ? b : a));
    rec.e = entries.filter((e) => e !== last);
    await delFromUserCloud(env, last.u, chatId, last.m);
    await reply(`Убрал твою последнюю запись: <b>${fmtMoney(last.a)}</b>`);
    return true;
  }

  if (["сброс", "reset"].includes(name)) {
    const uid = msg.from?.id;
    if (!(await isAdmin(env, chatId, uid))) {
      await reply("Очистить может только админ беседы.");
      return false;
    }
    if (!["да", "yes", "1"].includes(arg.trim().toLowerCase())) {
      await reply("Это удалит <b>все</b> записи обслуживания в этой беседе.\n" +
        "Если уверены — отправьте <code>/сброс да</code>");
      return false;
    }
    const count = entries.length;
    // чистим и облачные записи этой беседы по всем участникам
    const uids = [...new Set(entries.map((e) => e.u))];
    for (const u of uids) {
      const key = `svc:${u}`;
      const list = await getJson(env, key, []);
      await putJson(env, key, list.filter((x) => x.c !== chatId));
    }
    rec.e = [];
    await reply(`Очистил. Удалено записей: ${count}.`);
    return true;
  }

  if (name === "tz") {
    if (!arg) {
      await reply(`Пояс беседы: <b>${esc(rec.tz || TZ_DEFAULT)}</b>`);
      return false;
    }
    try {
      new Intl.DateTimeFormat("en-CA", { timeZone: arg });
    } catch {
      await reply("Неизвестный пояс. Пример: <code>/tz Europe/Samara</code>");
      return false;
    }
    rec.tz = arg;
    await reply(`Часовой пояс беседы: <b>${esc(arg)}</b>`);
    return true;
  }

  return false;
}

async function handlePrivate(env, msg) {
  const chatId = msg.chat.id;
  const user = msg.from || {};
  const uid = String(user.id);
  const text = (msg.text || "").trim();
  const webapp = env.WEBAPP_URL || "https://russianvodka3299.github.io/smena/";

  const say = (t, markup) =>
    tg(env, "sendMessage", {
      chat_id: chatId, text: t, parse_mode: "HTML",
      ...(markup ? { reply_markup: markup } : {}),
    });

  if (text.startsWith("/start")) {
    await say(WELCOME, appKeyboard("private", webapp));
    return;
  }

  const [name, arg] = cmdOf(text);

  if (["help", "помощь"].includes(name)) {
    await say("Открой приложение по кнопке ниже — там календарь и все суммы.\n\n" +
      "Напоминания: <code>/remind 22:30</code> или <code>/remind off</code>\n" +
      "Обслуживание в беседе: <code>/сервис</code>",
      appKeyboard("private", webapp));
    return;
  }

  if (name === "сервис") {
    await say("Учёт обслуживания работает в <b>групповой беседе</b>.\n\n" +
      "Добавьте меня туда, отправьте <code>/сервис</code> — покажу команды.\n" +
      "Если я не реагирую на числа, админ должен выключить приватный режим " +
      "в @BotFather (/setprivacy).");
    return;
  }

  const reminders = await getJson(env, "bot:reminders", {});

  if (name === "remind") {
    const cfg = reminders[uid] || {};
    if (!arg) {
      await say(cfg.enabled
        ? `Напоминания включены в <b>${esc(cfg.time || "22:30")}</b> (${esc(cfg.tz || TZ_DEFAULT)}).\nВыключить: <code>/remind off</code>`
        : "Напоминания выключены.\nВключить: <code>/remind 22:30</code>");
      return;
    }
    const val = arg.toLowerCase();
    if (["off", "выкл", "0", "нет"].includes(val)) {
      cfg.enabled = false;
      reminders[uid] = cfg;
      await putJson(env, "bot:reminders", reminders);
      await say("Ок, напоминания выключены.");
      return;
    }
    const m = val.replace(".", ":").match(/^(\d{1,2}):(\d{1,2})$/);
    const hh = m ? parseInt(m[1], 10) : -1;
    const mm = m ? parseInt(m[2], 10) : -1;
    if (!(hh >= 0 && hh < 24 && mm >= 0 && mm < 60)) {
      await say("Не понял время. Пример: <code>/remind 22:30</code>");
      return;
    }
    cfg.enabled = true;
    cfg.time = `${String(hh).padStart(2, "0")}:${String(mm).padStart(2, "0")}`;
    cfg.tz ||= TZ_DEFAULT;
    reminders[uid] = cfg;
    await putJson(env, "bot:reminders", reminders);
    await say(`Включил: каждый день в <b>${cfg.time}</b> (${esc(cfg.tz)}).\nНе забудь внести чаевые 🙂`,
      appKeyboard("private", webapp));
    return;
  }

  if (name === "tz") {
    const cfg = reminders[uid] || {};
    if (!arg) {
      await say(`Твой пояс: <b>${esc(cfg.tz || TZ_DEFAULT)}</b>\nСменить: <code>/tz Europe/Samara</code>`);
      return;
    }
    try {
      new Intl.DateTimeFormat("en-CA", { timeZone: arg });
    } catch {
      await say("Неизвестный пояс. Пример: <code>/tz Europe/Samara</code>");
      return;
    }
    cfg.tz = arg;
    reminders[uid] = cfg;
    await putJson(env, "bot:reminders", reminders);
    await say(`Часовой пояс: <b>${esc(arg)}</b>`);
    return;
  }

  await say("Я маленький бот: все смены, чаевые и касса — в приложении по кнопке 👇",
    appKeyboard("private", webapp));
}

/* ------------------------------------------------------------------ */
/* напоминания (cron)                                                 */
/* ------------------------------------------------------------------ */

async function runReminders(env) {
  const reminders = await getJson(env, "bot:reminders", {});
  const now = Math.floor(Date.now() / 1000);
  let sent = 0;

  for (const [uid, cfg] of Object.entries(reminders)) {
    if (!cfg.enabled) continue;
    const today = dateInTz(now, cfg.tz || TZ_DEFAULT);
    if (cfg.last_sent === today) continue;

    // текущее время в поясе пользователя
    let hhNow, mmNow;
    try {
      const parts = new Intl.DateTimeFormat("en-GB", {
        timeZone: cfg.tz || TZ_DEFAULT, hour: "2-digit", minute: "2-digit", hour12: false,
      }).formatToParts(new Date(now * 1000));
      hhNow = parseInt(parts.find((p) => p.type === "hour").value, 10);
      mmNow = parseInt(parts.find((p) => p.type === "minute").value, 10);
    } catch {
      continue;
    }

    const [th, tm] = (cfg.time || "22:30").split(":").map(Number);
    const target = th * 60 + tm;
    const cur = hhNow * 60 + mmNow;
    // окно 25 минут — как было в Python
    if (cur < target || cur >= target + 25) continue;

    const res = await tg(env, "sendMessage", {
      chat_id: Number(uid),
      text: "Как прошла смена? 👀\nВнеси часы, чаевые и кассу — и сразу увидишь, сколько заработал.",
      reply_markup: appKeyboard("private", env.WEBAPP_URL || "https://russianvodka3299.github.io/smena/"),
    });
    if (res?.ok) {
      cfg.last_sent = today;
      reminders[uid] = cfg;
      sent += 1;
    }
  }

  if (sent) await putJson(env, "bot:reminders", reminders);
  return sent;
}

/* ------------------------------------------------------------------ */
/* вход                                                               */
/* ------------------------------------------------------------------ */

export default {
  async fetch(request, env, ctx) {
    const url = new URL(request.url);

    if (url.pathname === "/" || url.pathname === "/health") {
      return json({ ok: true, service: "smena-bot", version: 1, mode: "webhook" });
    }

    // cron: напоминания
    if (url.pathname === "/cron") {
      if (url.searchParams.get("secret") !== env.WEBHOOK_SECRET) {
        return json({ ok: false }, 403);
      }
      const sent = await runReminders(env);
      return json({ ok: true, sent });
    }

    if (url.pathname !== "/webhook" || request.method !== "POST") {
      return json({ ok: false, error: "not_found" }, 404);
    }

    // Telegram присылает секрет в заголовке
    if (env.WEBHOOK_SECRET &&
        request.headers.get("X-Telegram-Bot-Api-Secret-Token") !== env.WEBHOOK_SECRET) {
      return json({ ok: false, error: "forbidden" }, 403);
    }

    let update;
    try {
      update = await request.json();
    } catch {
      return json({ ok: true }); // пустое тело — не ошибка
    }

    const msg = update.message || update.edited_message;
    if (!msg) return json({ ok: true });

    try {
      if (msg.chat.type === "private") {
        await handlePrivate(env, msg);
      } else if (msg.chat.type === "group" || msg.chat.type === "supergroup") {
        await handleGroup(env, msg);
      }
    } catch (e) {
      // Всегда отвечаем 200, иначе Telegram будет повторять апдейт
      console.error("handler error", e && e.stack ? e.stack : String(e));
    }

    return json({ ok: true });
  },

  // Cloudflare Cron Trigger — если добавим в wrangler.toml
  async scheduled(event, env, ctx) {
    ctx.waitUntil(runReminders(env).catch(() => {}));
  },
};
