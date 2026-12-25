#!/usr/bin/env python3
"""Checks Madnum Living for free 1-2 bedroom units and pushes new ones to ntfy.

Stdlib only. Settings come from environment variables (GitHub Actions secrets / CI variables):
  NTFY_TOPIC   required, e.g. "dmitry-madnum-8f3k2"  (use a hard-to-guess name)
  NTFY_SERVER  optional, default https://ntfy.sh
  NTFY_TOKEN   optional, Bearer token if your topic is protected
  STATE_FILE   optional, default .madnum_state.json
"""
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request

BASE = "https://madnumliving.com"
LIST_URLS = [
    f"{BASE}/madnum/viviendas",
    f"{BASE}/madnum/viviendas?bedroom=1",
    f"{BASE}/madnum/viviendas?bedroom=2",
]
CODE_RE = re.compile(r"/madnum/viviendas/(vi-[0-9]{3}-[0-9]{3}-[a-z0-9])", re.I)
NO_RESULTS_RE = re.compile(r"Sin resultados|no hay viviendas disponibles", re.I)
UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

STATE_FILE = os.environ.get("STATE_FILE", ".madnum_state.json")
FAIL_ALERT_AFTER = 3  # consecutive failed runs before a warning push


def fetch(url: str) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": UA, "Accept-Language": "es-ES,es;q=0.9",
        "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def text_of(html: str) -> str:
    html = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", html)
    txt = re.sub(r"(?s)<[^>]+>", " ", html)
    return re.sub(r"\s+", " ", txt)


def parse_unit(code: str) -> dict:
    url = f"{BASE}/madnum/viviendas/{code}"
    t = text_of(fetch(url))
    u = {"code": code, "url": url}
    m = re.search(r"Dormitorios\s*(\d+)", t)
    if m:
        u["bedrooms"] = int(m.group(1))
    elif re.search(r"\bestudio\b", t, re.I):
        u["bedrooms"] = 0
    m = re.search(r"([\d.]+,\d{2})\s*€\s*/\s*mes", t)
    u["price"] = m.group(1) + " €/мес" if m else "?"
    m = re.search(r"Superficie\s*([\d.,]+)\s*m", t)
    u["m2"] = m.group(1) if m else "?"
    if re.search(r"sin terraza", t, re.I):
        u["terrace"] = "нет"
    elif re.search(r"con terraza|terraza de", t, re.I):
        u["terrace"] = "есть"
    else:
        u["terrace"] = "?"
    if re.search(r"sin amueblar|no amueblad", t, re.I):
        u["furnished"] = "без мебели"
    elif re.search(r"\bamueblad", t, re.I):
        u["furnished"] = "с мебелью"
    else:
        u["furnished"] = "?"
    m = re.search(r"[Pp]lanta\s*(\d+|baja)", t)
    u["floor"] = m.group(1) if m else "?"
    return u


def notify(title: str, body: str, click: str | None = None, tags: str = "house"):
    server = os.environ.get("NTFY_SERVER", "https://ntfy.sh").rstrip("/")
    topic = os.environ["NTFY_TOPIC"]
    # JSON publishing keeps Cyrillic titles intact (plain headers are ASCII-only).
    msg = {"topic": topic, "title": title, "message": body,
           "tags": [tags], "priority": 4}
    if click:
        msg["click"] = click
    headers = {"Content-Type": "application/json"}
    if os.environ.get("NTFY_TOKEN"):
        headers["Authorization"] = "Bearer " + os.environ["NTFY_TOKEN"]
    req = urllib.request.Request(server, data=json.dumps(msg).encode("utf-8"),
                                 headers=headers, method="POST")
    urllib.request.urlopen(req, timeout=30).read()


def load_state() -> dict:
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"seen": [], "fails": 0, "structure_warned": False}


def save_state(s: dict):
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(s, f, ensure_ascii=False, indent=1)


def main() -> int:
    state = load_state()
    try:
        codes, any_no_results = set(), False
        for url in LIST_URLS:
            html = fetch(url)
            codes |= {c.lower() for c in CODE_RE.findall(html)}
            if NO_RESULTS_RE.search(html):
                any_no_results = True
            time.sleep(1)
    except (urllib.error.URLError, TimeoutError, OSError) as e:
        state["fails"] = state.get("fails", 0) + 1
        print(f"fetch failed ({state['fails']} in a row): {e}")
        if state["fails"] == FAIL_ALERT_AFTER:
            notify("Madnum: проверка не работает",
                   f"{FAIL_ALERT_AFTER} запуска подряд сайт не открывается: {e}",
                   tags="warning")
        save_state(state)
        return 0  # handled; avoid CI failure e-mails
    state["fails"] = 0

    # Neither cards nor "Sin resultados": list is probably rendered by JS.
    if not codes and not any_no_results:
        print("no unit links and no 'Sin resultados' — page structure changed?")
        if not state.get("structure_warned"):
            notify("Madnum: страница изменилась",
                   "Скрипт не нашёл ни карточек, ни «Sin resultados». "
                   "Вероятно, список грузится через JS — нужно править парсер.",
                   click=LIST_URLS[0], tags="warning")
            state["structure_warned"] = True
        save_state(state)
        return 0  # handled; avoid CI failure e-mails
    state["structure_warned"] = False

    print(f"codes on page: {sorted(codes) or 'none'}")
    seen = set(state.get("seen", []))
    new = sorted(codes - seen)
    hits = []
    for code in new:
        try:
            u = parse_unit(code)
        except (urllib.error.URLError, OSError) as e:
            print(f"card {code} failed: {e}")
            continue  # retry next run: not marked as seen
        seen.add(code)
        print(u)
        if u.get("bedrooms") in (1, 2) or "bedrooms" not in u:
            hits.append(u)
        time.sleep(1)

    if hits:
        lines = []
        for u in hits:
            kind = (f"{u['bedrooms']} сп." if "bedrooms" in u else "тип ?")
            lines.append(f"• {kind}, этаж {u['floor']}, {u['m2']} м², "
                         f"{u['furnished']}, терраса: {u['terrace']}, "
                         f"{u['price']}\n  {u['url']}")
        body = "\n".join(lines) + f"\n\nВесь список: {LIST_URLS[0]}"
        notify(f"Madnum: свободно {len(hits)} кв. (1–2 сп.)", body,
               click=hits[0]["url"] if len(hits) == 1 else LIST_URLS[0])

    # Keep only codes still listed, so a unit that goes and comes back re-alerts.
    state["seen"] = sorted(seen & codes)
    save_state(state)
    return 0


if __name__ == "__main__":
    sys.exit(main())
