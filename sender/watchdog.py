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
«знову працює» з ймовірною причиною.

До кожного листа додається звіт із журналу пристрою (device_events, пише
застосунок): останній відомий стан, скільки разів за 30 днів стирали
сховище, свіжі події. Причину стирання видно лише після наступного
відкриття застосунку — тому вона зʼявляється саме в листі «знову працює».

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


# ── Журнал пристрою (device_events, пише застосунок) ────────

EVENT_LABEL = {
    "storage_reset": "Сховище стерто — PIN запитано знову",
    "resubscribed": "Підписки не було — застосунок створив нову",
    "resubscribe_failed": "Застосунок не зміг відновити підписку",
    "sw_resubscribed": "Браузер замінив підписку — оновлено",
    "sw_resubscribe_failed": "Браузер замінив підписку — оновити не вдалося",
    "state": "Стан пристрою",
}

MODE_LABEL = {
    "standalone": "встановлений застосунок",
    "fullscreen": "встановлений застосунок",
    "minimal-ui": "встановлений застосунок",
    "browser": "вкладка браузера",
}


def fetch_events(limit=40):
    """Останні події пристрою або None, якщо журнал недоступний.

    Журнал допоміжний: його відсутність не робить базу «недоступною»."""
    try:
        rows = fetch(
            "device_events",
            {"select": "created_at,kind,details", "order": "created_at.desc", "limit": str(limit)},
        )
        for r in rows:
            r["created"] = parse_ts(r["created_at"])
        return rows
    except Exception:
        return None


def describe_details(d):
    parts = []
    if d.get("browser"):
        parts.append(d["browser"])
    if d.get("displayMode"):
        parts.append(MODE_LABEL.get(d["displayMode"], d["displayMode"]))
    if d.get("persisted") is True:
        parts.append("сховище постійне")
    elif d.get("persisted") is False:
        parts.append("сховище НЕ постійне")
    if d.get("permission") and d["permission"] != "granted":
        parts.append(f"дозвіл сповіщень: {d['permission']}")
    if d.get("subscribed") is True:
        parts.append("підписка є")
    elif d.get("subscribed") is False:
        parts.append("підписки немає")
    if d.get("error"):
        parts.append(f"помилка: {d['error']}")
    return " · ".join(parts)


def describe_event(e):
    label = EVENT_LABEL.get(e["kind"], e["kind"])
    details = describe_details(e.get("details") or {})
    return f"{fmt(e['created'])} — {label}" + (f" ({details})" if details else "")


def likely_cause(events):
    """Пояснення за подіями з початку проблеми (найновіші — першими)."""
    kinds = {e["kind"] for e in events}
    if "storage_reset" in kinds:
        reset = next(e for e in events if e["kind"] == "storage_reset")
        d = reset.get("details") or {}
        text = "Chrome стер дані сайту — разом із ними зникла підписка."
        if d.get("persisted") is False:
            text += " Сховище не було постійним — у застосунку: Налаштування → Діагностика → «Попросити постійне сховище»."
        if d.get("browser") and not d["browser"].startswith("Chrome"):
            text += f" Увага: застосунок відкрито в іншому браузері ({d['browser']}) — у нього окреме сховище."
        return text
    if "sw_resubscribe_failed" in kinds or "resubscribe_failed" in kinds:
        return "Браузер відкликав підписку, а автоматично оновити її не вдалося."
    if "resubscribed" in kinds:
        return "Підписка зникла, хоча дані сайту цілі — браузер відкликав її сам."
    return None


def device_report(events, now, since=None):
    """Рядки для листа: останній відомий стан, частота стирань, свіжі події."""
    if events is None:
        return ["Журнал пристрою недоступний."]
    lines = []
    last_state = next((e for e in events if e["kind"] == "state"), None)
    if last_state:
        lines.append(
            f"Останній відомий стан пристрою ({fmt(last_state['created'])}): "
            f"{describe_details(last_state.get('details') or {})}"
        )
    resets = [e for e in events if e["kind"] == "storage_reset" and e["created"] >= now - timedelta(days=30)]
    line = f"Стирань сховища за 30 днів: {len(resets)}"
    if resets:
        line += f" (останнє {fmt(resets[0]['created'])})"
    lines.append(line)

    window_start = since or now - timedelta(days=7)
    recent = [e for e in events if e["created"] >= window_start and e["kind"] != "state"][:8]
    if recent:
        lines.append("Події пристрою " + ("з початку проблеми:" if since else "за тиждень:"))
        lines += [f"  • {describe_event(e)}" for e in recent]
    return lines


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
        print("\n" + "\n".join(device_report(fetch_events(), now)))
        return

    previous = state.get("active") or []
    last_alert = parse_ts(state.get("last_alert"))
    since = parse_ts(state.get("since"))

    if problems:
        if not previous or since is None:
            since = now
            state["since"] = now.isoformat()
        is_new = not set(codes) <= set(previous)
        is_due = last_alert is None or now - last_alert >= timedelta(hours=REPEAT_HOURS)
        if is_new or is_due:
            body = "\n\n".join(text for _, text in problems)
            body += "\n\n— — —\n" + "\n".join(summary)
            body += "\n\n" + "\n".join(device_report(fetch_events(), now))
            if not is_new:
                body += f"\n\n(Нагадування: проблема триває з {fmt(since)}.)"
            send_email("Ранкова мотивація: сповіщення не доходять", body)
            state["last_alert"] = now.isoformat()
        state["active"] = codes
    elif previous:
        events = fetch_events()
        body = "Проблему усунено."
        if since:
            body += f" Тривала з {fmt(since)} до {fmt(now)}."
            cause = likely_cause([e for e in events or [] if e["created"] >= since])
            if cause:
                body += f"\n\nЙмовірна причина: {cause}"
        body += "\n\n" + "\n".join(summary)
        body += "\n\n" + "\n".join(device_report(events, now, since))
        send_email("Ранкова мотивація: знову працює", body)
        state["active"] = []
        state["last_alert"] = None
        state["since"] = None

    save_state(state)


if __name__ == "__main__":
    main()
