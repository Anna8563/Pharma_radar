"""
Pharma Radar — карточка препарата (досье на 1 странице) по образцу заказчика
«Карточка_препарата_Пример.xlsx» + модель экономики с живыми формулами.

Книга Excel состоит из листов:
  Карточка  — 17 полей образца заказчика; все значения подтягиваются формулами;
  Вводные   — ВСЕ исходные данные в одном месте (синий шрифт = вводится вручную,
              жёлтая заливка = обязательно заполнить), у каждого — источник,
              статус и «кто проверил»;
  Расчёт    — воронка пациентов, упаковки, выручка по 3 сценариям,
              годовой прогноз по жизненному циклу, разбивка по каналам;
  Методика  — как считается каждое поле и откуда брать данные.
Организаторы меняют значения на листе «Вводные» и сразу видят новую карточку.

Значения по умолчанию, не взятые из радара, — УСЛОВНЫЕ допущения (в «Статусе»
так и написано); их нужно заменить данными и подтвердить экспертом.
"""
from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.worksheet.datavalidation import DataValidation

FONT = "Arial"
F_BASE = Font(name=FONT, size=10)
F_BOLD = Font(name=FONT, size=10, bold=True)
F_INPUT = Font(name=FONT, size=10, color="0000FF")
F_LINK = Font(name=FONT, size=10, color="008000")
F_HEAD = Font(name=FONT, size=10, bold=True, color="FFFFFF")
F_TITLE = Font(name=FONT, size=14, bold=True)
FILL_HEAD = PatternFill("solid", fgColor="1F3864")
FILL_SECTION = PatternFill("solid", fgColor="D9E2F3")
FILL_FILL = PatternFill("solid", fgColor="FFFF00")
THIN = Side(style="thin", color="BFBFBF")
BORDER = Border(left=THIN, right=THIN, top=THIN, bottom=THIN)
WRAP = Alignment(wrap_text=True, vertical="top")

STATUSES = ["условное допущение", "из примера заказчика", "из радара",
            "из сборщика (ЕИС/ГРЛС)", "из источника (указан)", "расчёт по листу «Патенты»", "подтверждено экспертом"]
RECOMMENDATIONS = ["Включать в разработку", "Лицензировать", "Наблюдать",
                   "Снизить приоритет", "Не включать в разработку"]
DOSSIER_STATUSES = ["Черновик", "На проверке эксперта", "Утверждено экспертом"]
N_YEARS = 15

# ключ: (метка, единица, формат, тип)  тип: t=текст, n=число, s=сценарий (база/пессим./оптим.)
SPEC = [
    ("sec", "Идентификация и патентный статус"),
    ("name", "Препарат (МНН / Latin)", "", "0", "t"),
    ("nosology", "Нозология", "", "0", "t"),
    ("patent_until", "Патент в РФ действует до (год) — по листу «Патенты»", "год", "0", "n"),
    ("patent_holder", "Правообладатель", "", "0", "t"),
    ("patent_source", "Источник патентных данных (№ патента, Роспатент/ЕАПВ, ссылка)", "", "0", "t"),
    ("patent_note", "Вторичные патенты / возможное продление / риски", "", "0", "t"),
    ("launch_lag", "Задержка старта продаж после окончания патента, лет", "лет", "0", "n"),
    ("sales_start", "Старт продаж в РФ (год) = год окончания патента + задержка", "год", "0", "n"),
    ("sec", "1–3. Механизм, эффективность, конкуренты"),
    ("mod_adv", "1) Преимущество МоД", "", "0", "t"),
    ("eff_adv", "2) Преимущество эффективности", "", "0", "t"),
    ("competitors", "3) Конкуренты / разработчики", "", "0", "t"),
    ("sec", "4–6. Особенности производства в России"),
    ("subst", "4) Доступность субстанции", "", "0", "t"),
    ("formulation", "5) Особенности формуляции", "", "0", "t"),
    ("production", "6) Особенности производства", "", "0", "t"),
    ("sec", "7–12. Воронка пациентов (РФ)"),
    ("pool", "7) Пул пациентов нозологии (молекула), пик", "чел.", '#,##0', "s"),
    ("comp_env", "8) Расчётное конкурентное окружение (описание)", "", "0", "t"),
    ("share", "9) Доля нашего лиценз. дженерика (пик)", "%", "0%", "s"),
    ("packs", "11) Упаковок на пациента в год", "уп./пац.", "0.0", "s"),
    ("sec", "13–16. Цена, статусы, каналы, жизненный цикл"),
    ("price", "13) Справедливая цена (дженерик), RUB/уп.", "RUB", '#,##0', "s"),
    ("orphan", "14а) Орфанный перечень", "", "0", "t"),
    ("zhnvlp", "14б) ЖНВЛП", "", "0", "t"),
    ("ch_fed", "14в) Канал: Федеральная льгота (доля)", "%", "0%", "n"),
    ("ch_reg", "14в) Канал: Региональная льгота (доля)", "%", "0%", "n"),
    ("ch_hosp", "14в) Канал: Больница (доля)", "%", "0%", "n"),
    ("ch_krug", "14в) Канал: Круг добра (доля)", "%", "0%", "n"),
    ("ramp", "16) Вывод на пик, лет", "лет", "0", "n"),
    ("plateau", "16) Плато, лет", "лет", "0", "n"),
    ("decline", "16) Снижение после плато, в год", "%/год", "0%", "n"),
    ("sec", "17. Итоговое заключение и утверждение"),
    ("conclusion", "Заключение (текст)", "", "0", "t"),
    ("recommendation", "Рекомендация", "", "0", "t"),
    ("dossier_status", "Статус досье", "", "0", "t"),
    ("expert", "Эксперт (ФИО)", "", "0", "t"),
    ("expert_date", "Дата утверждения (ГГГГ-ММ-ДД)", "", "0", "t"),
]

COND = "по примеру заказчика"
DEFAULTS = {  # значение, статус, источник
    "share": ((0.30, 0.15, 0.45), "условное допущение", "База 30% — как в примере заказчика; пессимист./оптимист. — ×0,5 и ×1,5 (условно)"),
    "ch_fed": (0.50, "из примера заказчика", "Структура каналов из примера карточки заказчика; заменить расчётом по ЕИС/льготным программам"),
    "ch_reg": (0.25, "из примера заказчика", "Там же"),
    "ch_hosp": (0.10, "из примера заказчика", "Там же"),
    "ch_krug": (0.15, "из примера заказчика", "Там же"),
    "launch_lag": (0, "из примера заказчика", "В образце: патент до 2029 → старт продаж 2029 (задержка 0). Уточнить с заказчиком (регистрация, ввод в оборот)"),
    "ramp": (4, "из примера заказчика", "Жизненный цикл из примера: вывод 4 г. → плато 5 г. → снижение ~6%/год"),
    "plateau": (5, "из примера заказчика", "Там же"),
    "decline": (0.06, "из примера заказчика", "Там же"),
    "dossier_status": ("Черновик", "условное допущение", "Меняет эксперт после проверки"),
}

def build(path, data):
    wb = Workbook()
    ws_c, ws_i, ws_r, ws_p, ws_m = (wb.active, wb.create_sheet("Вводные"), wb.create_sheet("Расчёт"),
                                    wb.create_sheet("Патенты"), wb.create_sheet("Методика"))
    ws_c.title = "Карточка"
    addr = write_inputs(ws_i, data)
    write_patents(ws_p, data.get("patents", []))
    write_calc(ws_r, addr)
    write_card(ws_c, addr, ws_r)
    write_method(ws_m)
    if data.get("cohort_rows"):
        ws_cohorts = wb.create_sheet("Когорты")
        ws_cohorts.append([
            "Когорта", "Статус связи", "Исследования", "Проверил", "Дата проверки",
            "Территория", "Год", "Численность", "Нижняя граница", "Верхняя граница",
            "Статус оценки", "Источники", "Обоснование",
        ])
        for row in data["cohort_rows"]:
            ws_cohorts.append(row)
        ws_cohorts.freeze_panes = "B2"
        ws_cohorts.auto_filter.ref = ws_cohorts.dimensions
        for col, width in zip("ABCDEFGHIJKLM", (42, 20, 42, 22, 18, 16, 12, 16, 18, 18, 22, 48, 74)):
            ws_cohorts.column_dimensions[col].width = width
        for cell in ws_cohorts[1]:
            cell.font, cell.fill, cell.alignment = F_BOLD, FILL_SECTION, WRAP
        for row in ws_cohorts.iter_rows(min_row=2):
            for cell in row:
                cell.alignment = WRAP
                if cell.data_type == "f":
                    cell.data_type = "s"
    wb.save(path)


def ref(addr, key, col="C"):
    return "'Вводные'!${}${}".format(col, addr[key])


def write_inputs(ws, data):
    ws["A1"] = "ВВОДНЫЕ ДАННЫЕ"; ws["A1"].font = F_TITLE
    ws["A2"] = ("Легенда: синий шрифт — значение вводится вручную; жёлтая заливка — обязательно заполнить; "
                "чёрный — формула. Меняйте значения здесь: карточка и расчёт пересчитаются сами.")
    ws["A2"].font = F_BASE
    heads = ["№", "Параметр", "Значение / базовый", "Пессимистичный", "Оптимистичный", "Ед.",
             "Источник / обоснование", "Статус", "Проверил (кто, дата)"]
    for i, h in enumerate(heads, 1):
        c = ws.cell(row=4, column=i, value=h)
        c.font, c.fill, c.border, c.alignment = F_HEAD, FILL_HEAD, BORDER, Alignment(wrap_text=True, vertical="center")
    for col, w in zip("ABCDEFGHI", (5, 58, 38, 18, 18, 10, 52, 24, 26)):
        ws.column_dimensions[col].width = w
    addr, row, n = {}, 5, 0
    for spec in SPEC:
        if spec[0] == "sec":
            ws.cell(row=row, column=1, value=spec[1])
            for col in range(1, 10):
                c = ws.cell(row=row, column=col)
                c.fill, c.font = FILL_SECTION, F_BOLD
            row += 1
            continue
        key, label, unit, fmt, kind = spec
        n += 1
        addr[key] = row
        ws.cell(row=row, column=1, value=n)
        ws.cell(row=row, column=2, value=label)
        ws.cell(row=row, column=6, value=unit)
        val = data.get(key, DEFAULTS.get(key, (None,))[0])
        if key == "patent_until" and key not in data:
            val = ('=IF(COUNTIFS(\'Патенты\'!$E$5:$E$24,"Да",\'Патенты\'!$J$5:$J$24,">0")=0,"",'
                   'YEAR(_xlfn.MAXIFS(\'Патенты\'!$J$5:$J$24,\'Патенты\'!$E$5:$E$24,"Да")))')
        if key == "sales_start" and key not in data:
            val = '=IF(C{0}="","",C{0}+C{1})'.format(addr["patent_until"], addr["launch_lag"])
        status = (data.get("_statuses", {}).get(key, data.get("_status")) if key in data
                  else DEFAULTS.get(key, (None, "условное допущение"))[1])
        if key in ("patent_until", "sales_start") and key not in data:
            status = "расчёт по листу «Патенты»"
        source = DEFAULTS.get(key, (None, None, ""))[2] if key not in data else data.get("_src", {}).get(key, "")
        if key == "patent_until" and key not in data:
            source = "Считается по листу «Патенты»: самая поздняя дата окончания среди патентов с отметкой «Учитывать для РФ = Да». Можно заменить вручную"
        if key == "sales_start" and key not in data:
            source = "Год окончания патента + задержка (см. выше). Можно заменить вручную"
        if kind == "s":
            base, pess, opt = val if isinstance(val, (tuple, list)) else (val, None, None)
            vals = [base, pess if pess is not None else "=C{}".format(row), opt if opt is not None else "=C{}".format(row)]
            for col, v in zip((3, 4, 5), vals):
                c = ws.cell(row=row, column=col, value=v)
                c.number_format = fmt
        else:
            c = ws.cell(row=row, column=3, value=val)
            c.number_format = fmt
        for col in range(1, 10):
            ws.cell(row=row, column=col).border = BORDER
            ws.cell(row=row, column=col).alignment = WRAP
            ws.cell(row=row, column=col).font = F_BASE
        for col in (3, 4, 5):
            c = ws.cell(row=row, column=col)
            if c.value is not None and not (isinstance(c.value, str) and c.value.startswith("=")):
                c.font = F_INPUT
            elif isinstance(c.value, str):
                c.font = F_BASE
            if c.value is None and kind in ("n", "s") and col == 3:
                c.fill = FILL_FILL
        if val is None and kind in ("t",) and key in ("name", "nosology", "patent_until", "sales_start"):
            ws.cell(row=row, column=3).fill = FILL_FILL
        if key in ("patent_until", "sales_start", "pool", "price", "packs"):
            if ws.cell(row=row, column=3).value is None:
                ws.cell(row=row, column=3).fill = FILL_FILL
        if key in ("patent_until", "pool", "price", "packs", "competitors", "mod_adv") and val is None:
            status = "условное допущение"
        ws.cell(row=row, column=7, value=source or (data.get("_note") if key == "name" else ""))
        ws.cell(row=row, column=8, value=status or "условное допущение")
        row += 1
    ws.cell(row=row + 1, column=2, value="Проверка: сумма долей каналов = 100%").font = F_BOLD
    chk = ws.cell(row=row + 1, column=3,
                  value='=IF(ROUND({}+{}+{}+{},4)=1,"OK","Проверьте: сумма долей каналов не равна 100%")'.format(
                      *(("C%d" % addr[k]) for k in ("ch_fed", "ch_reg", "ch_hosp", "ch_krug"))))
    chk.font = F_BOLD
    dv1 = DataValidation(type="list", formula1='"' + ",".join(STATUSES) + '"', allow_blank=True)
    dv2 = DataValidation(type="list", formula1='"' + ",".join(RECOMMENDATIONS) + '"', allow_blank=True)
    dv3 = DataValidation(type="list", formula1='"' + ",".join(DOSSIER_STATUSES) + '"', allow_blank=True)
    for dv in (dv1, dv2, dv3):
        ws.add_data_validation(dv)
    dv1.add("H5:H{}".format(row - 1))
    dv2.add("C{}".format(addr["recommendation"]))
    dv3.add("C{}".format(addr["dossier_status"]))
    ws.freeze_panes = "C5"
    return addr


def write_patents(ws, patents):
    ws["A1"] = "ПАТЕНТНЫЙ СТАТУС"; ws["A1"].font = F_TITLE
    ws["A2"] = ("Заполняйте синие ячейки. Дата окончания: если она известна из реестра — впишите в столбец H; "
                "иначе считается как дата подачи + 20 лет + продление (до 5 лет для лекарств, уточнять у патентного поверенного). "
                "Срок для карточки = самая поздняя итоговая дата среди строк с «Учитывать для РФ = Да».")
    ws["A2"].font = F_BASE
    ws["A2"].alignment = WRAP
    ws.merge_cells("A2:M2")
    ws.row_dimensions[2].height = 42
    heads = ["№", "Юрисдикция", "Номер патента / заявки", "Тип", "Учитывать для РФ", "Дата подачи",
             "Продление, лет", "Дата окончания (из источника)", "Дата окончания (расчётная)",
             "Дата окончания (итог)", "Источник (реестр, ссылка)", "Статус", "Проверил (кто, дата)"]
    for i, h in enumerate(heads, 1):
        c = ws.cell(row=4, column=i, value=h)
        c.font, c.fill, c.border, c.alignment = F_HEAD, FILL_HEAD, BORDER, Alignment(wrap_text=True, vertical="center")
    ws.row_dimensions[4].height = 40
    for col, w in zip("ABCDEFGHIJKLM", (5, 12, 26, 22, 14, 14, 12, 18, 18, 16, 40, 24, 24)):
        ws.column_dimensions[col].width = w
    import datetime as _dt
    for k in range(20):
        r = 5 + k
        ws.cell(row=r, column=1, value=k + 1)
        ws.cell(row=r, column=9, value='=IF(F{0}="","",EDATE(F{0},12*(20+N(G{0}))))'.format(r))
        ws.cell(row=r, column=10, value='=IF(H{0}<>"",H{0},I{0})'.format(r))
        for col in (6, 8, 9, 10):
            ws.cell(row=r, column=col).number_format = "yyyy-mm-dd"
        for col in range(1, 14):
            c = ws.cell(row=r, column=col)
            c.border, c.alignment = BORDER, WRAP
            c.font = F_BASE if col in (1, 9, 10) else F_INPUT
    for k, p in enumerate(patents[:20]):
        r = 5 + k
        vals = {2: p.get("jur"), 3: p.get("no"), 4: p.get("type"), 5: p.get("count"), 7: p.get("ext"),
                11: p.get("src"), 12: p.get("status"), 13: p.get("by")}
        for col, v in vals.items():
            if v is not None:
                ws.cell(row=r, column=col, value=v)
        for col, key in ((6, "filing"), (8, "expiry")):
            if p.get(key):
                ws.cell(row=r, column=col, value=_dt.date(*p[key]))
    for formula, rng in (('"RU,EA,WO,US,EP,JP,CN"', "B5:B24"),
                         ('"Соединение,Композиция,Полиморф / соль,Способ получения,Показание / применение,Другое"', "D5:D24"),
                         ('"Да,Нет"', "E5:E24"), ('"0,1,2,3,4,5"', "G5:G24"),
                         ('"из источника (указан),расчётная оценка,подтверждено экспертом"', "L5:L24")):
        dv = DataValidation(type="list", formula1=formula, allow_blank=True)
        ws.add_data_validation(dv)
        dv.add(rng)
    ws["A26"] = ("Важно: срок для РФ определяют РФ-патент или евразийский (EA) патент, действующий в РФ. Патенты США/ЕС/Японии/Китая "
                 "приведены для ориентира (отметка «Нет»). Патентный статус подтверждает эксперт по правам.")
    ws["A26"].font = Font(name=FONT, size=9, italic=True)
    ws["A26"].alignment = WRAP
    ws.merge_cells("A26:M26")
    ws.row_dimensions[26].height = 32
    ws.freeze_panes = "C5"


def write_calc(ws, addr):
    A = lambda k, c="C": ref(addr, k, c)
    ws["A1"] = "РАСЧЁТ"; ws["A1"].font = F_TITLE
    ws["A2"] = "Все ячейки — формулы. Исходные значения берутся с листа «Вводные»."; ws["A2"].font = F_BASE
    for i, h in enumerate(["", "Показатель", "Пессимистичный", "Базовый", "Оптимистичный"], 1):
        c = ws.cell(row=4, column=i, value=h)
        c.font, c.fill, c.border = F_HEAD, FILL_HEAD, BORDER
    rows = [
        ("Пул пациентов, пик, чел.", "pool", "#,##0"),
        ("Доля нашего лиценз. дженерика", "share", "0%"),
        ("Упаковок на пациента в год", "packs", "0.0"),
        ("Цена, RUB/уп.", "price", "#,##0"),
    ]
    r = 5
    for label, key, fmt in rows:
        ws.cell(row=r, column=2, value=label)
        for col, src in zip((3, 4, 5), ("D", "C", "E")):
            c = ws.cell(row=r, column=col, value="=" + A(key, src))
            c.number_format, c.font = fmt, F_LINK
        r += 1
    calc = [
        ("Наши пациенты на пике, чел.", "={c}5*{c}6", "#,##0.0"),
        ("Упаковок в год на пике", "={c}9*{c}7", "#,##0"),
        ("Пиковые продажи, RUB", "={c}10*{c}8", "#,##0"),
        ("Пиковые продажи, млн RUB", "={c}11/1000000", "#,##0.0"),
    ]
    for label, f, fmt in calc:
        ws.cell(row=r, column=2, value=label)
        for col in "CDE":
            c = ws["{}{}".format(col, r)]
            c.value, c.number_format, c.font = f.format(c=col), fmt, F_BASE
        r += 1
    for rr in range(4, r):
        for col in range(2, 6):
            ws.cell(row=rr, column=col).border = BORDER
    ws["B13"] = "Лет до старта продаж (от текущего года)"
    ws["D13"] = '=IF(ISNUMBER({0}),{0}-YEAR(TODAY()),"")'.format(A("sales_start"))
    ws["D13"].number_format = "0"
    ws["D13"].font = F_LINK
    # годовой прогноз
    ws["B14"] = "Годовой прогноз продаж по жизненному циклу, млн RUB"; ws["B14"].font = F_BOLD
    heads = ["Год №", "Год", "Коэффициент к пику", "Пессимистичный", "Базовый", "Оптимистичный"]
    for i, h in enumerate(heads, 1):
        c = ws.cell(row=15, column=i, value=h)
        c.font, c.fill, c.border = F_HEAD, FILL_HEAD, BORDER
    ramp, plateau, decline, start = A("ramp"), A("plateau"), A("decline"), A("sales_start")
    first = 16
    for t in range(1, N_YEARS + 1):
        rr = first + t - 1
        ws.cell(row=rr, column=1, value=t)
        ws.cell(row=rr, column=2, value="={}+A{}-1".format(start, rr)).number_format = "0"
        ws.cell(row=rr, column=3, value=("=IF(A{r}<=MAX({ramp},1),A{r}/MAX({ramp},1),"
                                         "IF(A{r}<=MAX({ramp},1)+{pl},1,(1-{d})^(A{r}-MAX({ramp},1)-{pl})))")
                .format(r=rr, ramp=ramp, pl=plateau, d=decline)).number_format = "0.00"
        for col, src in zip("DEF", "CDE"):
            ws["{}{}".format(col, rr)] = "=$C{}*{}$12".format(rr, src)
            ws["{}{}".format(col, rr)].number_format = "#,##0.0"
        for col in range(1, 7):
            ws.cell(row=rr, column=col).border = BORDER
            ws.cell(row=rr, column=col).font = F_BASE
    last = first + N_YEARS - 1
    tot = last + 1
    ws.cell(row=tot, column=2, value="Итого за период")
    ws.cell(row=tot + 1, column=2, value="Пик (макс.)")
    for col in "DEF":
        ws["{}{}".format(col, tot)] = "=SUM({0}{1}:{0}{2})".format(col, first, last)
        ws["{}{}".format(col, tot + 1)] = "=MAX({0}{1}:{0}{2})".format(col, first, last)
        for rr in (tot, tot + 1):
            ws["{}{}".format(col, rr)].number_format = "#,##0.0"
            ws["{}{}".format(col, rr)].font = F_BOLD
    ws.cell(row=tot, column=2).font = ws.cell(row=tot + 1, column=2).font = F_BOLD
    # каналы
    cr = tot + 4
    ws.cell(row=cr - 1, column=2, value="Разбивка пиковых продаж (базовый) по каналам закупок").font = F_BOLD
    for i, h in enumerate(["", "Канал", "Доля", "Млн RUB"], 1):
        c = ws.cell(row=cr, column=i, value=h)
        c.font, c.fill, c.border = F_HEAD, FILL_HEAD, BORDER
    for i, (k, name) in enumerate((("ch_fed", "Федеральная льгота"), ("ch_reg", "Региональная льгота"),
                                   ("ch_hosp", "Больница"), ("ch_krug", "Круг добра")), 1):
        rr = cr + i
        ws.cell(row=rr, column=2, value=name)
        ws.cell(row=rr, column=3, value="=" + A(k)).number_format = "0%"
        ws.cell(row=rr, column=3).font = F_LINK
        ws.cell(row=rr, column=4, value="=C{}*$D$12".format(rr)).number_format = "#,##0.0"
        for col in range(2, 5):
            ws.cell(row=rr, column=col).border = BORDER
    ws.cell(row=cr + 5, column=2, value="Итого").font = F_BOLD
    ws.cell(row=cr + 5, column=3, value="=SUM(C{}:C{})".format(cr + 1, cr + 4)).number_format = "0%"
    ws.cell(row=cr + 5, column=4, value="=SUM(D{}:D{})".format(cr + 1, cr + 4)).number_format = "#,##0.0"
    for col, w in zip("ABCDEF", (8, 52, 20, 20, 20, 20)):
        ws.column_dimensions[col].width = w
    for row in ws.iter_rows(min_row=4):
        for c in row:
            if c.value is not None and c.font.name != FONT:
                c.font = F_BASE


def write_card(ws, addr, calc_ws):
    A = lambda k, c="C": ref(addr, k, c)
    txt = lambda k: '=IF({0}="","—",{0})'.format(A(k))
    ws.column_dimensions["A"].width = 2
    ws.column_dimensions["B"].width = 50
    ws.column_dimensions["C"].width = 78
    ws["B1"] = "КАРТОЧКА ПРЕПАРАТА"; ws["B1"].font = F_TITLE
    ws["B2"] = txt("name"); ws["B2"].font = Font(name=FONT, size=12, bold=True, color="008000")
    ws["B3"] = '="Нозология: "&{}&"   |   Старт продаж в РФ: "&IF({}="","—",{})'.format(A("nosology"), A("sales_start"), A("sales_start"))
    ws["B4"] = ('="Патент до "&IF({0}="","—",{0})&" г"&IF(ISNUMBER({1})," | лет до старта продаж: "&({1}-YEAR(TODAY())),"")'
                .format(A("patent_until"), A("sales_start")))
    for r in (3, 4):
        ws["B{}".format(r)].font = F_LINK
    S = "Расчёт"
    rows = [
        (5, "sec", "1–3. Механизм, эффективность, конкуренты"),
        (6, "1) Преимущество МоД", txt("mod_adv"), None),
        (7, "2) Преимущество эффективности", txt("eff_adv"), None),
        (8, "3) Конкуренты / разработчики", txt("competitors"), None),
        (9, "sec", "4–6. Особенности производства в России"),
        (10, "4) Доступность субстанции", txt("subst"), None),
        (11, "5) Особенности формуляции", txt("formulation"), None),
        (12, "6) Особенности производства", txt("production"), None),
        (14, "sec", "7–12. Воронка пациентов (РФ)"),
        (15, "7) Пул пациентов нозологии (молекула), пик", "='{}'!D5".format(S), '#,##0 "чел."'),
        (16, "8) Расчётное конкурентное окружение", txt("comp_env"), None),
        (17, "9) Доля нашего лиценз. дженерика (пик, базовый)", "='{}'!D6".format(S), "0%"),
        (18, "10) Наши пациенты на пике (базовый)", "=ROUND('{}'!D9,0)".format(S), '#,##0 "чел."'),
        (19, "11) Упаковок на пациента в год", "='{}'!D7".format(S), "0.0"),
        (20, "12) Упаковок в год на пике (базовый)", "=ROUND('{}'!D10,0)".format(S), '#,##0 "уп."'),
        (21, "sec", "13–16. Цена, статусы, каналы, продажи, жизненный цикл"),
        (22, "13) Справедливая цена (дженерик), RUB/уп.", "='{}'!D8".format(S), '#,##0 "RUB"'),
        (23, "14а) Орфанный перечень", txt("orphan"), None),
        (24, "14б) ЖНВЛП", txt("zhnvlp"), None),
        (25, "14в) Каналы закупок",
         '="Федеральная льгота: "&ROUND({}*100,0)&"%; Региональная льгота: "&ROUND({}*100,0)&"%; Больница: "&ROUND({}*100,0)&"%; Круг добра: "&ROUND({}*100,0)&"%"'
         .format(A("ch_fed"), A("ch_reg"), A("ch_hosp"), A("ch_krug")), None),
        (26, "15) Диапазон пиковых продаж, млн RUB",
         "=ROUND('{0}'!C12,0)&\" – \"&ROUND('{0}'!D12,0)&\" – \"&ROUND('{0}'!E12,0)&\" (пессим./базовый/оптим.)\"".format(S), None),
        (27, "16) Жизненный цикл",
         '="Вывод "&{}&" г. → плато "&{}&" г. → снижение ~"&ROUND({}*100,0)&"%/год"'.format(A("ramp"), A("plateau"), A("decline")), None),
        (28, "sec", "17. Итоговое заключение"),
        (29, "Заключение и рекомендация",
         '=IF({0}="","—",{0})&" Рекомендация: "&IF({1}="","—",LOWER({1}))&"."'.format(A("conclusion"), A("recommendation")), None),
        (31, "sec", "Утверждение экспертом"),
        (32, "Статус досье", txt("dossier_status"), None),
        (33, "Эксперт (ФИО)", txt("expert"), None),
        (34, "Дата утверждения", txt("expert_date"), None),
    ]
    for r in rows:
        row = r[0]
        if r[1] == "sec":
            ws.cell(row=row, column=2, value=r[2])
            for col in (2, 3):
                c = ws.cell(row=row, column=col)
                c.fill, c.font = FILL_HEAD, F_HEAD
            continue
        _, label, formula, fmt = r
        ws.cell(row=row, column=2, value=label).font = F_BOLD
        c = ws.cell(row=row, column=3, value=formula)
        c.font, c.alignment = F_LINK, WRAP
        if fmt:
            c.number_format = fmt
        for col in (2, 3):
            ws.cell(row=row, column=col).border = BORDER
        ws.cell(row=row, column=2).alignment = WRAP
        if row in (6, 7, 8, 10, 11, 16, 29):
            ws.row_dimensions[row].height = 42
    ws["B36"] = ("Желтые ячейки на листе «Вводные» — обязательные к заполнению. Статус каждого значения "
                 "(условное допущение / из источника / подтверждено экспертом) указан там же. "
                 "Расчёты — на листе «Расчёт», методика — на листе «Методика».")
    ws["B36"].font = Font(name=FONT, size=9, italic=True)
    ws["B36"].alignment = WRAP
    ws.merge_cells("B36:C36")
    ws.row_dimensions[36].height = 38


def write_method(ws):
    ws["A1"] = "МЕТОДИКА: как считается каждое поле и откуда брать данные"; ws["A1"].font = F_TITLE
    rows = [
        ("Поле карточки", "Как считается / что вводить", "Где брать данные (источники)"),
        ("Нозология, механизм, конкуренты (1–3)", "Текст. Конкуренты — препараты той же клинической когорты и линии (результат этапа 2 и сборщика конкурентов).", "Радар (ClinicalTrials.gov), cohort_map.csv, competitor_collector, публикации, справочник заказчика."),
        ("4–6. Субстанция, формуляция, производство", "Текст: доступность субстанции и поставщиков, регуляторный статус площадки, особенности формы, требования к площадке в РФ.", "Данные производителя субстанции, инспекции FDA/EMA, патентные и технологические документы, экспертная оценка."),
        ("7) Пул пациентов нозологии, пик", "Число пациентов в РФ в клинической когорте на пике. Формула воронки: N = N0 × доля с тестом × доля с нужным вариантом × доля по критериям; старты = N × доступ × приверженность. Нельзя умножать всех пациентов с диагнозом на цену.", "Эпидемиология РФ (сборник МНИОИ им. Герцена под ред. Каприна, табл. 51, 94), регистры, клинические рекомендации; этап 2."),
        ("9) Доля лиценз. дженерика (пик)", "Доля нашего препарата среди пациентов когорты на пике. Три значения: пессимистичный, базовый, оптимистичный.", "Экспертная оценка, число конкурентов в когорте, опыт запуска дженериков; в примере заказчика базовая доля 30%."),
        ("10) Наши пациенты на пике", "Формула: пул пациентов × доля.", "Формула."),
        ("11) Упаковок на пациента в год", "Формула: (курсов или циклов в год) × (упаковок на курс/цикл) с учётом приверженности (retention).", "Инструкция препарата (режим дозирования), размер упаковки; кривая времени до прекращения терапии вместо PFS."),
        ("12) Упаковок в год на пике", "Формула: наши пациенты × упаковок на пациента в год.", "Формула."),
        ("13) Справедливая цена, RUB/уп.", "Цена нетто дженерика за упаковку. Ориентиры: предельные цены ЖНВЛП, медиана цены контрактов ЕИС (сопоставимые МНН и дозировки), скидка к оригинатору.", "Реестр предельных цен, ЕИС (контракты и отгрузки), данные сборщика конкурентов."),
        ("14а–в. Орфанный перечень, ЖНВЛП, каналы закупок", "Текст и доли каналов (сумма = 100%): федеральная льгота, региональная льгота, больница, Круг добра.", "Перечни Минздрава, программы льготного обеспечения, ЕИС по регионам."),
        ("15) Диапазон пиковых продаж, млн RUB", "Формула: упаковок в год на пике × цена ÷ 1 000 000, для трёх сценариев.", "Лист «Расчёт»."),
        ("16) Жизненный цикл", "Вывод на пик N лет (линейно) → плато M лет → снижение d% в год. Годовой прогноз — на листе «Расчёт».", "Типичные кривые аналогов, опыт заказчика; в примере: 4 → 5 → 6%/год."),
        ("Патентный статус", "Лист «Патенты»: по каждому патенту юрисдикция, тип, дата подачи, продление и дата окончания. Срок для РФ = самая поздняя дата среди патентов, отмеченных «Учитывать для РФ». Если дата окончания неизвестна: дата подачи + 20 лет + продление (до 5 лет для лекарств). Модель: лицензионный дженерик выходит ПОСЛЕ окончания патента, старт продаж = год окончания + задержка (в примере: патент до 2029 → старт 2029).", "Роспатент, ЕАПВ; для зарубежных территорий: WIPO Patentscope, Espacenet, J-PlatPat, CNIPA. Проверяет эксперт по правам."),
        ("17. Заключение", "Вывод по клинической перспективности, размеру и доступности рынка, конкурентам, правам и производству. Рекомендация: включать в разработку / лицензировать / наблюдать / снизить приоритет / не включать.", "Результат оценки по предыдущим полям, утверждает эксперт."),
        ("Статус значений", "Каждое число имеет статус: условное допущение, из примера заказчика, из радара, из сборщика, из источника, подтверждено экспертом. Допущения нельзя выдавать за наблюдения.", "Лист «Вводные», столбец «Статус»."),
    ]
    for i, row in enumerate(rows, 3):
        for j, v in enumerate(row, 1):
            c = ws.cell(row=i, column=j, value=v)
            c.alignment, c.border = WRAP, BORDER
            c.font = F_HEAD if i == 3 else F_BASE
            if i == 3:
                c.fill = FILL_HEAD
    for col, w in zip("ABC", (38, 80, 62)):
        ws.column_dimensions[col].width = w
