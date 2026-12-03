#!/usr/bin/env python3
"""
Мониторинг мест на CEnT-S (формат CENT@HOME) на testcisia.it
и автопубликация поста в Telegram-канал t.me/cents_home.

Запуск:
  python cents_monitor.py                 — одна проверка (для cron / GitHub Actions)
  python cents_monitor.py --loop          — бесконечный цикл, проверка каждую минуту
  python cents_monitor.py --repeat 5      — 5 проверок подряд с паузой 1 минута (для GitHub Actions)
  python cents_monitor.py --test FILE     — проверка на локальном HTML-файле (без отправки)
  python cents_monitor.py --test FILE --send — то же, но с отправкой поста в канал

Переменные окружения:
  TG_BOT_TOKEN   — токен бота от @BotFather (бот должен быть админом канала)
  TG_CHANNEL     — канал, по умолчанию @cents_home
"""
import html
import json
import os
import re
import sys
import time
import urllib.request
import urllib.parse

URL = "https://testcisia.it/calendario.php?tolc=cents&l=gb&lingua=inglese"
CHANNEL = os.environ.get("TG_CHANNEL", "@cents_home")
TOKEN = os.environ.get("TG_BOT_TOKEN", "")
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
INTERVAL_SEC = 60  # проверка каждую минуту


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def _clean(cell: str) -> str:
    cell = re.sub(r"<[^>]+>", " ", cell)
    return re.sub(r"\s+", " ", html.unescape(cell)).strip()


def parse_rows(page: str):
    """Возвращает список строк таблицы как словарей по заголовкам колонок."""
    rows = []
    headers = None
    for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", page, flags=re.S | re.I):
        ths = re.findall(r"<th[^>]*>(.*?)</th>", tr, flags=re.S | re.I)
        if ths:
            headers = [_clean(h).upper() for h in ths]
            continue
        tds = [_clean(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)]
        if not tds:
            continue
        if headers is None and any(t.upper() == "FORMAT" for t in tds):
            headers = [t.upper() for t in tds]  # заголовок оформлен через <td>
            continue
        if headers and len(tds) == len(headers):
            rows.append(dict(zip(headers, tds)))
    return rows


def col(row, *names):
    for key, val in row.items():
        if any(n in key for n in names):
            return val
    return ""


def available_home(rows):
    """Сессии CENT@HOME, где в колонке SEATS есть число > 0."""
    out = []
    for r in rows:
        if "CENT@HOME" not in col(r, "FORMAT").upper():
            continue
        m = re.search(r"\d+", col(r, "SEATS", "POSTI"))
        seats = int(m.group()) if m else 0
        if seats > 0:
            out.append({
                "university": col(r, "UNIVERSITY", "ATENEO"),
                "city": col(r, "CITY", "CITT"),
                "deadline": col(r, "DEADLINE", "SCADENZA"),
                "date": col(r, "DATE", "DATA"),
                "seats": seats,
            })
    return out


def plural_mest(n: int) -> str:
    if n % 10 == 1 and n % 100 != 11:
        return "место"
    if 2 <= n % 10 <= 4 and not 12 <= n % 100 <= 14:
        return "места"
    return "мест"


def build_post(items) -> str:
    total = sum(i["seats"] for i in items)
    lines = [f"<b>🟢 CENT@HOME: {total} {plural_mest(total)} доступно!</b>", ""]
    for i in items:
        lines.append(
            f"📍 <b>{html.escape(i['university'])}</b>"
            + (f" ({html.escape(i['city'].title())})" if i["city"] else "")
        )
        lines.append(f"   • {i['seats']} {plural_mest(i['seats'])}")
        lines.append(f"   • 📅 Дата экзамена: <b>{html.escape(i['date'])}</b>")
        if i["deadline"]:
            lines.append(f"   • ⏳ Запись до: {html.escape(i['deadline'])} (до 14:00 CET)")
        lines.append("")
    lines.append("Бронировать через CISIA Student Area — места разбирают за минуты!")
    lines.append("")
    lines.append(URL)
    return "\n".join(lines)


def send_telegram(text: str):
    if not TOKEN:
        raise SystemExit("Не задан TG_BOT_TOKEN")
    data = urllib.parse.urlencode({
        "chat_id": CHANNEL, "text": text, "parse_mode": "HTML",
        "disable_web_page_preview": "true",
    }).encode()
    with urllib.request.urlopen(
        f"https://api.telegram.org/bot{TOKEN}/sendMessage", data=data, timeout=30
    ) as r:
        return json.load(r)


def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def check_once(page: str, send: bool = True):
    items = available_home(parse_rows(page))
    state = load_state()
    # Пишем пост только о НОВЫХ местах (или если число мест выросло),
    # чтобы не спамить канал каждые 5 минут одним и тем же.
    new = [i for i in items
           if i["seats"] > state.get(f"{i['university']}|{i['date']}", 0)]
    new_state = {f"{i['university']}|{i['date']}": i["seats"] for i in items}
    if new:
        post = build_post(new)
        print(post)
        if send:
            send_telegram(post)
            print("→ отправлено в", CHANNEL)
    else:
        print(time.strftime("%Y-%m-%d %H:%M"), "— новых мест CENT@HOME нет")
    save_state(new_state)


def main():
    args = sys.argv[1:]
    if "--test" in args:
        path = args[args.index("--test") + 1]
        with open(path, encoding="utf-8") as f:
            check_once(f.read(), send="--send" in args)
        return
    if "--repeat" in args:
        n = int(args[args.index("--repeat") + 1])
        for k in range(n):
            try:
                check_once(fetch(URL))
            except Exception as e:
                print("Ошибка:", e)
            if k < n - 1:
                time.sleep(INTERVAL_SEC)
        return
    if "--loop" in args:
        while True:
            try:
                check_once(fetch(URL))
            except Exception as e:
                print("Ошибка:", e)
            time.sleep(INTERVAL_SEC)
    check_once(fetch(URL))


if __name__ == "__main__":
    main()
