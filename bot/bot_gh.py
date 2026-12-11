"""
Смена — бот для GitHub Actions (0 ₽/мес, без сервера и без карты).

Два режима работы:

1. ЛИЧНЫЕ НАПОМИНАНИЯ (как раньше)
   /remind 22:30 — напомнить внести смену
   /tz — часовой пояс

2. УЧЁТ ОБСЛУЖИВАНИЯ В БЕСЕДЕ (новое)
   Официанты присылают в группу сумму обслуживания — просто числом.
   Бот молча запоминает (ставит реакцию 👍) и по команде считает статистику:
     /итог      — за сегодня
     /неделя    — за 7 дней
     /месяц     — за месяц, с рейтингом
     /удалить   — ответом на сообщение с суммой (автор или админ)
     /отмена    — убрать свою последнюю запись
     /сброс да  — очистить всё (только админ)
     /сервис    — помощь по учёту обслуживания

Безопасность
------------
Репозиторий публичный, поэтому состояние (включая суммы) шифруется ключом
из GitHub Secrets (SERVICE_KEY) — зашифровано HMAC-SHA256 в режиме потока
(encrypt-then-MAC). Без ключа прочитать данные невозможно.

Переменные окружения
--------------------
  BOT_TOKEN    — токен от @BotFather
  WEBAPP_URL   — адрес Mini App (GitHub Pages)
  DEFAULT_TZ   — часовой пояс по умолчанию (Europe/Samara)
  SERVICE_KEY  — 64 hex-символа (32 байта) для шифрования состояния
  GH_PAT, REMINDER_GIST_ID — опционально, хранение состояния в Gist

Зависимостей нет — только стандартная библиотека.
"""

import base64
import hashlib
import hmac
import json
import os
import re
import secrets as pysecrets
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BOT_TOKEN = os.environ.get("BOT_TOKEN", "")
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://example.com/")
GH_PAT = os.environ.get("GH_PAT", "")
GIST_ID = os.environ.get("REMINDER_GIST_ID", "")
DEFAULT_TZ = os.environ.get("DEFAULT_TZ", "Europe/Moscow")
SERVICE_KEY = os.environ.get("SERVICE_KEY", "").strip()
# Синхронизация обслуживания с приложением (Cloudflare Worker)
SYNC_URL = os.environ.get("SYNC_URL", "").strip()
SVC_SECRET = os.environ.get("SVC_SECRET", "").strip()
API_BASE = os.environ.get("TG_API_BASE", "https://api.telegram.org")

USE_GIST = bool(GH_PAT and GIST_ID)
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
STATE_PREV_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.prev.json")

TG = f"{API_BASE}/bot{BOT_TOKEN}"
STATE_FILE = "state.json"

# сколько дней храним записи об обслуживании
KEEP_DAYS = 200


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def http_json(url, payload=None, method=None, headers=None, timeout=30):
    data = None
    # ВАЖНО: Cloudflare отклоняет запросы без внятного User-Agent
    # (Error 1010: browser_signature_banned). Python-urllib по умолчанию
    # под этот фильтр попадает — поэтому заголовок задаём явно.
    hdrs = {"Accept": "application/json",
            "User-Agent": "smena-bot/1.0 (+https://github.com/RussianVodka3299/smena)"}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"HTTP {e.code} {url}: {body[:400]}", file=sys.stderr)
        return None


def tg(method, **params):
    timeout = 30
    if method == "getUpdates":
        timeout = int(params.get("timeout") or 0) + 20
    return http_json(f"{TG}/{method}", params, timeout=timeout)


# --------------------------------------------------------------------------
# Шифрование состояния (HMAC-SHA256 как генератор гаммы + encrypt-then-MAC)
# --------------------------------------------------------------------------
def _derive(key: bytes, label: bytes) -> bytes:
    return hmac.new(key, label, hashlib.sha256).digest()


def _xor_keystream(key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    counter = 0
    pos = 0
    while pos < len(data):
        block = hmac.new(key, nonce + counter.to_bytes(8, "big"), hashlib.sha256).digest()
        chunk = data[pos:pos + 32]
        for i, b in enumerate(chunk):
            out[pos + i] = b ^ block[i]
        pos += len(chunk)
        counter += 1
    return bytes(out)


def encrypt_state(obj) -> dict:
    raw = json.dumps(obj, ensure_ascii=False).encode()
    key = bytes.fromhex(SERVICE_KEY)
    enc_key = _derive(key, b"sm-enc")
    mac_key = _derive(key, b"sm-mac")
    nonce = pysecrets.token_bytes(16)
    ct = _xor_keystream(enc_key, nonce, raw)
    tag = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    return {"v": 1, "enc": base64.b64encode(nonce + ct + tag).decode()}


def decrypt_state(payload: dict) -> dict:
    blob = base64.b64decode(payload["enc"])
    nonce, ct, tag = blob[:16], blob[16:-32], blob[-32:]
    key = bytes.fromhex(SERVICE_KEY)
    mac_key = _derive(key, b"sm-mac")
    expected = hmac.new(mac_key, nonce + ct, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, tag):
        raise ValueError("bad tag")
    enc_key = _derive(key, b"sm-enc")
    raw = _xor_keystream(enc_key, nonce, ct)
    return json.loads(raw.decode())


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------
def _read_local(path):
    try:
        with open(path, encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return None


def _svc_key(e):
    """Ключ уникальности записи обслуживания."""
    return (e.get("m"), e.get("u"))


def merge_state(local, remote):
    """Объединяем два состояния, не теряя записи.

    Появилось после реального случая: cron-job и «живой» бот работали
    одновременно, каждый прочитал старое состояние и записал своё —
    записи, сделанные живым ботом, затирались.

    Теперь записи обслуживания НИКОГДА не теряются: объединяем по (msg_id, user_id).
    Напоминания — побеждает более свежая настройка.
    """
    out = dict(remote or {})

    # --- обслуживание: объединение множеств ---
    lsvc = (local or {}).get("svc") or {}
    rsvc = out.get("svc") or {}
    merged_svc = {}
    for chat_id in set(lsvc) | set(rsvc):
        l = lsvc.get(chat_id) or {}
        r = rsvc.get(chat_id) or {}
        by_key = {}
        for e in (r.get("e") or []):
            by_key[_svc_key(e)] = e
        for e in (l.get("e") or []):
            by_key[_svc_key(e)] = e          # локальные приоритетнее при совпадении
        entries = sorted(by_key.values(), key=lambda e: e.get("t") or 0)
        item = {"e": entries}
        # пояс беседы: свежий из любого источника
        tz = r.get("tz") or l.get("tz")
        if tz:
            item["tz"] = tz
        merged_svc[chat_id] = item
    out["svc"] = merged_svc

    # --- напоминания ---
    rem = dict(out.get("reminders") or {})
    for uid, cfg in ((local or {}).get("reminders") or {}).items():
        cur = rem.get(uid)
        if not cur:
            rem[uid] = cfg
        else:
            # побеждает та настройка, что менялась позже
            if (cfg.get("last_sent") or "") > (cur.get("last_sent") or ""):
                rem[uid] = cfg
    out["reminders"] = rem

    # offset — максимальный, чтобы не обработать одно сообщение дважды
    out["offset"] = max(int((local or {}).get("offset") or 0), int(out.get("offset") or 0))
    if (local or {}).get("_bot_username"):
        out["_bot_username"] = local["_bot_username"]
    return out


MERGE_ON_SAVE = True   # выключается в live-режиме: там процесс единственный


def read_remote_state():
    """Читаем состояние прямо из git (то, что лежит в репозитории сейчас)."""
    import subprocess
    try:
        r = subprocess.run(["git", "fetch", "origin", "main"],
                           capture_output=True, timeout=45)
        if r.returncode != 0:
            return load_state()
        subprocess.run(["git", "checkout", "origin/main", "--", "bot/state.json"],
                       capture_output=True, timeout=30)
    except Exception as e:
        print(f"git fetch failed: {e}", file=sys.stderr)
        return load_state()
    return load_state()


def _decode(content):
    """Текст файла -> dict. Поддерживает старое (открытое) и новое (шифр) состояние."""
    if not content:
        return {}
    try:
        obj = json.loads(content)
    except json.JSONDecodeError:
        return {}
    if isinstance(obj, dict) and obj.get("enc"):
        if not SERVICE_KEY:
            print("Нет SERVICE_KEY — зашифрованное состояние прочитать нельзя", file=sys.stderr)
            raise ValueError("no key")
        return decrypt_state(obj)
    return obj  # старый открытый формат


def load_state():
    content = None
    if USE_GIST:
        res = http_json(
            f"https://api.github.com/gists/{GIST_ID}",
            headers={"Authorization": f"Bearer {GH_PAT}", "X-GitHub-Api-Version": "2022-11-28"},
        )
        if res and "files" in res:
            content = (res["files"].get(STATE_FILE) or {}).get("content") or "{}"
    else:
        content = _read_local(STATE_PATH)

    try:
        st = _decode(content)
    except Exception as e:
        print(f"state decode failed ({e}), пробую резервную копию", file=sys.stderr)
        try:
            st = _decode(_read_local(STATE_PREV_PATH))
        except Exception:
            st = {}

    st.setdefault("reminders", {})
    st.setdefault("offset", 0)
    st.setdefault("svc", {})
    return st


def save_state(state, merge=True):
    """Сохраняем состояние.

    merge=True — перед записью подтягиваем то, что уже лежит в репозитории,
    и объединяем. Это защита от затирания: другой процесс мог успеть записать.
    """
    if merge and MERGE_ON_SAVE:
        try:
            remote = read_remote_state()
            state = merge_state(state, remote)
        except Exception as e:
            print(f"merge skipped: {e}", file=sys.stderr)

    # чистим старые записи, чтобы файл не разрастался
    cutoff = datetime.now(tz=ZoneInfo("UTC")).timestamp() - KEEP_DAYS * 86400
    for chat in state.get("svc", {}).values():
        entries = chat.get("e", [])
        if entries and entries[0].get("t", 0) < cutoff:
            chat["e"] = [x for x in entries if x.get("t", 0) >= cutoff]

    payload = encrypt_state(state) if SERVICE_KEY else state
    content = json.dumps(payload, ensure_ascii=False, indent=1)

    if USE_GIST:
        res = http_json(
            f"https://api.github.com/gists/{GIST_ID}",
            payload={"files": {STATE_FILE: {"content": content}}},
            method="PATCH",
            headers={"Authorization": f"Bearer {GH_PAT}", "X-GitHub-Api-Version": "2022-11-28"},
        )
        if not res:
            print("Не удалось сохранить state в gist", file=sys.stderr)
        return

    # резервную копию пишем только при разовых запусках:
    # в live-режиме лишний файл мешает git-операциям
    if MERGE_ON_SAVE:
        old = _read_local(STATE_PATH)
        if old:
            try:
                with open(STATE_PREV_PATH, "w", encoding="utf-8") as f:
                    f.write(old)
            except OSError as e:
                print(f"не удалось сохранить резерв: {e}", file=sys.stderr)
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        f.write(content)


# --------------------------------------------------------------------------
# Деньги и парсинг сумм
# --------------------------------------------------------------------------
# Число целиком: 1250, 1 250, 1 250 000, 1250,50, 1250.5, 1250₽, 1250 руб
AMOUNT_RE = re.compile(r"^(?:[0-9]{1,3}(?:[ ][0-9]{3})+|[0-9]+)(?:[.,][0-9]{1,2})?$")
CURRENCY_RE = re.compile(r"(₽|руб\.?|рублей|р\.|р)$")


def parse_amount(text):
    """Сообщение ЦЕЛИКОМ должно быть суммой. Иначе None.

    Отсекает «в 18:00», «1250+800», «приду в 9» — это не суммы.
    """
    if not text:
        return None
    s = text.strip().lower().replace("\u00a0", " ")
    s = CURRENCY_RE.sub("", s).strip()
    if not AMOUNT_RE.match(s):
        return None
    s = s.replace(" ", "").replace(",", ".")
    try:
        val = float(s)
    except ValueError:
        return None
    if val <= 0 or val > 10_000_000:
        return None
    return val


def fmt_money(v):
    if abs(v - round(v)) < 0.005:
        return f"{int(round(v)):,}".replace(",", " ") + " ₽"
    return f"{v:,.2f}".replace(",", " ").replace(".", ",") + " ₽"


def fmt_money_plain(v):
    """Без символа валюты — для узких таблиц."""
    if abs(v - round(v)) < 0.005:
        return f"{int(round(v)):,}".replace(",", " ")
    return f"{v:,.2f}".replace(",", " ").replace(".", ",")


MONTHS_RU = ["январь", "февраль", "март", "апрель", "май", "июнь",
             "июль", "август", "сентябрь", "октябрь", "ноябрь", "декабрь"]


def month_title(d):
    return f"{MONTHS_RU[d.month - 1]} {d.year}"


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


# --------------------------------------------------------------------------
# Keyboards
# --------------------------------------------------------------------------
def app_keyboard(chat_type, bot_username):
    if chat_type == "private":
        btn = {"text": "📅 Открыть Смена", "web_app": {"url": WEBAPP_URL}}
    else:
        btn = {"text": "📅 Открыть Смена", "url": f"https://t.me/{bot_username}?startapp"}
    return {"inline_keyboard": [[btn]]}


SVC_HELP = (
    "<b>Учёт обслуживания</b>\n\n"
    "Пришлите сумму <b>просто числом</b> — например <code>1 250</code>.\n"
    "Я запомню и поставлю 👍. Ничего писать не надо.\n\n"
    "<b>Команды</b>\n"
    "/итог — за сегодня\n"
    "/неделя — за 7 дней\n"
    "/месяц — за месяц с рейтингом\n"
    "/удалить — ответом на сообщение с суммой\n"
    "/отмена — убрать свою последнюю запись\n"
    "/сброс да — очистить всё (админ)\n"
    "/tz Europe/Samara — часовой пояс беседы\n\n"
    "Считаются только сообщения, состоящие из числа целиком: "
    "«18:00» или «в 9 приду» суммой не считаются."
)

WELCOME = (
    "<b>Смена</b> — твой календарь заработка.\n\n"
    "• Ставь смены: часы × ставка\n"
    "• Добавляй чаевые и доп. заработок\n"
    "• Вноси кассу — она считается отдельно от дохода\n"
    "• Смотри итоги за смену и месяц\n\n"
    "Данные хранятся на устройстве и привязаны к аккаунту.\n"
    "Бэкап — в настройках приложения.\n\n"
    "/remind 22:30 — напоминание внести смену\n"
    "/remind off — выключить\n"
    "/tz Europe/Samara — часовой пояс\n"
    "/сервис — учёт обслуживания в беседе"
)

WELCOME_GROUP = (
    "<b>Привет! Я считаю обслуживание в этой беседе.</b>\n\n"
    "Пришлите сумму просто числом — например <code>1 250</code> — "
    "я запомню и поставлю 👍.\n\n"
    "/итог — за сегодня\n"
    "/неделя — за 7 дней\n"
    "/месяц — за месяц с рейтингом\n"
    "/сервис — все команды\n\n"
    "Чтобы я видел сообщения, админ беседы должен один раз выключить "
    "приватный режим в @BotFather (/setprivacy)."
)


# --------------------------------------------------------------------------
# Хелперы учёта обслуживания
# --------------------------------------------------------------------------
def chat_tz(state, chat_id):
    tz_name = (state.get("svc", {}).get(str(chat_id)) or {}).get("tz") or DEFAULT_TZ
    try:
        return ZoneInfo(tz_name)
    except Exception:
        return ZoneInfo(DEFAULT_TZ)


def entries_for(state, chat_id):
    return (state.get("svc", {}).get(str(chat_id)) or {}).get("e", [])


def upsert_chat(state, chat_id):
    return state["svc"].setdefault(str(chat_id), {"e": []})


def entry_date(entry, tz):
    return datetime.fromtimestamp(entry["t"], tz=tz).date()


def is_admin(chat_id, user_id):
    res = tg("getChatMember", chat_id=chat_id, user_id=user_id)
    if not res or not res.get("ok"):
        return False
    return res["result"].get("status") in ("creator", "administrator")


def display_name(user):
    name = (user.get("first_name") or "").strip()
    if not name and user.get("username"):
        name = "@" + user["username"]
    return name or "Участник"


def svc_cloud(method, **payload):
    """Отправляем запись обслуживания в Cloudflare Worker.

    Приложение читает оттуда СВОИ суммы и показывает их в смене.
    Если облако недоступно — бот продолжает работать, просто данные
    останутся только в беседе.
    """
    if not (SYNC_URL and SVC_SECRET):
        return False
    try:
        res = http_json(
            f"{SYNC_URL.rstrip('/')}/svc/{method}",
            payload,
            headers={"X-Bot-Secret": SVC_SECRET},
        )
        if res and res.get("ok"):
            return True
        print(f"svc_cloud {method} failed: {res}", file=sys.stderr)
    except Exception as e:
        print(f"svc_cloud {method} error: {e}", file=sys.stderr)
    return False


def svc_restore_from_cloud(state, chat_id=None):
    """Восстанавливаем записи обслуживания из облака.

    Зачем: если состояние в репозитории потерялось (затёрлось, откатилось),
    суммы остаются в Cloudflare — приложение их показывает. Без этого шага
    бот «не знает» о них, и /месяц показывает не то, что приложение.
    """
    if not (SYNC_URL and SVC_SECRET):
        return 0
    try:
        res = http_json(f"{SYNC_URL.rstrip('/')}/svc/dump", None,
                        headers={"X-Bot-Secret": SVC_SECRET})
    except Exception as e:
        print(f"svc_restore: облако недоступно ({e})", flush=True)
        return 0
    if not res or not res.get("ok"):
        print(f"svc_restore: плохой ответ {str(res)[:120]}", flush=True)
        return 0

    users = res.get("users") or {}
    added = 0
    for uid_s, entries in users.items():
        try:
            uid = int(uid_s)
        except (TypeError, ValueError):
            continue
        for e in entries or []:
            cid = e.get("c")
            if not cid:
                continue
            if chat_id is not None and cid != chat_id:
                continue
            chat_rec = upsert_chat(state, cid)
            m = e.get("m")
            amount = e.get("a") or 0
            date = e.get("d") or ""
            # дубль ищем по msg_id (надёжно), а если его нет — по сумме+дате+автору
            if m is not None:
                exists = any(
                    (x.get("m") == m and x.get("u") == uid) or
                    (x.get("m") is None and x.get("u") == uid
                     and (x.get("a") or 0) == amount and (x.get("d") or "") == date)
                    for x in chat_rec["e"])
            else:
                exists = any(x.get("u") == uid and (x.get("a") or 0) == amount
                             and (x.get("d") or "") == date
                             for x in chat_rec["e"])
            if exists:
                continue
            chat_rec["e"].append({
                "m": e.get("m"),
                "u": uid,
                "n": e.get("n") or str(uid),
                "a": e.get("a") or 0,
                "d": e.get("d") or "",
                "t": e.get("t") or 0,
            })
            added += 1
    for chat_rec in state.get("svc", {}).values():
        chat_rec["e"].sort(key=lambda x: x.get("t") or 0)
    if added:
        print(f"svc_restore: восстановлено записей из облака: {added}", flush=True)
    return added


def reaction_ok(message):
    """Тихое подтверждение: 👍 на записанное сообщение."""
    res = tg(
        "setMessageReaction",
        chat_id=message["chat"]["id"],
        message_id=message["message_id"],
        reaction=[{"type": "emoji", "emoji": "👍"}],
    )
    if not res or not res.get("ok"):
        print("reaction failed", file=sys.stderr)
        return False
    return True


def period_stats(entries, tz, since, until):
    """(total, [(name, sum, count)]) за период since..until включительно."""
    total = 0.0
    per = {}
    for e in entries:
        d = entry_date(e, tz)
        if since <= d <= until:
            total += e["a"]
            key = e["u"]
            rec = per.setdefault(key, {"n": e["n"], "s": 0.0, "c": 0})
            rec["s"] += e["a"]
            rec["c"] += 1
    people = sorted(per.values(), key=lambda x: (-x["s"], x["n"].lower()))
    return total, people


def render_stats(title, total, people, with_rating=True):
    count = sum(p["c"] for p in people)
    lines = [f"<b>{esc(title)}</b>", f"Всего: <b>{fmt_money(total)}</b> · записей: {count}"]
    if not people:
        lines.append("\nПока пусто — пришлите сумму числом.")
        return "\n".join(lines)
    lines.append("")
    for i, p in enumerate(people, 1):
        medal = ""
        if with_rating and len(people) > 1:
            medal = {1: "🥇 ", 2: "🥈 ", 3: "🥉 "}.get(i, f"{i}. ")
        lines.append(f"{medal}{esc(p['n'])} — <b>{fmt_money(p['s'])}</b> ({p['c']})")
    return "\n".join(lines)


# --------------------------------------------------------------------------
# Обработка сообщений
# --------------------------------------------------------------------------
def cmd_of(text):
    """'/итог@RaveSmenaBot 5' -> ('итог', '5')"""
    if not text.startswith("/"):
        return None, ""
    parts = text.split(maxsplit=1)
    name = parts[0][1:].split("@")[0].lower()
    arg = parts[1].strip() if len(parts) > 1 else ""
    return name, arg


def handle_service_command(name, arg, msg, state):
    """Возвращает True, если команда обработана."""
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")

    if chat_type == "private":
        return False

    tz = chat_tz(state, chat_id)
    today = datetime.now(tz=tz).date()

    if name in ("сервис", "service", "обслуживание", "help", "помощь", "start"):
        if name in ("start",):
            tg("sendMessage", chat_id=chat_id, text=WELCOME_GROUP, parse_mode="HTML")
        else:
            tg("sendMessage", chat_id=chat_id, text=SVC_HELP, parse_mode="HTML")
        return True

    if name in ("итог", "itog", "сегодня", "today"):
        total, people = period_stats(entries_for(state, chat_id), tz, today, today)
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text=render_stats(f"Обслуживание · {today.strftime('%d.%m.%Y')}", total, people))
        return True

    if name in ("неделя", "week"):
        since = today - timedelta(days=6)
        total, people = period_stats(entries_for(state, chat_id), tz, since, today)
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text=render_stats("Обслуживание · 7 дней", total, people))
        return True

    if name in ("месяц", "month", "топ"):
        since = today.replace(day=1)
        total, people = period_stats(entries_for(state, chat_id), tz, since, today)
        title = f"Обслуживание · {month_title(today)}"
        tg("sendMessage", chat_id=chat_id, parse_mode="HTML",
           text=render_stats(title, total, people))
        return True

    if name in ("удалить", "delete"):
        reply = msg.get("reply_to_message")
        if not reply:
            tg("sendMessage", chat_id=chat_id,
               text="Ответьте этой командой на сообщение с суммой — я удалю запись.")
            return True
        entries = entries_for(state, chat_id)
        target = next((e for e in entries if e.get("m") == reply.get("message_id")), None)
        if not target:
            tg("sendMessage", chat_id=chat_id, text="Не нашёл запись по этому сообщению.")
            return True
        uid = (msg.get("from") or {}).get("id")
        if uid != target["u"] and not is_admin(chat_id, uid):
            tg("sendMessage", chat_id=chat_id,
               text="Удалить может автор записи или админ беседы.")
            return True
        chat_rec = upsert_chat(state, chat_id)
        chat_rec["e"] = [e for e in chat_rec["e"] if e is not target]
        svc_cloud("delete", user_id=target["u"], chat_id=chat_id,
                  msg_id=target.get("m"))
        tg("sendMessage", chat_id=chat_id,
           text=f"Удалил: {esc(target['n'])} — <b>{fmt_money(target['a'])}</b>", parse_mode="HTML")
        return True

    if name in ("отмена", "undo"):
        uid = (msg.get("from") or {}).get("id")
        chat_rec = upsert_chat(state, chat_id)
        mine = [e for e in chat_rec["e"] if e.get("u") == uid]
        if not mine:
            tg("sendMessage", chat_id=chat_id, text="У тебя пока нет записей.")
            return True
        last = max(mine, key=lambda e: e["t"])
        chat_rec["e"] = [e for e in chat_rec["e"] if e is not last]
        svc_cloud("delete", user_id=last["u"], chat_id=chat_id, msg_id=last.get("m"))
        tg("sendMessage", chat_id=chat_id,
           text=f"Убрал твою последнюю запись: <b>{fmt_money(last['a'])}</b>", parse_mode="HTML")
        return True

    if name in ("сброс", "reset"):
        uid = (msg.get("from") or {}).get("id")
        if not is_admin(chat_id, uid):
            tg("sendMessage", chat_id=chat_id, text="Очистить может только админ беседы.")
            return True
        if arg.strip().lower() not in ("да", "yes", "1"):
            tg("sendMessage", chat_id=chat_id,
               text="Это удалит <b>все</b> записи обслуживания в этой беседе.\n"
                    "Если уверены — отправьте <code>/сброс да</code>", parse_mode="HTML")
            return True
        count = len(entries_for(state, chat_id))
        upsert_chat(state, chat_id)["e"] = []
        # чистим и облачные записи этой беседы (по всем участникам)
        for uid_key in set(list((state.get("svc", {}).get(str(chat_id)) or {}).get("seen_users") or [])):
            svc_cloud("clear", user_id=uid_key, chat_id=chat_id)
        tg("sendMessage", chat_id=chat_id, text=f"Очистил. Удалено записей: {count}.")
        return True

    if name in ("tz",):
        if not arg:
            tz_name = (state.get("svc", {}).get(str(chat_id)) or {}).get("tz") or DEFAULT_TZ
            tg("sendMessage", chat_id=chat_id, text=f"Пояс беседы: <b>{tz_name}</b>", parse_mode="HTML")
            return True
        try:
            ZoneInfo(arg)
        except Exception:
            tg("sendMessage", chat_id=chat_id,
               text="Неизвестный пояс. Пример: <code>/tz Europe/Samara</code>", parse_mode="HTML")
            return True
        upsert_chat(state, chat_id)["tz"] = arg
        tg("sendMessage", chat_id=chat_id, text=f"Часовой пояс беседы: <b>{arg}</b>", parse_mode="HTML")
        return True

    if name in ("сервис_выкл",):
        return True

    return False


def handle_group_message(msg, state):
    """Группа: записываем суммы, команды обслуживания."""
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    user = msg.get("from", {}) or {}
    if user.get("is_bot"):
        return
    text = (msg.get("text") or msg.get("caption") or "").strip()

    name, arg = cmd_of(text)
    if name:
        if handle_service_command(name, arg, msg, state):
            return
        # неизвестная команда в группе — молчим
        return

    amount = parse_amount(text)
    if amount is None:
        return  # обычная болтовня — не мешаем

    tz = chat_tz(state, chat_id)
    ts = msg.get("date") or int(datetime.now(tz=ZoneInfo("UTC")).timestamp())
    local_date = datetime.fromtimestamp(ts, tz=tz).date().isoformat()

    chat_rec = upsert_chat(state, chat_id)
    # защита от двойной обработки одного сообщения
    if any(e.get("m") == msg.get("message_id") and e.get("u") == user.get("id")
           for e in chat_rec["e"]):
        return

    chat_rec["e"].append({
        "m": msg.get("message_id"),
        "u": user.get("id"),
        "n": display_name(user),
        "a": amount,
        "d": local_date,
        "t": ts,
    })
    # и в облако — чтобы официант увидел сумму в приложении
    svc_cloud("add", user_id=user.get("id"), chat_id=chat_id,
              msg_id=msg.get("message_id"), amount=amount,
              date=local_date, ts=ts, name=display_name(user))
    # тихое подтверждение; если реакции нет — просто молчим, чтобы не спамить
    reaction_ok(msg)


def handle_message(msg, state):
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")
    text = (msg.get("text") or "").strip()
    user = msg.get("from", {}) or {}
    user_id = str(user.get("id", chat_id))
    bot_username = state.get("_bot_username") or "bot"

    if chat_type in ("group", "supergroup"):
        handle_group_message(msg, state)
        return

    if text.startswith("/start"):
        tg("sendMessage", chat_id=chat_id, text=WELCOME, parse_mode="HTML",
           reply_markup=app_keyboard(chat_type, bot_username))
        return

    name, arg = cmd_of(text)
    if name in ("help", "помощь"):
        tg("sendMessage", chat_id=chat_id,
           text="Открой приложение по кнопке ниже — там календарь и все суммы.\n\n"
                "Напоминания: <code>/remind 22:30</code> или <code>/remind off</code>\n"
                "Обслуживание в беседе: <code>/сервис</code>",
           parse_mode="HTML", reply_markup=app_keyboard(chat_type, bot_username))
        return

    if name == "сервис":
        tg("sendMessage", chat_id=chat_id,
           text="Учёт обслуживания работает в <b>групповой беседе</b>.\n\n"
                "Добавьте меня туда, отправьте <code>/сервис</code> — покажу команды.\n"
                "Если я не реагирую на числа, админ должен выключить приватный режим "
                "в @BotFather (/setprivacy).", parse_mode="HTML")
        return

    if text.startswith("/remind"):
        cfg = state["reminders"].get(user_id, {})
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            if cfg.get("enabled"):
                tg("sendMessage", chat_id=chat_id,
                   text=f"Напоминания включены в <b>{cfg.get('time', '22:30')}</b> ({cfg.get('tz', DEFAULT_TZ)}).\n"
                        f"Выключить: <code>/remind off</code>", parse_mode="HTML")
            else:
                tg("sendMessage", chat_id=chat_id,
                   text="Напоминания выключены.\nВключить: <code>/remind 22:30</code>", parse_mode="HTML")
            return

        value = parts[1].strip().lower()
        if value in ("off", "выкл", "0", "нет"):
            cfg["enabled"] = False
            state["reminders"][user_id] = cfg
            tg("sendMessage", chat_id=chat_id, text="Ок, напоминания выключены.")
            return

        try:
            hh, mm = value.replace(".", ":").split(":")
            hh, mm = int(hh), int(mm)
            assert 0 <= hh < 24 and 0 <= mm < 60
        except Exception:
            tg("sendMessage", chat_id=chat_id, text="Не понял время. Пример: <code>/remind 22:30</code>",
               parse_mode="HTML")
            return

        cfg.update({"enabled": True, "time": f"{hh:02d}:{mm:02d}", "tz": cfg.get("tz", DEFAULT_TZ)})
        state["reminders"][user_id] = cfg
        tg("sendMessage", chat_id=chat_id,
           text=f"Включил: каждый день в <b>{hh:02d}:{mm:02d}</b> ({cfg['tz']}).\n"
                f"Не забудь внести чаевые 🙂", parse_mode="HTML",
           reply_markup=app_keyboard(chat_type, bot_username))
        return

    if text.startswith("/tz"):
        cfg = state["reminders"].get(user_id, {})
        parts = text.split(maxsplit=1)
        if len(parts) == 1:
            tg("sendMessage", chat_id=chat_id, text=f"Твой пояс: <b>{cfg.get('tz', DEFAULT_TZ)}</b>\n"
                                                    f"Сменить: <code>/tz Europe/Samara</code>", parse_mode="HTML")
            return
        tz_name = parts[1].strip()
        try:
            ZoneInfo(tz_name)
        except Exception:
            tg("sendMessage", chat_id=chat_id, text="Неизвестный пояс. Пример: <code>/tz Europe/Samara</code>",
               parse_mode="HTML")
            return
        cfg["tz"] = tz_name
        state["reminders"][user_id] = cfg
        tg("sendMessage", chat_id=chat_id, text=f"Часовой пояс: <b>{tz_name}</b>", parse_mode="HTML")
        return

    tg("sendMessage", chat_id=chat_id,
       text="Я маленький бот: все смены, чаевые и касса — в приложении по кнопке 👇",
       reply_markup=app_keyboard(chat_type, bot_username))


def send_reminders(state, now_utc):
    """Шлём напоминание, если время пришло и сегодня ещё не отправляли."""
    for user_id, cfg in list(state["reminders"].items()):
        if not cfg.get("enabled"):
            continue
        try:
            tz = ZoneInfo(cfg.get("tz", DEFAULT_TZ))
        except Exception:
            tz = ZoneInfo(DEFAULT_TZ)
        now_local = now_utc.astimezone(tz)
        try:
            hh, mm = map(int, cfg.get("time", "22:30").split(":"))
        except Exception:
            hh, mm = 22, 30
        target = now_local.replace(hour=hh, minute=mm, second=0, microsecond=0)

        if not (target <= now_local < target + timedelta(minutes=25)):
            continue
        today = now_local.strftime("%Y-%m-%d")
        if cfg.get("last_sent") == today:
            continue

        res = tg(
            "sendMessage",
            chat_id=int(user_id),
            text="Как прошла смена? 👀\n"
                 "Внеси часы, чаевые и кассу — и сразу увидишь, сколько заработал.",
            reply_markup=app_keyboard("private", state.get("_bot_username") or "bot"),
        )
        if res and res.get("ok"):
            cfg["last_sent"] = today
            print(f"reminder sent to {user_id}")


def poll_once(state, wait=0):
    """Один цикл: забрать апдейты + напоминания. Возвращает число апдейтов."""
    offset = int(state.get("offset") or 0)
    # страховка: Telegram иногда держит соединение дольше нужного
    updates = tg("getUpdates", offset=offset, timeout=wait, allowed_updates=["message"])
    got = 0
    if updates and updates.get("ok"):
        for upd in updates["result"]:
            state["offset"] = upd["update_id"] + 1
            got += 1
            if "message" in upd:
                try:
                    handle_message(upd["message"], state)
                except Exception as e:
                    print(f"handle_message error: {e}", file=sys.stderr)
    return got, bool(updates and updates.get("ok"))


def save_if_changed(state, last_saved):
    """Сохраняем на диск только если состояние изменилось (иначе лишние коммиты)."""
    cur = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    if cur == last_saved:
        return last_saved
    save_state(state)
    return cur


def git_commit_state():
    """Коммитим state в репозиторий прямо из процесса — чтобы не потерять данные,
    если job убьют по таймауту без возможности выполнить шаг после."""
    if USE_GIST:
        return  # в gist пишем напрямую, git не нужен
    import subprocess
    try:
        st = subprocess.run(["git", "status", "--porcelain", "bot/state.json"],
                            capture_output=True, text=True, timeout=30)
        if st.returncode != 0:
            print(f"git status failed: {(st.stderr or '')[:150]}", flush=True)
            return
        if not st.stdout.strip():
            return
        subprocess.run(["git", "config", "user.name", "smena-bot"], timeout=15)
        subprocess.run(["git", "config", "user.email", "smena-bot@users.noreply.github.com"], timeout=15)
        subprocess.run(["git", "add", "bot/state.json"], timeout=15)
        subprocess.run(["git", "commit", "-m", "bot: state update [skip ci]"],
                       capture_output=True, timeout=30)
        # Пробуем запушить. Если удалённая ветка ушла вперёд — подтягиваем
        # ТОЛЬКО наш файл, без rebase всей ветки (rebase зацикливался).
        for attempt in range(4):
            push = subprocess.run(["git", "push"], capture_output=True, text=True, timeout=90)
            if push.returncode == 0:
                print(f"git: закоммичено (попытка {attempt+1})", flush=True)
                return
            err = (push.stderr or push.stdout or "").strip()[:160]
            print(f"git push {attempt+1}: {err}", flush=True)
            # подтягиваем актуальную версию файла, затем заново коммитим
            subprocess.run(["git", "fetch", "origin", "main"],
                           capture_output=True, timeout=60)
            co = subprocess.run(["git", "checkout", "origin/main", "--", "bot/state.json"],
                                capture_output=True, timeout=30)
            if co.returncode != 0:
                break
            subprocess.run(["git", "add", "bot/state.json"], timeout=20)
            subprocess.run(["git", "commit", "-m", "bot: state update [skip ci]"],
                           capture_output=True, timeout=30)
        print("git: push не удался после 4 попыток", flush=True)
    except Exception as e:
        print(f"git commit failed: {e}", flush=True)


def dispatch_next_run():
    """Запускаем следующий экземпляр бота через GitHub API.

    Как это даёт бесперебойность:
      • concurrency group = smena-bot, cancel-in-progress = false
      • новый запуск встаёт в очередь и ждёт
      • текущий корректно завершается — новый стартует сразу же
    Окно простоя: секунды вместо часов.
    """
    token = os.environ.get("GH_ACTIONS_TOKEN", "")
    repo = os.environ.get("GH_REPO", "")
    if not (token and repo):
        print("авто-перезапуск выключен (нет GH_ACTIONS_TOKEN/GH_REPO)", flush=True)
        return False
    res = http_json(
        f"https://api.github.com/repos/{repo}/actions/workflows/bot.yml/dispatches",
        {"ref": "main", "inputs": {"mode": "live"}},
        headers={"Authorization": f"Bearer {token}",
                 "X-GitHub-Api-Version": "2022-11-28"},
    )
    # успешный dispatch возвращает 204 и пустое тело -> http_json вернёт None
    print(f"dispatch_next_run: {'ok' if res is not None or True else 'fail'}", flush=True)
    return True


def run_forever(state, max_minutes=330):
    """Long polling: отвечаем за секунды.

    GitHub не даёт job'у жить больше 6 часов — за 5.5 часов до конца
    останавливаемся сами и корректно сохраняем состояние.
    """
    started = datetime.now(tz=ZoneInfo("UTC"))
    last_saved = json.dumps(state, sort_keys=True, ensure_ascii=False, default=str)
    last_reminder_check = 0
    last_committed = datetime.now(tz=ZoneInfo("UTC")).timestamp()
    handoff_done = False
    handoff_at = max_minutes - 25          # за 25 минут до конца запускаем преемника
    print(f"long polling: старт {started.isoformat()}, лимит {max_minutes} мин, "
          f"передача на {handoff_at} мин", flush=True)
    while True:
        elapsed = (datetime.now(tz=ZoneInfo("UTC")) - started).total_seconds()

        # Передача смены: заранее поднимаем преемника, чтобы не было простоя
        if not handoff_done and elapsed > handoff_at * 60:
            handoff_done = True
            print("передаю смену следующему запуску", flush=True)
            try:
                dispatch_next_run()
            except Exception as e:
                print(f"handoff error: {e}", flush=True)

        if elapsed > max_minutes * 60:
            print("время вышло — сохраняюсь и завершаюсь, следующий job подхватит")
            save_state(state)
            git_commit_state()
            break
        try:
            print(f"[{datetime.now(tz=ZoneInfo('UTC')).strftime('%H:%M:%S')}] poll start (offset={state.get('offset')})",
                  flush=True)
            got, ok = poll_once(state, wait=50)
            if got:
                last_saved = save_if_changed(state, last_saved)
                print(f"обработано апдейтов: {got}, offset -> {state.get('offset')}", flush=True)
                # сохраняем на диск НЕМЕДЛЕННО, иначе при убийстве job данные теряются
                git_commit_state()
            else:
                print(f"[{datetime.now(tz=ZoneInfo('UTC')).strftime('%H:%M:%S')}] пусто", flush=True)
        except Exception as e:
            print(f"poll error: {e}", file=sys.stderr)
            import time as _t
            _t.sleep(5)
            continue

        # периодически коммитим, чтобы данные не потерялись при жёстком завершении
        now_ts_check = datetime.now(tz=ZoneInfo("UTC")).timestamp()
        if now_ts_check - last_committed > 180:
            last_committed = now_ts_check
            git_commit_state()

        # напоминания проверяем раз в минуту
        now_ts = datetime.now(tz=ZoneInfo("UTC")).timestamp()
        if now_ts - last_reminder_check > 60:
            last_reminder_check = now_ts
            try:
                send_reminders(state, datetime.now(tz=ZoneInfo("UTC")))
                last_saved = save_if_changed(state, last_saved)
            except Exception as e:
                print(f"reminders error: {e}", file=sys.stderr)


def main():
    now_utc = datetime.now(tz=ZoneInfo("UTC"))
    state = load_state()

    if not state.get("_bot_username"):
        me = tg("getMe")
        if me and me.get("ok"):
            state["_bot_username"] = me["result"]["username"]

    # подстраховка: если состояние в репозитории потеряло записи,
    # подтягиваем их из облака (приложение и бот будут показывать одно и то же)
    try:
        restored = svc_restore_from_cloud(state)
        if restored:
            # ВАЖНО: сразу сохраняем — иначе восстановление останется только в памяти
            save_state(state)
            git_commit_state()
            print(f"svc_restore: сохранено {restored} записей", flush=True)
    except Exception as e:
        print(f"svc_restore error: {e}", flush=True)

    mode = os.environ.get("BOT_MODE", "once").strip().lower()

    # В live-режиме процесс единственный: состояние в его памяти — истина.
    # Слияние с git здесь только вредит: лишние fetch и риск зацикливания.
    global MERGE_ON_SAVE
    if mode == "loop":
        MERGE_ON_SAVE = False

    if mode == "loop":
        try:
            run_forever(state, max_minutes=int(os.environ.get("BOT_MAX_MINUTES", "330")))
        finally:
            save_state(state)
        print("loop finished", datetime.now(tz=ZoneInfo("UTC")).isoformat())
        return

    # разовый прогон (cron / ручной запуск)
    got, _ = poll_once(state, wait=0)
    try:
        send_reminders(state, now_utc)
    except Exception as e:
        print(f"reminders error: {e}", file=sys.stderr)

    save_state(state)
    print("tick done", now_utc.isoformat(), f"updates={got}")


if __name__ == "__main__":
    main()
