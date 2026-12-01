#!/usr/bin/env python3
"""Сбор данных VK Рекламы (ads.vk.com) и Яндекс.Метрики за месяц.

Используется при сборке дашборда `analytics/vk-<month>.html` (с ноября 2026 — вместо CSV из кабинета).
Ключи берутся из переменных окружения (в репозитории их нет):
    VK_ADS_CLIENT_ID, VK_ADS_CLIENT_SECRET — приложение VK Рекламы (client_credentials)
    YANDEX_METRIKA_TOKEN                    — для сверки кликов с визитами на сайте и калькуляторе

Запуск:
    python3 scripts/vk_report.py 2026-11
    python3 scripts/vk_report.py 2026-11 --json /путь/vk-2026-11.json

Печатает: показы, клики, расход без НДС и с НДС 22 % (в дашборд идёт с НДС — раздел 0 гайда),
результаты лид-формы, разбивку по кампаниям и по дням, визиты VK Ads в Метрике на сайте
(счётчик 111834033) и калькуляторе (113466861) и доходимость «клик → визит».
Заявки ВК в Битриксе — отдельно: `bitrix_report.py channels` (источник ADVERTISING).

Токен кэшируется в ~/.cache/vk_ads_token.json (права 600, вне репозитория): у VK Рекламы
ограничено число активных токенов на приложение, новый токен на каждый запуск брать нельзя.
"""
import argparse, calendar, json, os, sys, time, urllib.error, urllib.parse, urllib.request

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import yandex_report as ya  # metrika(), ru()

BASE = "https://ads.vk.com"
CACHE = os.path.expanduser("~/.cache/vk_ads_token.json")
VAT = 1.22
COUNTERS = {"сайт": 111834033, "калькулятор": 113466861}
VK_FILTER = "ym:s:lastsignAdvEngine=='vk_ads'"


def env(name):
    v = os.environ.get(name)
    if not v:
        sys.exit(f"Нет переменной окружения {name}. Добавьте ключ VK Рекламы в настройки окружения.")
    return v


def _post(path, data):
    req = urllib.request.Request(BASE + path, data=urllib.parse.urlencode(data).encode(),
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return json.load(r)
    except urllib.error.HTTPError as e:  # тело ответа без ключей — их в запросе нет в URL
        return {"error": e.code, "body": e.read().decode("utf-8", "replace")[:300]}


def _save(r):
    os.makedirs(os.path.dirname(CACHE), exist_ok=True)
    r["expires_at"] = time.time() + int(r.get("expires_in", 3600))
    fd = os.open(CACHE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(r, f)
    return r["access_token"]


def token():
    cid, secret = env("VK_ADS_CLIENT_ID"), env("VK_ADS_CLIENT_SECRET")
    if os.path.exists(CACHE):
        t = json.load(open(CACHE))
        if t.get("expires_at", 0) > time.time() + 300:
            return t["access_token"]
        if t.get("refresh_token"):
            r = _post("/api/v2/oauth2/token.json", {"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                                    "client_id": cid, "client_secret": secret})
            if "access_token" in r:
                return _save(r)
    r = _post("/api/v2/oauth2/token.json", {"grant_type": "client_credentials", "client_id": cid, "client_secret": secret})
    if "access_token" not in r:
        sys.exit(f"VK Реклама не выдала токен ({r.get('error')}): {r.get('body')}\n"
                 "Если превышен лимит токенов — удалите старые в кабинете VK Рекламы (Настройки → Доступ к API).")
    print(f"  (получен новый токен VK Рекламы; осталось у приложения: {r.get('tokens_left')})", file=sys.stderr)
    return _save(r)


def api(path, params, tok):
    url = BASE + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"Authorization": "Bearer " + tok})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            if e.code == 429 and attempt < 3:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"VK Реклама вернула {e.code} на {path}: {e.read().decode('utf-8', 'replace')[:300]}")
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt < 3:
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"VK Реклама недоступна: {getattr(e, 'reason', e)}")


def kind(name):
    n = name.lower()
    if "lead" in n:
        return "лид-форма"
    if "kalk" in n or "calc" in n:
        return "калькулятор"
    return "сайт"


def num(x):
    return float(x or 0)


def main():
    ap = argparse.ArgumentParser(description="VK Реклама + Метрика за месяц")
    ap.add_argument("month", help="ГГГГ-ММ, например 2026-11")
    ap.add_argument("--json", help="сохранить сводку в JSON (для генерации дашборда)")
    args = ap.parse_args()
    y, m = (int(x) for x in args.month.split("-"))
    d1, d2 = f"{args.month}-01", f"{args.month}-{calendar.monthrange(y, m)[1]:02d}"

    tok = token()
    plans = api("/api/v2/ad_plans.json", {"fields": "id,name,status", "limit": 250}, tok).get("items", [])
    if not plans:
        sys.exit("В кабинете VK Рекламы нет кампаний.")
    names = {p["id"]: p["name"] for p in plans}
    st = api("/api/v2/statistics/ad_plans/day.json",
             {"id": ",".join(str(p["id"]) for p in plans), "date_from": d1, "date_to": d2, "metrics": "base"}, tok)

    camps, days = [], {}
    for it in st.get("items", []):
        b = it["total"]["base"]
        rows = [r for r in it.get("rows", []) if num(r["base"].get("spent")) or r["base"].get("clicks")]
        if not rows:
            continue
        name = names.get(it["id"], str(it["id"]))
        c = {"id": it["id"], "name": name, "kind": kind(name),
             "status": next((p["status"] for p in plans if p["id"] == it["id"]), ""),
             "first": rows[0]["date"], "last": rows[-1]["date"],
             "shows": int(b.get("shows") or 0), "clicks": int(b.get("clicks") or 0),
             "spent": num(b.get("spent")), "results": int((b.get("vk") or {}).get("result") or 0)}
        c["spent_vat"] = round(c["spent"] * VAT, 2)
        camps.append(c)
        for r in rows:
            dd = days.setdefault(r["date"], {"clicks": {}, "spent": 0.0, "results": 0})
            dd["clicks"][c["kind"]] = dd["clicks"].get(c["kind"], 0) + int(r["base"].get("clicks") or 0)
            dd["spent"] += num(r["base"].get("spent"))
            dd["results"] += int((r["base"].get("vk") or {}).get("result") or 0)

    tot = {k: sum(c[k] for c in camps) for k in ("shows", "clicks", "spent", "results")}
    tot["spent_vat"] = round(tot["spent"] * VAT, 2)
    print(f"Период: {d1} — {d2}\n\n=== VK РЕКЛАМА ===")
    print(f"ИТОГО  показы {tot['shows']:>9}  клики {tot['clicks']:>6}  CTR {ya.ru(tot['clicks'] / tot['shows'] * 100 if tot['shows'] else 0, 2)}%"
          f"  расход {ya.ru(tot['spent'], 2)} ₽ без НДС = {ya.ru(tot['spent_vat'], 2)} ₽ с НДС"
          f"  цена клика {ya.ru(tot['spent_vat'] / tot['clicks'] if tot['clicks'] else 0)} ₽  результаты {tot['results']}")
    print("\n--- по кампаниям (расход с НДС) ---")
    for c in camps:
        print(f"{c['name'][:38]:<39}{c['kind']:<12}{c['first'][8:]}–{c['last'][8:]}.{c['last'][5:7]}  {c['status']:<8}"
              f" клики {c['clicks']:>5}  расход {ya.ru(c['spent_vat'], 2):>10} ₽  результаты {c['results']}")

    # Метрика: визиты VK Ads по дням на сайте и калькуляторе
    visits = {}
    for label, cid in COUNTERS.items():
        data = ya.metrika("/stat/v1/data", {"ids": cid, "metrics": "ym:s:visits", "dimensions": "ym:s:date",
                                            "filters": VK_FILTER, "date1": d1, "date2": d2, "accuracy": "full", "limit": 100})
        visits[label] = {r["dimensions"][0]["name"]: int(r["metrics"][0]) for r in data.get("data", [])}
    print("\n--- по дням: клики → визиты (лид-форма на сайт не ведёт, в доходимость не входит) ---")
    print(f"{'дата':<12}{'расход с НДС':>14}{'клики сайт':>12}{'визиты':>8}{'клики кальк.':>14}{'визиты':>8}{'лиды':>6}")
    for day in sorted(days):
        dd = days[day]
        print(f"{day:<12}{ya.ru(dd['spent'] * VAT, 2):>14}{dd['clicks'].get('сайт', 0):>12}{visits['сайт'].get(day, 0):>8}"
              f"{dd['clicks'].get('калькулятор', 0):>14}{visits['калькулятор'].get(day, 0):>8}{dd['results']:>6}")
    reach = {}
    for k in ("сайт", "калькулятор"):
        cl = sum(c["clicks"] for c in camps if c["kind"] == k)
        vs = sum(visits[k].values())
        reach[k] = {"clicks": cl, "visits": vs}
        if cl:
            print(f"\n  доходимость {k}: {vs} визитов из {cl} кликов = {ya.ru(vs / cl * 100)}%  (у Директа норма — выше 90%)")

    if args.json:
        json.dump({"period": [d1, d2], "total": tot, "campaigns": camps, "reach": reach,
                   "days": {d: {"spent_vat": round(v["spent"] * VAT, 2), **v} for d, v in sorted(days.items())},
                   "visits": visits}, open(args.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\nСводка сохранена: {args.json}")


if __name__ == "__main__":
    main()
