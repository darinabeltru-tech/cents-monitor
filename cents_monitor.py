#!/usr/bin/env python3
"""
Мониторинг мест на CEnT-S (формат CENT@HOME) на testcisia.it
и автопубликация поста в Telegram-канал t.me/cents_home.

Запуск:
  python cents_monitor.py                 — одна проверка (для cron / GitHub Actions)
  python cents_monitor.py --loop          — бесконечный цикл, проверка каждую минуту
  python cents_monitor.py --repeat 5      — 5 проверок подряд с паузой 1 минута
  python cents_monitor.py --duration 19800 --every 10
                                          — проверки каждые 10 секунд в течение 5,5 часов
                                            (основной режим для GitHub Actions)
  python cents_monitor.py --test FILE     — проверка на локальном HTML-файле (без отправки)
  python cents_monitor.py --test FILE --send — то же, но с отправкой поста в канал
  python cents_monitor.py --test-seq F1 F2 F3 --send — серия тестовых страниц (проверка правок поста)

Переменные окружения:
  TG_BOT_TOKEN   — токен бота от @BotFather (бот должен быть админом канала)
  TG_CHANNEL     — канал, по умолчанию @cents_home
  GIT_PUSH=1     — сохранять state.json в репозиторий сразу при каждом изменении
"""
import html
import json
import os
import re
import subprocess
import sys
import time
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime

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
        # запись закрыта / сессия недоступна — места формально есть, но бронировать нельзя
        state = col(r, "STATE", "STATO").upper()
        if "CLOSED" in state or "NOT LONGER" in state or "CHIUS" in state or "NON PIU" in state:
            continue
        m = re.search(r"\d+", col(r, "SEATS", "POSTI"))
        seats = int(m.group()) if m else 0
        if seats > 0:
            out.append({
                "university": col(r, "UNIVERSITY", "ATENEO"),
                "city": col(r, "CITY", "CITT"),
                "region": col(r, "REGION", "REGIONE"),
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


def now_rome() -> str:
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo("Europe/Rome")).strftime("%H:%M")
    except Exception:
        return time.strftime("%H:%M")


def region_name(x) -> str:
    """Регион вуза (как в CISIA), с заглавной буквы; если региона нет — город."""
    name = x.get("region") or x.get("city") or x.get("university", "")
    return name.title()


def build_post(post) -> str:
    """Текст поста целиком — по текущему состоянию и истории изменений.
    Первая строка — регион и число мест, чтобы по уведомлению было сразу видно, какой регион нажимать."""
    sessions = list(post["sessions"].values())
    total = sum(x["current"] for x in sessions)
    lines = []
    for x in sessions:
        reg = html.escape(region_name(x))
        if x["current"] > 0:
            lines.append(f"<b>🟢 {reg} - {x['current']} {plural_mest(x['current'])}</b>")
        else:
            lines.append(f"<b>🔴 {reg} - мест больше нет</b>")
        lines.append(html.escape(x["university"]))
        if x["current"] > 0:
            lines.append(f"   Свободно сейчас: <b>{x['current']} {plural_mest(x['current'])}</b>")
        else:
            lines.append("   Свободно сейчас: <b>мест нет</b> ❌")
        lines.append(f"   📅 Дата экзамена: <b>{html.escape(x['date'])}</b>")
        if len(x["history"]) > 1:
            lines.append("   🕐 Обновления (время Италии):")
            hist = x["history"][-15:]  # не больше 15 последних строк
            prev = None
            for t, n in hist:
                if n <= 0:
                    what = "мест больше нет"
                elif prev is None:
                    what = f"появилось {n} {plural_mest(n)}"
                elif n < prev:
                    what = f"осталось {n} {plural_mest(n)}"
                else:
                    what = f"стало {n} {plural_mest(n)}"
                lines.append(f"      {t} — {what}")
                prev = n
        lines.append("")
    lines.append(URL)
    return "\n".join(lines)


def tg(method: str, params: dict):
    if not TOKEN:
        raise SystemExit("Не задан TG_BOT_TOKEN")
    data = urllib.parse.urlencode(params).encode()
    try:
        with urllib.request.urlopen(
            f"https://api.telegram.org/bot{TOKEN}/{method}", data=data, timeout=30
        ) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        if "message is not modified" in body:
            return {"ok": True}
        raise RuntimeError(f"Telegram {method}: {body}")


def send_post(text: str) -> int:
    res = tg("sendMessage", {"chat_id": CHANNEL, "text": text, "parse_mode": "HTML",
                             "disable_web_page_preview": "true"})
    return res["result"]["message_id"]


def edit_post(message_id: int, text: str):
    tg("editMessageText", {"chat_id": CHANNEL, "message_id": message_id, "text": text,
                           "parse_mode": "HTML", "disable_web_page_preview": "true"})


def load_state():
    try:
        with open(STATE_FILE) as f:
            st = json.load(f)
        if isinstance(st, dict) and "posts" in st:
            return st
    except Exception:
        pass
    return {"posts": []}  # пустое или старое состояние


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, ensure_ascii=False, indent=1)


def push_state():
    """Сразу сохраняет state.json в репозиторий (чтобы следующий запуск не создал дубль поста)."""
    if os.environ.get("GIT_PUSH") != "1":
        return
    d = os.path.dirname(STATE_FILE)
    try:
        subprocess.run(["git", "add", "state.json"], cwd=d, check=True)
        if subprocess.run(["git", "diff", "--cached", "--quiet"], cwd=d).returncode != 0:
            subprocess.run(["git", "commit", "-q", "-m", "update state"], cwd=d, check=True)
            subprocess.run(["git", "push", "-q"], cwd=d, check=True)
    except Exception as e:
        print("Не удалось сохранить state.json в репозиторий:", e)


def check_once(page: str, send: bool = True):
    items = available_home(parse_rows(page))
    now_seats = {f"{i['university']}|{i['date']}": i for i in items}
    state = load_state()
    t = now_rome()
    tracked = set()
    changed_any = False

    # 1) Обновляем уже опубликованные посты (редактирование, без нового поста)
    for post in state["posts"]:
        changed = False
        for key, x in post["sessions"].items():
            tracked.add(key)
            n = now_seats[key]["seats"] if key in now_seats else 0
            if n != x["current"]:
                x["current"] = n
                x["history"].append([t, n])
                changed = True
        if changed:
            changed_any = True
            text = build_post(post)
            print(f"[правка поста {post['message_id']}]\n{text}\n")
            if send:
                edit_post(post["message_id"], text)
    # Посты, где мест не осталось нигде, больше не отслеживаем
    state["posts"] = [p for p in state["posts"]
                      if any(x["current"] > 0 for x in p["sessions"].values())]
    tracked = {k for p in state["posts"] for k in p["sessions"]}

    # 2) Новые места, которых нет ни в одном активном посте -> новый пост
    fresh = [i for k, i in now_seats.items() if k not in tracked]
    if fresh:
        post = {"message_id": 0, "sessions": {
            f"{i['university']}|{i['date']}": {
                "university": i["university"], "city": i["city"], "region": i["region"],
                "date": i["date"], "deadline": i["deadline"],
                "current": i["seats"], "history": [[t, i["seats"]]],
            } for i in fresh}}
        text = build_post(post)
        print(f"[новый пост]\n{text}\n")
        if send:
            post["message_id"] = send_post(text)
            print("→ отправлено в", CHANNEL)
        state["posts"].append(post)
    elif not changed_any:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), "— изменений по CENT@HOME нет")
    save_state(state)
    if fresh or changed_any:
        push_state()


def main():
    args = sys.argv[1:]
    send = "--send" in args
    if "--test" in args:
        path = args[args.index("--test") + 1]
        with open(path, encoding="utf-8") as f:
            check_once(f.read(), send=send)
        return
    if "--test-seq" in args:
        # несколько тестовых страниц по очереди с паузой — проверка правок поста
        paths = [a for a in args[args.index("--test-seq") + 1:] if not a.startswith("--")]
        pause = int(os.environ.get("TEST_PAUSE", "20"))
        for k, path in enumerate(paths):
            with open(path, encoding="utf-8") as f:
                check_once(f.read(), send=send)
            if k < len(paths) - 1:
                time.sleep(pause)
        return
    if "--duration" in args:
        duration = int(args[args.index("--duration") + 1])
        every = int(args[args.index("--every") + 1]) if "--every" in args else 10
        end = time.time() + duration
        errors = 0
        while time.time() < end:
            start = time.time()
            try:
                check_once(fetch(URL))
                errors = 0
            except Exception as e:
                errors += 1
                # сайт ответил ошибкой/отказом — не долбим его, делаем паузу (2, 4, 8… до 10 минут)
                pause = min(120 * 2 ** (errors - 1), 600)
                print("Ошибка:", e, f"— пауза {pause} с")
                time.sleep(pause)
                continue
            time.sleep(max(0, every - (time.time() - start)))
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
