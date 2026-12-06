"""
Смена — бот для GitHub Actions (0 ₽/мес, без сервера и без карты).

Как это работает
----------------
GitHub Actions запускает этот скрипт каждые 5 минут (cron в workflow):
  1. забирает новые сообщения бота (getUpdates);
  2. отвечает на /start, /help, /remind, /tz;
  3. раз в сутки в заданное время шлёт напоминание «внеси смену».

Настройки напоминаний хранятся в приватном Gist вашего GitHub-аккаунта
(файл state.json). Сервер не нужен вообще.

Переменные окружения (задаются в GitHub Secrets / workflow):
  BOT_TOKEN        — токен от @BotFather
  WEBAPP_URL       — https-адрес Mini App (GitHub Pages)
  DEFAULT_TZ       — часовой пояс по умолчанию (Europe/Samara)

Хранилище состояния — один из двух режимов:
  A) «Просто» (по умолчанию): файл bot/state.json в этом же репозитории,
     workflow сам коммитит его после каждого запуска. Ничего настраивать не надо.
  B) «Приватно»: если заданы GH_PAT и REMINDER_GIST_ID — состояние хранится
     в приватном Gist, а не в публичном репозитории.

Зависимостей нет — только стандартная библиотека Python.
"""

import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

BOT_TOKEN = os.environ["BOT_TOKEN"]
WEBAPP_URL = os.environ.get("WEBAPP_URL", "https://example.com/")
GH_PAT = os.environ.get("GH_PAT", "")
GIST_ID = os.environ.get("REMINDER_GIST_ID", "")
DEFAULT_TZ = os.environ.get("DEFAULT_TZ", "Europe/Samara")
USE_GIST = bool(GH_PAT and GIST_ID)
STATE_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")

TG = f"https://api.telegram.org/bot{BOT_TOKEN}"
STATE_FILE = "state.json"


# --------------------------------------------------------------------------
# HTTP helpers
# --------------------------------------------------------------------------
def http_json(url, payload=None, method=None, headers=None):
    data = None
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    if payload is not None:
        data = json.dumps(payload).encode()
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method or ("POST" if data else "GET"))
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            return json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        body = e.read().decode(errors="replace")
        print(f"HTTP {e.code} {url}: {body[:400]}", file=sys.stderr)
        return None


def tg(method, **params):
    return http_json(f"{TG}/{method}", params)


# --------------------------------------------------------------------------
# State (Gist)
# --------------------------------------------------------------------------
def load_state():
    if USE_GIST:
        res = http_json(
            f"https://api.github.com/gists/{GIST_ID}",
            headers={"Authorization": f"Bearer {GH_PAT}", "X-GitHub-Api-Version": "2022-11-28"},
        )
        if not res or "files" not in res:
            return {"reminders": {}, "offset": 0}
        content = (res["files"].get(STATE_FILE) or {}).get("content") or "{}"
    else:
        try:
            with open(STATE_PATH, encoding="utf-8") as f:
                content = f.read()
        except FileNotFoundError:
            content = "{}"
    try:
        st = json.loads(content)
    except json.JSONDecodeError:
        st = {}
    st.setdefault("reminders", {})
    st.setdefault("offset", 0)
    return st


def save_state(state):
    content = json.dumps(state, ensure_ascii=False, indent=1)
    if USE_GIST:
        res = http_json(
            f"https://api.github.com/gists/{GIST_ID}",
            payload={"files": {STATE_FILE: {"content": content}}},
            method="PATCH",
            headers={"Authorization": f"Bearer {GH_PAT}", "X-GitHub-Api-Version": "2022-11-28"},
        )
        if not res:
            print("Не удалось сохранить state в gist", file=sys.stderr)
    else:
        with open(STATE_PATH, "w", encoding="utf-8") as f:
            f.write(content)


# --------------------------------------------------------------------------
# Keyboards
# --------------------------------------------------------------------------
def app_keyboard(chat_type, bot_username):
    if chat_type == "private":
        btn = {"text": "📅 Открыть Смена", "web_app": {"url": WEBAPP_URL}}
    else:
        btn = {"text": "📅 Открыть Смена", "url": f"https://t.me/{bot_username}?startapp"}
    return {"inline_keyboard": [[btn]]}


WELCOME = (
    "<b>Смена</b> — твой календарь заработка.\n\n"
    "• Ставь смены: часы × ставка\n"
    "• Добавляй чаевые и доп. заработок\n"
    "• Вноси кассу — она считается отдельно от дохода\n"
    "• Смотри итоги за смену и месяц\n\n"
    "Данные хранятся в Telegram: открывай с любого устройства.\n\n"
    "/remind 22:30 — напоминание внести смену\n"
    "/remind off — выключить\n"
    "/tz Europe/Samara — часовой пояс"
)


def handle_message(msg, state):
    chat = msg.get("chat", {})
    chat_id = chat.get("id")
    chat_type = chat.get("type", "private")
    text = (msg.get("text") or "").strip()
    user = msg.get("from", {}) or {}
    user_id = str(user.get("id", chat_id))
    username = (user.get("username") or "").lower()

    # бот знает свой username из getMe (кладём при старте)
    bot_username = state.get("_bot_username") or "RaveSmenaBot"

    if text.startswith("/start"):
        tg("sendMessage", chat_id=chat_id, text=WELCOME, parse_mode="HTML",
           reply_markup=app_keyboard(chat_type, bot_username))
        return

    if text.startswith("/help"):
        tg("sendMessage", chat_id=chat_id,
           text="Открой приложение по кнопке ниже — там календарь и все суммы.\n\n"
                "Напоминания: <code>/remind 22:30</code> или <code>/remind off</code>",
           parse_mode="HTML", reply_markup=app_keyboard(chat_type, bot_username))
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
            cfg.pop("enabled", None)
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

    # любой другой текст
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

        # окно 25 минут: GitHub cron иногда запаздывает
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


def main():
    now_utc = datetime.now(tz=ZoneInfo("UTC"))
    state = load_state()

    # username бота нужен для ссылок в группах
    if not state.get("_bot_username"):
        me = tg("getMe")
        if me and me.get("ok"):
            state["_bot_username"] = me["result"]["username"]

    # 1) входящие сообщения
    offset = int(state.get("offset") or 0)
    updates = tg("getUpdates", offset=offset, timeout=0, allowed_updates=["message"])
    if updates and updates.get("ok"):
        for upd in updates["result"]:
            state["offset"] = upd["update_id"] + 1
            if "message" in upd:
                try:
                    handle_message(upd["message"], state)
                except Exception as e:
                    print(f"handle_message error: {e}", file=sys.stderr)

    # 2) напоминания
    try:
        send_reminders(state, now_utc)
    except Exception as e:
        print(f"reminders error: {e}", file=sys.stderr)

    save_state(state)
    print("tick done", now_utc.isoformat())


if __name__ == "__main__":
    main()
