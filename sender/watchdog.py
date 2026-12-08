#!/usr/bin/env python3
"""
«Ранкова мотивація» — сторож розсилки.

Запускається щогодини (morning-watchdog.timer) і перевіряє, чи сповіщення
взагалі мають шанс дійти. Якщо ні — пише листа, бо push у цей момент
якраз і не працює.

Що вважається проблемою:
  1. no_subs  — у push_subscriptions немає жодного рядка
                (Chrome стер сховище сайту або підписка померла з 410).
  2. unread   — підписка є, але N добірок поспіль не позначені «Прочитано»
                (push надсилається, проте на телефоні його не видно).
  3. stale    — нових добірок давно немає (розсилка на ВМ не запускається).
  4. db       — база не відповідає двічі поспіль (наприклад, проєкт
                Supabase призупинено).

Лист надсилається один раз, коли проблема зʼявилась, і повторюється раз
на добу, поки вона триває. Коли все відновилось — приходить короткий лист
«знову працює».

Запуск:
  python watchdog.py            # перевірка; лист лише якщо є що сказати
  python watchdog.py --status   # показати стан, нічого не надсилати й не запамʼятовувати
  python watchdog.py --test     # надіслати тестовий лист (перевірка SMTP)

Змінні середовища (той самий .env, що й у send_morning.py):
  SUPABASE_URL, SUPABASE_SERVICE_KEY        — вже є
  ALERT_SMTP_USER, ALERT_SMTP_PASSWORD      — нові, обовʼязкові
  ALERT_EMAIL_TO                            — куди писати (типово = ALERT_SMTP_USER)
  ALERT_SMTP_HOST, ALERT_SMTP_PORT          — типово smtp.gmail.com:465
  WATCHDOG_UNREAD_SLOTS                     — скільки непрочитаних поспіль = тривога (типово 2)
  WATCHDOG_GRACE_HOURS                      — скільки годин дати на прочитання (типово 4)
"""

import argparse
import json
import os
import re
import smtplib
import ssl
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import formataddr
from pathlib import Path
from zoneinfo import ZoneInfo

import requests

TZ = ZoneInfo("Europe/Warsaw")
APP_URL = "https://yozh150991.github.io/morning-motivation/"
STATE_FILE = Path(__file__).resolve().with_name(".watchdog_state.json")

STALE_HOURS = 26        # добірок немає довше — розсилка не запускається
REPEAT_HOURS = 24       # як часто нагадувати, поки проблема триває
DB_FAILS_TO_ALERT = 2   # один збій мережі — ще не привід для листа


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"Помилка: не задано змінну середовища {name} (див. .env.example)")
    return value


def env_number(name, default):
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return float(raw)
    except ValueError:
        sys.exit(f"Помилка: {name} має бути числом, а не «{raw}»")


# ── Час ─────────────────────────────────────────────────────

def parse_ts(value):
    """ISO-час із Postgres → datetime з часовим поясом.

    Postgres віддає 1–6 цифр після крапки, а Python до 3.11 розуміє лише 3 або 6,
    тому дробову частину вирівнюємо вручну.
    """
    if not value:
        return None
    text = value.strip().replace(" ", "T").replace("Z", "+00:00")
    m = re.match(r"^(.*?)(?:\.(\d+))?([+-]\d{2}:?\d{2}|[+-]\d{2})?$", text)
    base, frac, tz = m.group(1), m.group(2) or "", m.group(3) or "+00:00"
    if len(tz) == 3:
        tz += ":00"
    elif ":" not in tz:
        tz = tz[:3] + ":" + tz[3:]
    frac = (frac + "000000")[:6]
    return datetime.fromisoformat(f"{base}.{frac}{tz}")


def fmt(dt):
    return dt.astimezone(TZ).strftime("%d.%m %H:%M")


# ── Supabase ────────────────────────────────────────────────

def fetch(path, params):
    key = env("SUPABASE_SERVICE_KEY")
    resp = requests.get(
        f"{env('SUPABASE_URL').rstrip('/')}/rest/v1/{path}",
        headers={"apikey": key, "Authorization": f"Bearer {key}"},
        params=params,
        timeout=30,
    )
    if not resp.ok:
        raise RuntimeError(f"Supabase GET {path} → {resp.status_code}: {resp.text[:200]}")
    return resp.json()


# ── Перевірка ───────────────────────────────────────────────

def check(now):
    """Повертає (problems, summary): problems — список (код, текст для листа)."""
    unread_limit = int(env_number("WATCHDOG_UNREAD_SLOTS", 2))
    grace = timedelta(hours=env_number("WATCHDOG_GRACE_HOURS", 4))

    subs = fetch("push_subscriptions", {"select": "created_at,last_seen_at"})
    rows = fetch(
        "daily_selections",
        {"select": "day,slot,created_at,read_at", "order": "created_at.desc", "limit": "60"},
    )
    for r in rows:
        r["created"] = parse_ts(r["created_at"])

    problems = []
    summary = [f"Підписаних пристроїв: {len(subs)}"]

    # 3. Розсилка взагалі запускається?
    if rows:
        newest = rows[0]["created"]
        age_h = (now - newest).total_seconds() / 3600
        summary.append(f"Остання добірка створена: {fmt(newest)} ({age_h:.0f} год тому)")
        if age_h > STALE_HOURS:
            problems.append((
                "stale",
                f"Остання добірка створена {fmt(newest)} — це {age_h:.0f} год тому. "
                "Схоже, розсилка на ВМ не запускається.\n"
                "Перевір на ВМ:\n"
                "  systemctl list-timers 'morning-*'\n"
                "  journalctl -u morning-push.service -n 30",
            ))

    last_read = next((parse_ts(r["read_at"]) for r in rows if r.get("read_at")), None)
    summary.append(f"Останнє «Прочитано»: {fmt(last_read) if last_read else 'немає'}")

    # 1. Є куди слати?
    if not subs:
        problems.append((
            "no_subs",
            "У базі немає жодної підписки — слати сповіщення нікуди.\n"
            f"Відкрий застосунок: {APP_URL}\n"
            "Підписка відновиться сама. Якщо попросить PIN — Chrome стер сховище сайту.",
        ))
        return problems, summary

    # 2. Підписка є — а чи читаються добірки?
    # Рахуємо лише ті, що надіслані вже після появи підписки (старіші нікуди
    # не йшли) і яким дали час на прочитання.
    sub_since = min(parse_ts(s["created_at"]) for s in subs)
    matured = [r for r in rows if sub_since <= r["created"] <= now - grace]
    streak = 0
    for r in matured:
        if r.get("read_at"):
            break
        streak += 1
    summary.append(f"Непрочитаних поспіль (з моменту підписки): {streak}")
    if streak >= unread_limit:
        problems.append((
            "unread",
            f"Підписка є, але {streak} добірок поспіль не позначені «Прочитано» "
            f"(найстаріша — {fmt(matured[streak - 1]['created'])}).\n"
            "Якщо сповіщення справді не приходили:\n"
            f"  • відкрий застосунок ({APP_URL}) → Налаштування → «Тестове сповіщення»;\n"
            "  • перевір дозвіл сповіщень для сайту в Chrome і що Chrome не «спить».\n"
            "Якщо приходили, а ти просто не натискав «Прочитано» — нічого робити не треба.",
        ))

    return problems, summary


# ── Стан між запусками ──────────────────────────────────────

def load_state():
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_state(state):
    STATE_FILE.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")


# ── Пошта ───────────────────────────────────────────────────

def send_email(subject, body):
    host = os.environ.get("ALERT_SMTP_HOST", "").strip() or "smtp.gmail.com"
    port = int(env_number("ALERT_SMTP_PORT", 465))
    user = env("ALERT_SMTP_USER")
    # Google показує пароль застосунку з пробілами — приймаємо в будь-якому вигляді
    password = env("ALERT_SMTP_PASSWORD").replace(" ", "")
    to = os.environ.get("ALERT_EMAIL_TO", "").strip() or user

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = formataddr(("Ранкова мотивація", user))
    msg["To"] = to
    msg.set_content(body)

    context = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(host, port, context=context, timeout=30) as smtp:
            smtp.login(user, password)
            smtp.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as smtp:
            smtp.starttls(context=context)
            smtp.login(user, password)
            smtp.send_message(msg)
    print(f"Лист надіслано на {to}: {subject}")


# ── Запуск ──────────────────────────────────────────────────

def main():
    parser = argparse.ArgumentParser(description="Сторож розсилки «Ранкова мотивація»")
    parser.add_argument("--status", action="store_true",
                        help="показати стан, нічого не надсилати й не запамʼятовувати")
    parser.add_argument("--test", action="store_true",
                        help="надіслати тестовий лист")
    args = parser.parse_args()

    if args.test:
        send_email(
            "Ранкова мотивація: тестовий лист",
            "Сторож налаштовано. Сюди прийде лист, якщо сповіщення перестануть доходити.",
        )
        return

    now = datetime.now(timezone.utc)
    state = {} if args.status else load_state()

    try:
        problems, summary = check(now)
        state["db_fails"] = 0
    except (requests.RequestException, RuntimeError, KeyError, ValueError) as e:
        fails = int(state.get("db_fails", 0)) + 1
        state["db_fails"] = fails
        e = str(e)[:300]
        summary = [f"База не відповідає (спроба {fails}): {e}"]
        problems = []
        if fails >= DB_FAILS_TO_ALERT or args.status:
            problems.append((
                "db",
                f"Не вдається прочитати базу Supabase: {e}\n"
                "Можливо, проєкт призупинено — перевір на supabase.com/dashboard.",
            ))
        elif state.get("active"):
            # Разовий збій під час уже відомої проблеми — нічого не змінюємо
            save_state(state)
            print("\n".join(summary))
            return

    print(f"Перевірка {fmt(now)} (Варшава)")
    print("\n".join(summary))
    codes = sorted(code for code, _ in problems)
    print("Проблеми: " + (", ".join(codes) if codes else "немає"))

    if args.status:
        for _, text in problems:
            print("\n" + text)
        return

    previous = state.get("active") or []
    last_alert = parse_ts(state.get("last_alert"))

    if problems:
        is_new = not set(codes) <= set(previous)
        is_due = last_alert is None or now - last_alert >= timedelta(hours=REPEAT_HOURS)
        if is_new or is_due:
            body = "\n\n".join(text for _, text in problems)
            body += "\n\n— — —\n" + "\n".join(summary)
            if not is_new:
                body += "\n\n(Нагадування: проблема триває.)"
            send_email("Ранкова мотивація: сповіщення не доходять", body)
            state["last_alert"] = now.isoformat()
        state["active"] = codes
    elif previous:
        send_email(
            "Ранкова мотивація: знову працює",
            "Проблему усунено.\n\n" + "\n".join(summary),
        )
        state["active"] = []
        state["last_alert"] = None

    save_state(state)


if __name__ == "__main__":
    main()
