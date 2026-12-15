#!/usr/bin/env python3
"""Воронки из Битрикс24 через входящий вебхук — вместо скриншотов канбана.

Вебхук берётся из переменной окружения BITRIX24_WEBHOOK_URL (или BITRIX_WEBHOOK_URL)
вида https://<портал>.bitrix24.ru/rest/<id>/<код>/. В репозитории его нет
и быть не должно: это ключ доступа к CRM. Скрипт только читает данные.

Запуск:
    python3 scripts/bitrix_report.py sources 2026-10
        какие источники сделок есть за месяц и сколько сделок по каждому
    python3 scripts/bitrix_report.py funnel 2026-10 --source "2|AVITO"
        раскладка по стадиям, категориям квалификации и MEET для источника
    python3 scripts/bitrix_report.py funnel 2026-10 --source "*|AVITO" --csv /path/deals.csv
        группа источников по шаблону + выгрузка сделок в CSV для ручного разбора
    python3 scripts/bitrix_report.py channels 2026-10
        сводка по каналам и авитологам (привязка источников — scripts/channels.json)
    python3 scripts/bitrix_report.py week 2026-11-30 2026-12-06 --who Роман --avito week.csv
        еженедельная сверка: контакты Avito по профилям ↔ заявки и квал-лиды в Битриксе
        (линия → профиль — scripts/avito_lines.json, CSV «профиль;контакты;чаты;расход»)

Период по умолчанию фильтруется по полю BEGINDATE («Дата начала») — так
снимались все месяцы с мая 2026. Для сверки можно указать --date-field DATE_CREATE.

Категории и MEET — по таксономии раздела 5.1 ANALYTICS_GUIDE.md. Стадии
сопоставляются по названию; всё, что не удалось сопоставить, выводится
отдельной строкой «НЕ РАЗНЕСЕНО» — такие стадии надо дописать в STAGE_RULES.
WON отсюда не берётся: колонка «Сделка успешна» систематически занижает,
источник WON — лист «по месяцам» таблицы «зп».
"""
import argparse, calendar, collections, csv, fnmatch, json, os, sys, time, urllib.error, urllib.request

# (префикс нормализованного названия стадии, категория, входит ли в MEET).
# Порядок важен: «договориться…» проверяется раньше «договор счёт».
STAGE_RULES = [
    ("новые",            "В работе, пока непонятно", False),
    ("новая",            "В работе, пока непонятно", False),   # воронки сайта
    ("обсужден",         "В работе, пока непонятно", False),   # воронки сайта
    ("презентация или",  "В работе, пока непонятно", True),    # «презентация или кэв» — встреча
    ("кэв пройден",      "Квал-лиды", True),                   # аналог «Надо подумать»
    ("на подписан",      "Квал-лиды", True),                   # аналог «Договор счёт»
    ("вопрос",           "В работе, пока непонятно", False),
    ("созвон",           "В работе, пока непонятно", False),
    ("раскачив",         "В работе, пока непонятно", False),
    ("авторазбор",       "В работе, пока непонятно", False),   # с ноября 2026: клиенту отправлен автоматический разбор магазина
    ("договориться",     "В работе, пока непонятно", False),
    ("в работе",         "В работе, пока непонятно", False),
    ("на презентац",     "В работе, пока непонятно", True),
    ("надо подумать",    "Квал-лиды", True),
    ("морос",            "Квал-лиды", True),
    ("договор",          "Квал-лиды", True),
    ("сделка провал",    "Квал-лиды", True),
    ("сделка успеш",     "Квал-лиды", True),
    ("бомжик",           "Дорого", True),
    ("отвалил",          "Глухой — не вышел на связь", False),
    ("глухой",           "Глухой — не вышел на связь", False),   # с декабря 2026 колонка называется «глухой лид»
    ("сотру",            "Спам", False),  # в Битриксе встречается «сотружничество»
    ("неквал",           "Неквал — нецелевой", False),         # воронки сайта
    ("2025",             "Не учитывается", False),
]
CATEGORY_ORDER = ["В работе, пока непонятно", "Квал-лиды", "Дорого",
                  "Глухой — не вышел на связь", "Неквал — нецелевой", "Спам", "Не учитывается"]
DEAL_FIELDS = ["ID", "TITLE", "STAGE_ID", "CATEGORY_ID", "SOURCE_ID", "SOURCE_DESCRIPTION",
               "BEGINDATE", "DATE_CREATE", "OPPORTUNITY", "ASSIGNED_BY_ID",
               "ORIGINATOR_ID", "ORIGIN_ID", "UTM_SOURCE", "UTM_MEDIUM", "UTM_CAMPAIGN",
               "CONTACT_ID", "COMPANY_ID", "CLOSEDATE", "DATE_MODIFY"]
# латинские буквы-двойники → кириллица (в названиях стадий бывают опечатки раскладки)
LOOKALIKE = str.maketrans("aceopxykmthb", "асеорхукмтнв")


def norm(name):
    return " ".join((name or "").lower().replace("ё", "е").translate(LOOKALIKE).split())


def classify(stage_name):
    n = norm(stage_name)
    for prefix, category, meet in STAGE_RULES:
        if n.startswith(prefix):
            return category, meet
    return None, False


def webhook():
    url = (os.environ.get("BITRIX24_WEBHOOK_URL") or os.environ.get("BITRIX_WEBHOOK_URL") or "").strip()
    if not url:
        sys.exit("Нет переменной окружения BITRIX24_WEBHOOK_URL. Добавьте вебхук в настройки "
                 "окружения сессии (не в чат и не в репозиторий).")
    return url if url.endswith("/") else url + "/"


def call(method, params, _base=[None]):
    """Один вызов REST. Адрес вебхука в сообщения об ошибках не попадает."""
    if _base[0] is None:
        _base[0] = webhook()
    req = urllib.request.Request(_base[0] + method + ".json",
                                 data=json.dumps(params).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    for attempt in range(4):
        try:
            with urllib.request.urlopen(req, timeout=60) as r:
                data = json.load(r)
            break
        except urllib.error.HTTPError as e:
            body = e.read().decode("utf-8", "replace")
            if e.code == 503 and attempt < 3:  # превышен лимит запросов — подождать
                time.sleep(2 ** attempt)
                continue
            try:
                err = json.loads(body)
                msg = f"{err.get('error')}: {err.get('error_description')}"
            except ValueError:
                msg = body[:200]
            sys.exit(f"Битрикс вернул {e.code} на {method} — {msg}")
        except (urllib.error.URLError, ConnectionError, TimeoutError) as e:
            if attempt < 3:  # обрыв соединения — повторить с паузой
                time.sleep(2 ** attempt)
                continue
            sys.exit(f"Битрикс недоступен ({method}): {getattr(e, 'reason', e)}")
    if "error" in data:
        sys.exit(f"Битрикс: {data['error']} — {data.get('error_description')}")
    return data


def call_all(method, params):
    """Постраничная выгрузка списка (Битрикс отдаёт по 50 записей)."""
    out, start = [], 0
    while True:
        data = call(method, dict(params, start=start))
        res = data.get("result", [])
        out.extend(res if isinstance(res, list) else res.get("items", []))
        if "next" not in data:
            return out
        start = data["next"]
        time.sleep(0.4)  # лимит Битрикса — около 2 запросов в секунду


def month_range(ym):
    y, m = (int(x) for x in ym.split("-"))
    return f"{ym}-01", f"{ym}-{calendar.monthrange(y, m)[1]:02d}"


def load_dictionaries():
    statuses = call_all("crm.status.list", {"order": {"SORT": "ASC"}})
    sources = {s["STATUS_ID"]: s["NAME"] for s in statuses if s.get("ENTITY_ID") == "SOURCE"}
    stages, stage_sort = {}, {}
    for s in statuses:
        if str(s.get("ENTITY_ID", "")).startswith("DEAL_STAGE"):
            stages[s["STATUS_ID"]] = s["NAME"]
            stage_sort[s["STATUS_ID"]] = int(s.get("SORT") or 0)
    pipelines = {"0": "Общая"}
    try:
        cats = call("crm.category.list", {"entityTypeId": 2}).get("result", {}).get("categories", [])
        pipelines.update({str(c["id"]): c["name"] for c in cats})
    except SystemExit:
        pass  # на старых порталах метода нет — останутся id
    return sources, stages, stage_sort, pipelines


def load_deals(d1, d2, date_field, source=None):
    flt = {f">={date_field}": d1, f"<={date_field}": d2}
    if source:
        flt["SOURCE_ID"] = source
    return call_all("crm.deal.list", {"filter": flt, "select": DEAL_FIELDS, "order": {"ID": "ASC"}})


def match(source_id, patterns):
    """Шаблоны через запятую или списком: «WEBFORM», «*|AVITO», «96|AVITO,98|AVITO», «» — без источника."""
    if isinstance(patterns, str):
        patterns = [x.strip() for x in patterns.split(",")]
    sid = source_id or ""
    return any(sid == "" if p == "" else fnmatch.fnmatchcase(sid, p) for p in patterns)


def summarize(deals, stages):
    """Категории квалификации, MEET и колонка «Сделка успешна» для набора сделок."""
    cats, unmapped, meet, won_col = collections.Counter(), collections.Counter(), 0, 0
    for d in deals:
        name = stages.get(d.get("STAGE_ID"), d.get("STAGE_ID"))
        cat, is_meet = classify(name)
        if cat:
            cats[cat] += 1
        else:
            unmapped[name] += 1
        meet += is_meet
        won_col += norm(name).startswith("сделка успеш")
    return {"total": len(deals), "cats": cats, "unmapped": unmapped, "meet": meet, "won_col": won_col}


def pct(part, whole):
    return f"{part / whole * 100:.1f}%".replace(".", ",") if whole else "—"


def cmd_sources(args):
    d1, d2 = month_range(args.month)
    sources, stages, _, pipelines = load_dictionaries()
    deals = load_deals(d1, d2, args.date_field)
    print(f"Сделки за {d1} — {d2} по полю {args.date_field}: всего {len(deals)}\n")
    by_src = collections.Counter(d.get("SOURCE_ID") or "" for d in deals)
    print(f"{'SOURCE_ID':<22}{'название источника':<38}{'сделок':>7}")
    for sid, n in by_src.most_common():
        print(f"{sid or '(пусто)':<22}{sources.get(sid, '?')[:36]:<38}{n:>7}")
    # подсказки для разнесения по авитологам: чем отличаются сделки одного источника
    print("\nЧастые описания источника (SOURCE_DESCRIPTION) — по ним можно развести авитологов:")
    for sid, _ in by_src.most_common():
        descr = collections.Counter((d.get("SOURCE_DESCRIPTION") or "").strip()[:60]
                                    for d in deals if (d.get("SOURCE_ID") or "") == sid)
        top = [(k, v) for k, v in descr.most_common(6) if k]
        if top:
            print(f"  {sid}:")
            for k, v in top:
                print(f"      {v:>4} × {k}")
    by_pipe = collections.Counter(str(d.get("CATEGORY_ID") or "0") for d in deals)
    print("\nВоронки (направления сделок):")
    for cid, n in by_pipe.most_common():
        print(f"  {cid:>3}  {pipelines.get(cid, '?'):<30}{n:>6}")


def cmd_funnel(args):
    d1, d2 = month_range(args.month)
    sources, stages, stage_sort, pipelines = load_dictionaries()
    deals = load_deals(d1, d2, args.date_field)
    if args.source is not None:
        deals = [d for d in deals if match(d.get("SOURCE_ID"), args.source)]
    title = sources.get(args.source, "группа источников") if args.source else "все источники"
    print(f"Источник: {title} ({args.source or '*'}) · {d1} — {d2} · поле {args.date_field}\n")
    if not deals:
        print("Сделок нет.")
        return
    total = len(deals)
    by_stage = collections.Counter(d.get("STAGE_ID") for d in deals)
    cats, meet, unmapped, won_col = collections.Counter(), 0, collections.Counter(), 0
    print(f"{'Стадия':<36}{'Воронка':<16}{'Сделок':>7}")
    for sid in sorted(by_stage, key=lambda x: (stage_sort.get(x, 0), x)):
        name = stages.get(sid, sid)
        cat, is_meet = classify(name)
        n = by_stage[sid]
        pipe = pipelines.get(str(sid).split(":")[0].lstrip("C") if ":" in str(sid) else "0", "")
        print(f"{name[:35]:<36}{pipe[:15]:<16}{n:>7}")
        if cat:
            cats[cat] += n
        else:
            unmapped[name] += n
        meet += n if is_meet else 0
        if norm(name).startswith("сделка успеш"):
            won_col += n
    print(f"{'ИТОГО (TOTAL)':<52}{total:>7}\n")
    print("Квалификация (раздел 5.1 гайда):")
    for c in CATEGORY_ORDER:
        print(f"  {c:<32}{cats[c]:>5}   {pct(cats[c], total):>6}")
    for name, n in unmapped.items():
        print(f"  НЕ РАЗНЕСЕНО: {name:<18}{n:>5}   {pct(n, total):>6}   ← дописать в STAGE_RULES")
    print(f"\n  MEET (провёл встречу)           {meet:>5}   {pct(meet, total):>6}")
    print(f"  «Сделка успешна» (колонка)      {won_col:>5}            WON берётся из листа «по месяцам», не отсюда")
    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(DEAL_FIELDS + ["STAGE_NAME", "SOURCE_NAME"])
            for d in deals:
                w.writerow([d.get(k, "") for k in DEAL_FIELDS] +
                           [stages.get(d.get("STAGE_ID"), ""), sources.get(d.get("SOURCE_ID"), "")])
        print(f"\nСделки выгружены: {args.csv}")


def cmd_channels(args):
    d1, d2 = month_range(args.month)
    cfg = json.load(open(args.map, encoding="utf-8"))
    sources, stages, _, _ = load_dictionaries()
    deals = load_deals(d1, d2, args.date_field)
    groups = collections.OrderedDict((g["name"], []) for g in cfg["groups"])
    other = []
    for d in deals:
        for g in cfg["groups"]:
            if match(d.get("SOURCE_ID"), g["sources"]):
                groups[g["name"]].append(d)
                break
        else:
            other.append(d)
    if other:
        groups["Прочие источники"] = other
    print(f"Сделки за {d1} — {d2} по полю {args.date_field}: всего {len(deals)}\n")
    short = {"В работе, пока непонятно": "В работе", "Квал-лиды": "Квал", "Дорого": "Дорого",
             "Глухой — не вышел на связь": "Глухой", "Неквал — нецелевой": "Неквал",
             "Спам": "Спам", "Не учитывается": "2025"}
    head = f"{'Группа':<34}{'TOTAL':>6}" + "".join(f"{short[c]:>9}" for c in CATEGORY_ORDER) + f"{'MEET':>7}{'усп.кол':>9}"
    print(head)
    unmapped = collections.Counter()
    for name, ds in groups.items():
        r = summarize(ds, stages)
        unmapped.update(r["unmapped"])
        print(f"{name[:33]:<34}{r['total']:>6}" + "".join(f"{r['cats'][c]:>9}" for c in CATEGORY_ORDER)
              + f"{r['meet']:>7}{r['won_col']:>9}")
    if unmapped:
        print("\nНЕ РАЗНЕСЕНО (дописать в STAGE_RULES):", dict(unmapped))
    if other:
        print("\nПрочие источники:", dict(collections.Counter(d.get("SOURCE_ID") for d in other)))
    if args.json:
        out = {name: summarize(ds, stages) for name, ds in groups.items()}
        for v in out.values():
            v["cats"] = dict(v["cats"]); v["unmapped"] = dict(v["unmapped"])
        json.dump(out, open(args.json, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
        print(f"\nСводка сохранена: {args.json}")


def num_ru(s):
    s = (s or "").replace(" ", "").replace(" ", "").replace("₽", "").replace(",", ".")
    return float(s) if s else 0.0


def cmd_week(args):
    """Еженедельная сверка: скриншоты Avito по профилям ↔ заявки и квал-лиды в Битриксе (раздел 5.3 гайда)."""
    cfg = json.load(open(args.lines, encoding="utf-8"))["profiles"]
    if args.who:
        cfg = [p for p in cfg if p["who"] == args.who]
    avito = {}
    if args.avito:  # профиль;контакты;чаты;расход — из «Статистика → Сводка» за ту же неделю
        with open(args.avito, encoding="utf-8") as fh:
            for row in csv.DictReader(fh, delimiter=";"):
                avito[row["профиль"].strip()] = {"contacts": int(num_ru(row["контакты"])),
                                                 "chats": int(num_ru(row["чаты"])), "spend": num_ru(row["расход"])}
        # профиль ищется по текущему имени и по прежним (aliases) — кабинеты Avito часто переименовывают
        names = {n: p["profile"] for p in cfg for n in [p["profile"]] + p.get("aliases", [])}
        unknown = set(avito) - set(names)
        if unknown:
            sys.exit(f"Профилей нет в {os.path.basename(args.lines)}: {', '.join(sorted(unknown))} — дописать "
                     "(переименованный кабинет — в aliases, найти пару по динамике ±% в сводке Avito).")
        avito = {names[k]: v for k, v in avito.items()}
    sources, stages, _, _ = load_dictionaries()
    deals = [d for d in load_deals(args.date_from, args.date_to, args.date_field) if match(d.get("SOURCE_ID"), "*|AVITO")]
    line_owner = {l: p["profile"] for p in json.load(open(args.lines, encoding="utf-8"))["profiles"] for l in p["lines"]}
    by_line = collections.defaultdict(list)
    for d in deals:
        by_line[d.get("SOURCE_ID")].append(d)

    short = {"В работе, пока непонятно": "работа", "Квал-лиды": "КВАЛ", "Дорого": "дорого",
             "Глухой — не вышел на связь": "глухой", "Неквал — нецелевой": "неквал", "Спам": "спам"}
    print(f"Avito ↔ Битрикс · {args.date_from} — {args.date_to} · поле {args.date_field} · снимок {time.strftime('%d.%m.%Y')}"
          + (f" · {args.who}" if args.who else "") + "\n")
    head = (f"{'Профиль':<38}{'конт':>5}{'чаты':>5}{'заяв':>5}{'от чат':>8}" + "".join(f"{v:>8}" for v in short.values())
            + f"{'MEET':>6}{'расход':>10}{'₽/квал':>9}")
    print(head)
    tot = collections.Counter()
    quals, unmapped = [], collections.Counter()

    def row(label, ds, a):
        r = summarize(ds, stages)
        unmapped.update(r["unmapped"])
        q = r["cats"]["Квал-лиды"]
        ch = a.get("chats")
        reach = pct(len(ds), ch) if ch else "—"
        cost = f"{a['spend'] / q:,.0f}".replace(",", " ") if a.get("spend") and q else "—"
        spend = f"{a['spend']:,.0f}".replace(",", " ") if "spend" in a else ""
        print(f"{label[:37]:<38}{a.get('contacts', ''):>5}{ch if ch is not None else '':>5}{len(ds):>5}{reach:>8}"
              + "".join(f"{r['cats'][c]:>8}" for c in short) + f"{r['meet']:>6}{spend:>10}{cost:>9}")
        return r

    for p in cfg:
        ds = [d for l in p["lines"] for d in by_line.get(l, [])]
        a = avito.get(p["profile"], {})
        if not ds and not a:
            continue
        label = p["profile"] + ("" if p["lines"] else " (линия ?)")
        r = row(label, ds, a)
        tot["deals"] += len(ds); tot["meet"] += r["meet"]
        for c in short:
            tot[c] += r["cats"][c]
        for k in ("contacts", "chats", "spend"):
            tot[k] += a.get(k, 0)
        quals += [(p["profile"], d) for d in ds if classify(stages.get(d.get("STAGE_ID"), ""))[0] == "Квал-лиды"]

    # линии без профиля по channels.json уходят Роману — в отчёт Владислава их не включаем
    rest = [] if args.who == "Владислав" else sorted((l for l in by_line if l not in line_owner),
                                                    key=lambda s: int(s.split("|")[0]))
    if rest:
        print("\nЛинии без профиля в avito_lines.json (чья — спросить авитологов):")
        for l in rest:
            ds = by_line[l]
            r = row(f"{l} {sources.get(l, '?').replace('Avito - ', '')}", ds, {})
            tot["deals"] += len(ds); tot["meet"] += r["meet"]
            for c in short:
                tot[c] += r["cats"][c]
            quals += [(sources.get(l, l), d) for d in ds if classify(stages.get(d.get("STAGE_ID"), ""))[0] == "Квал-лиды"]
    q, sp = tot["Квал-лиды"], tot["spend"]
    sp_s = f"{sp:,.0f}".replace(",", " ") if sp else ""
    cost_s = f"{sp / q:,.0f}".replace(",", " ") if sp and q else "—"
    print("-" * len(head))
    print(f"{'ИТОГО':<38}{tot['contacts'] or '':>5}{tot['chats'] or '':>5}{tot['deals']:>5}"
          f"{pct(tot['deals'], tot['chats']) if tot['chats'] else '—':>8}" + "".join(f"{tot[c]:>8}" for c in short)
          + f"{tot['meet']:>6}{sp_s:>10}{cost_s:>9}")
    if tot["contacts"]:
        print(f"\nДоходимость: от контактов {pct(tot['deals'], tot['contacts'])}, от чатов {pct(tot['deals'], tot['chats'])} "
              "(просмотр телефона заявку в Битриксе не создаёт).")
    if unmapped:
        print("НЕ РАЗНЕСЕНО (дописать в STAGE_RULES):", dict(unmapped))
    print(f"\nКвал-лиды ({len(quals)}):")
    for prof, d in sorted(quals, key=lambda x: x[1].get("BEGINDATE", "")):
        print(f"  {d.get('BEGINDATE', '')[:10]}  #{d['ID']:<6} {stages.get(d.get('STAGE_ID'), ''):<18} {prof[:34]:<35} {(d.get('TITLE') or '')[:40]}")
    print("\nКвал = Надо подумать + Моросят + Договор счёт + Сделка провалена + Сделка успешна (раздел 5.1). "
          "Свежие заявки ещё в работе — квал-лидов за неделю со временем станет больше.")


def main():
    ap = argparse.ArgumentParser(description="Воронки Битрикс24 через вебхук (только чтение)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    w = sub.add_parser("week", help="сверка Avito по профилям с заявками и квал-лидами Битрикса за период")
    w.add_argument("date_from", help="ГГГГ-ММ-ДД, например 2026-11-30")
    w.add_argument("date_to", help="ГГГГ-ММ-ДД включительно, например 2026-12-06")
    w.add_argument("--avito", help="CSV «профиль;контакты;чаты;расход» со скриншотов Avito за ту же неделю")
    w.add_argument("--who", choices=["Роман", "Владислав"], help="только профили одного авитолога")
    w.add_argument("--lines", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "avito_lines.json"),
                   help="соответствие «линия Битрикса → профиль Avito»")
    w.add_argument("--date-field", default="BEGINDATE", choices=["BEGINDATE", "DATE_CREATE"])
    for name in ("sources", "funnel", "channels"):
        p = sub.add_parser(name)
        p.add_argument("month", help="ГГГГ-ММ, например 2026-10")
        p.add_argument("--date-field", default="BEGINDATE", choices=["BEGINDATE", "DATE_CREATE"])
        if name == "funnel":
            p.add_argument("--source", help="SOURCE_ID из команды sources; без него — все сделки")
            p.add_argument("--csv", help="куда выгрузить сделки в CSV")
        if name == "channels":
            p.add_argument("--map", default=os.path.join(os.path.dirname(os.path.abspath(__file__)), "channels.json"),
                           help="файл привязки источников к каналам и авитологам")
            p.add_argument("--json", help="сохранить сводку в JSON")
    args = ap.parse_args()
    {"sources": cmd_sources, "funnel": cmd_funnel, "channels": cmd_channels, "week": cmd_week}[args.cmd](args)


if __name__ == "__main__":
    main()
