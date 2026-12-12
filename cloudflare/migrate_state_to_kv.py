#!/usr/bin/env python3
"""
Миграция состояния Python-бота (bot/state.json) в KV нового Worker-бота.

Что переносим:
  state.svc.-1004370543784.e   ->  svc:chat:-1004370543784  = {tz, e:[...]}
  state.reminders              ->  bot:reminders

Что НЕ трогаем:
  svc:<uid>   — суммы для приложения, уже в KV, формат совпадает
  user:<uid>  — смены приложения, вообще не наш домен

Идемпотентно: можно запускать сколько угодно раз, результат один и тот же.
"""
import json
import os
import sys
import urllib.parse
import urllib.request

CF_TOKEN = os.environ["CF_TOKEN"]
CF_ACC = os.environ["CF_ACC"]
KV = os.environ["KV_ID"]

STATE_FILE = sys.argv[1] if len(sys.argv) > 1 else "/tmp/state_decrypted.json"
BASE = f"https://api.cloudflare.com/client/v4/accounts/{CF_ACC}/storage/kv/namespaces/{KV}"


def kv_get(key):
    url = f"{BASE}/values/{urllib.parse.quote(key, safe='')}"
    req = urllib.request.Request(url, headers={
        "Authorization": f"Bearer {CF_TOKEN}",
        "User-Agent": "smena-migrate/1.0",
    })
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            return r.read().decode() or None
    except urllib.error.HTTPError as e:
        if e.code == 404:
            return None
        raise


def kv_put(key, value):
    url = f"{BASE}/values/{urllib.parse.quote(key, safe='')}"
    req = urllib.request.Request(
        url, data=value.encode(), method="PUT",
        headers={
            "Authorization": f"Bearer {CF_TOKEN}",
            "User-Agent": "smena-migrate/1.0",
            "Content-Type": "text/plain",
        },
    )
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode())


def main():
    state = json.load(open(STATE_FILE))
    svc = state.get("svc") or {}
    print(f"бесед в state: {len(svc)}")

    total_out = 0.0
    count_out = 0

    for chat_id, rec in svc.items():
        entries = []
        for e in rec.get("e") or []:
            entries.append({
                "m": e.get("m"),
                "u": e.get("u"),
                "n": e.get("n") or "",
                "a": e.get("a"),
                "d": e.get("d") or "",
                "t": e.get("t") or 0,
                "c": int(chat_id),
            })
        key = f"svc:chat:{chat_id}"
        existing = kv_get(key)
        if existing:
            old = json.loads(existing)
            old_map = {(x.get("u"), x.get("m")): x for x in old.get("e", [])}
            for e in entries:
                old_map.setdefault((e["u"], e["m"]), e)  # не перетираем, только досыпаем
            merged = sorted(old_map.values(), key=lambda x: x.get("t") or 0)
            payload = {"tz": old.get("tz") or rec.get("tz"), "e": merged}
            action = f"объединено (было {len(old.get('e', []))})"
        else:
            payload = {"tz": rec.get("tz"), "e": entries}
            action = "создано"

        kv_put(key, json.dumps(payload, ensure_ascii=False))
        s = sum(x["a"] for x in payload["e"] if x.get("a") is not None)
        print(f"  {key}: {action} -> {len(payload['e'])} записей, {s:.2f} ₽")
        total_out += s
        count_out += len(payload["e"])

    rem = state.get("reminders") or {}
    if rem:
        kv_put("bot:reminders", json.dumps(rem, ensure_ascii=False))
        print(f"  bot:reminders -> {len(rem)} шт: {list(rem.keys())}")

    print(f"\nИТОГО перенесено: {count_out} записей на {total_out:.2f} ₽")
    print(f"КОНТРОЛЬ: должно быть 10 записей и 11012.60 ₽")


if __name__ == "__main__":
    main()
