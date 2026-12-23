"""Guess columns from headers and live catalogue overlap. Ambiguity must stay visible."""

import re
from collections import Counter, defaultdict
from decimal import Decimal
from statistics import median

from .numbers import key, norm, number
from .relations import price_roles

IDENTITY = ("barcode", "sku", "title")
PRICES = ("retail", "buy")
EXTRA_FIELDS = ("comment", "critical_amount", "desired_amount")
NEW_FIELDS = tuple("new_" + k for k in IDENTITY)
EDITABLE = (*PRICES, *IDENTITY, *EXTRA_FIELDS)
FIELDS = (*IDENTITY, *PRICES, "qty", *EXTRA_FIELDS, *NEW_FIELDS)
LABELS = {
    "barcode": "Штрихкод",
    "sku": "Артикул",
    "title": "Название",
    "retail": "Цена продажи",
    "buy": "Себестоимость",
    "qty": "Количество",
    "comment": "Комментарий",
    "critical_amount": "Критичный остаток",
    "desired_amount": "Желаемый остаток",
    "new_title": "Новое название",
    "new_sku": "Новый артикул",
    "new_barcode": "Новый штрихкод",
}
FOOTER = re.compile(
    r"^(?:всего(?: наименований)?|итого|сумма (?:к оплате|заказа)|в том числе|(?:sub)?total(?=$|[\s:,.–—-]+(?:amount\b|price\b|cost\b|due\b|incl\b|excl\b|vat\b|sum\b|with\b|without\b|items?\b|руб\b|\d|[₽$€]|$))|ндс|стоимость заказа|к оплате|отпустил|получатель|поставщик|примечание|директор)(?:\b|:)"
)
BAR = re.compile(r"(?:\bштрих\s*код|\bбар\s*код|\bbar\s*code|\bean(?:\s*13|\s*8)?\b|\bgtin\b|\bupc\b)")
SKU = re.compile(
    r"(?:\bарт(?:икул\w*)?\b|\bart(?:icle)?\b|\bsku\b|\bкод (?:товара|номенклатуры|поставщика|продукции)\b|\bноменклатурный номер\b)"
)
TITLE = re.compile(r"(?:\bнаименован\w*|\bназвани\w*|\btitle\b|\bproduct name\b|\bноменклатура\b|\bname\b)")
QTY = re.compile(
    r"(?:\bкол(?:ичество\w*| во| во ед)\b|\bколич\w*|\bколво\b|\bquantity\b|\bqty\b|\bзаказ(?:ано|ать)?\b|\bк получению\b)"
)
BUY = re.compile(
    r"(?:себест\w*|закуп\w*|\bвходн\w*|оптов\w*|\bопт\b|дилер\w*|для (?:салон\w*|партнер\w*|мастер\w*)|поставщик\w*|actual cost|purchase|buy price|приходн\w*)"
)
RETAIL = re.compile(
    r"(?:ррц|мрц|рекоменд\w*|розни\w*|ритейл|retail|продаж\w*|для клиент\w*|selling price|rrp|прайс для клиент\w*)"
)
BAD_PRICE = re.compile(
    r"(?:\bитого\b|сумм\w*|\bндс \d|\bостат\w*|\bскидк\w* (?:руб|проц)|\bнаценк\w*|\bразниц\w*|\bколич\w*|\bвес\b)"
)
MATCHING_COLS = 350


def column_name(i):
    name = ""
    i = int(i) + 1
    while i:
        i, r = divmod(i - 1, 26)
        name = chr(r + 65) + name
    return name


def header_text(text):
    return re.sub(r"[^a-zа-я0-9]+", " ", norm(text)).strip()


def keywords(text, kind="price", yc=False):
    s = header_text(text)
    if not s or len(s) > 135:
        return {}
    if re.search(
        r"название в чеке|в единице|ед изм|шт в|название категории|category name|\bunit (?:short )?title\b|\bединица измерения\b",
        s,
    ):
        return {}
    if kind == "price":
        if s in ("комментарий", "комментарий к товару", "comment"):
            return {"comment": 100}
        if s in ("критический остаток", "критичный остаток", "critical amount"):
            return {"critical_amount": 100}
        if s in ("желаемый остаток", "desired amount"):
            return {"desired_amount": 100}
        if re.search(r"\b(?:нов[а-я]+|new)\b", s):
            for pattern, field in ((BAR, "barcode"), (SKU, "sku"), (TITLE, "title")):
                if pattern.search(s):
                    return {"new_" + field: 100}
    if BAR.search(s):
        return {"barcode": 100}
    if SKU.search(s):
        return {"sku": 100}
    if s in ("код", "код тмц", "code", "product code", "id поставщика"):
        return {"sku": 62}
    if TITLE.search(s):
        return {"title": 100}
    if s in (
        "товар",
        "товары",
        "продукция",
        "продукт",
        "описание",
        "позиция",
        "материал",
        "product",
        "item",
        "description",
    ):
        return {"title": 77}
    if QTY.search(s) or s in ("шт", "ед шт", "кол", "кол во шт", "amount"):
        return {"qty": 96 if s != "шт" else 60}
    if BAD_PRICE.search(s):
        return {}
    if s in ("unit actual cost", "unit actual cost format", "цена списания"):
        return {}
    if s == "cost":
        return {"retail": 100} if yc else {"buy": 85}
    if BUY.search(s):
        return {"buy": 105}
    if "округл" in s:
        return {"retail": 81}
    if RETAIL.search(s):
        return {"retail": 105}
    if "цена с ндс" in s:
        return {"buy": 89}
    if "цен" in s and ("без ндс" in s or "до скидки" in s or "старая" in s):
        return {"buy": 48}
    if re.search(r"\b(?:цена\w*|цену|стоимость|прайс|price)\b", s) and not re.search(
        "валют|общая|закупки партии|заказа|всего", s
    ):
        if "за ед" in s or "за шт" in s or "со скидкой" in s:
            return {"buy": 84}
        return {"buy" if kind == "receipt" else "retail": 72}
    return {}


def header_candidate(row, kind):
    # In a YCLIENTS export cost is retail. In an English supplier sheet "cost / price" means buy / sell.
    titles = {header_text(s) for s in row.values()}
    yc = bool({"actual cost", "good id", "salon id", "unit id"} & titles) or (
        "cost" in titles and "price" not in titles
    )
    scores = {i: keywords(s, kind, yc) for i, s in row.items()}
    keys = {k for d in scores.values() for k in d}
    if sum(bool(re.fullmatch(r"\d+(?:[.,]\d+)?", v)) for v in row.values()) >= max(2, len(row) // 2):
        return {}, 0
    if not (keys & set(IDENTITY)) and not (keys & set(PRICES) and "qty" in keys):
        return {}, 0
    score = sum(max(d.values(), default=0) for d in scores.values()) + len(keys) * 35
    if not keys.intersection(PRICES):
        score -= 50
    if "buy" not in keys and any(v.get("retail", 0) >= 100 for v in scores.values()):
        for i, v in scores.items():
            if v.get("retail") == 72:
                scores[i] = {"buy": 82}
    return {i: d for i, d in scores.items() if d}, score


def headers(tab, row_number):
    by_row = dict(tab["rows"])
    values = dict(by_row.get(row_number, {}))
    # Expand horizontal headings for the header area only. Never copy identifiers or numbers into data rows.
    for r1, c1, r2, c2 in tab.get("merges", []):
        if not (r1 <= row_number <= r2 + 1 and r1 >= row_number - 3):
            continue
        top = by_row.get(r1, {}).get(str(c1), "")
        if not top or c2 - c1 > 10:
            continue
        for c in range(c1, c2 + 1):
            col = str(c)
            if r2 >= row_number:
                values.setdefault(col, top)
            elif values.get(col) and (
                header_text(top) in ("цена", "цены", "стоимость", "количество", "товар") or keywords(top)
            ):
                values[col] = f"{top} {values[col]}"
    return values


class Index:
    def __init__(self, items):
        self.items = {i["id"]: i for i in items}
        self.by = {k: defaultdict(set) for k in IDENTITY}
        self.loose = defaultdict(set)
        for i in items:
            for field in IDENTITY:
                val = key(i.get(field, ""), field)
                if val:
                    self.by[field][val].add(i["id"])
                    if field == "title":
                        self.loose[re.sub(r"[\W_]+", "", val)].add(i["id"])

    def find(self, row):
        matches = {}
        for f in IDENTITY:
            candidates = self.by[f].get(key(row.get(f), f))
            if candidates:
                matches[f] = candidates
        if not matches:
            loose = re.sub(r"[\W_]+", "", key(row.get("title"), "title"))
            if len(loose) > 5 and loose in self.loose:
                return (
                    None,
                    "similar",
                    sorted(self.loose[loose])[:12],
                    "Похожее название. Выберите карточку вручную.",
                )
            return None, "", [], "Совпадений нет."
        all_ids = set.union(*matches.values())
        common = set.intersection(*matches.values())
        method = next(iter(matches))
        if not common:
            return None, "conflict", sorted(all_ids)[:12], "Признаки указывают на разные товары."
        if len(common) > 1:
            return None, method, sorted(common)[:12], "Совпадение с несколькими карточками."
        chosen = self.items[next(iter(common))]
        if any(len(ids) > 1 for ids in matches.values()) and not any(
            len(matches.get(f, ())) == 1 for f in ("barcode", "sku")
        ):
            return chosen, method, sorted(all_ids)[:12], "Повторяющийся код. Сверьте карточку."
        for f in ("barcode", "sku"):
            left, right = key(row.get(f), f), key(chosen.get(f), f)
            if left and right and left != right:
                return chosen, method, sorted(all_ids)[:12], f"{LABELS[f]} отличается от карточки."
        if method == "title":
            return chosen, method, sorted(all_ids)[:12], "Совпало только название. Сверьте товар и объём."
        return chosen, method, [], ""


def guess(tab, index, kind):
    rows = tab["rows"]
    best = 0
    start = 0
    headings = {}
    candidates = {}
    for n, values in rows[:250]:
        data, score = header_candidate(values, kind)
        if score > best and score >= 155:
            start = n
            headings = values
            candidates = data
            best = score
    if start:
        headings = headers(tab, start)
        candidates, _ = header_candidate(headings, kind)
        # Two-line headers with identity columns merged vertically.
        if len(candidates) < 4:
            second = headers(tab, start + 1)
            combined, s2 = header_candidate(second, kind)
            if s2 > best and any(set(v) & set(PRICES) for v in combined.values()):
                start += 1
                candidates = combined
                headings = second
                best = s2
    data = [r for n, r in rows if n > start and len(r) >= 2][:MATCHING_COLS]
    columns = defaultdict(list)
    for r in data:
        for i, val in r.items():
            if val and not val.startswith("⚠"):
                columns[i].append(val)
    votes = defaultdict(list)
    rates = defaultdict(dict)
    for i, words in candidates.items():
        for field, w in words.items():
            votes[field].append((w, i))
    for i, vals in columns.items():
        for field in IDENTITY:
            hits = sum(key(v, field) in index.by[field] for v in vals)
            rates[field][i] = hits
            ratio = hits / len(vals)
            if hits >= min(3, len(data)) and ratio >= 0.15:
                base = candidates.get(i, {}).get(field, 0)
                if i in candidates and not base:
                    continue
                votes[field].append((max(base, 72) + min(55, int(60 * ratio)) + min(hits, 25), i))
        if i not in candidates and vals:
            barcodes = sum(bool(re.fullmatch(r"\d{12,14}", v)) for v in vals)
            if barcodes / max(len(data), 1) > 0.6:
                votes["barcode"].append((54, i))
            if sum(len(v) >= 7 and bool(re.search("[а-яА-Яa-zA-Z]", v)) for v in vals) > len(data) * 0.45:
                votes["title"].append((min(50, 20 + int(median(len(v) for v in vals))), i))
    mapping = {}
    unsure = set()
    used = set()
    for field in (*EXTRA_FIELDS, *NEW_FIELDS, "barcode", "sku", "title", "buy", "retail", "qty"):
        choices = {}
        for w, i in votes[field]:
            if i not in used:
                choices[i] = max(w, choices.get(i, 0))
        options = sorted(choices, key=lambda i: (-choices[i], int(i)))
        if options:
            col = options[0]
            mapping[field] = col
            used.add(col)
            if choices[col] < 65 or (
                len(options) > 1
                and choices[options[1]] >= choices[col] - 4
                and any(r.get(col) != r.get(options[1]) for r in data)
            ):
                unsure.add(field)
    # A short alphanumeric identifier in an unlabelled table is a suggestion, not proof.
    if "sku" not in mapping and not start:
        for i, vals in sorted(columns.items(), key=lambda pair: int(pair[0])):
            if i in used or len(vals) < max(1, len(data) // 2):
                continue
            if (
                len(set(vals)) >= len(vals) * 0.45
                and sum(bool(re.fullmatch(r"(?=.*[A-Za-zА-Яа-я])[\w./-]{2,28}", v)) for v in vals)
                > len(vals) * 0.70
            ):
                mapping["sku"] = i
                unsure.add("sku")
                used.add(i)
                break
    # In supplier files "Цена" can be the incoming price. Compare unchanged and
    # near-unchanged values before proposing its meaning. Always ask if ambiguous.
    if (
        kind == "price"
        and "retail" in mapping
        and "buy" not in mapping
        and candidates.get(mapping["retail"], {}).get("retail") == 72
    ):
        distances = {"buy": [], "retail": []}
        for row in data:
            active, _, _, reason = index.find({f: row.get(mapping.get(f)) for f in IDENTITY})
            price = number(row.get(mapping["retail"]))
            if not active or not price or reason:
                continue
            for field in PRICES:
                old = number(active.get(field))
                if old:
                    distances[field].append(abs(Decimal(price) / Decimal(old) - 1))
        confidence = {f: median(ds) if len(ds) >= 3 else Decimal(10) for f, ds in distances.items()}
        if confidence["buy"] <= Decimal(".2") and confidence["retail"] > confidence["buy"] + Decimal(".12"):
            mapping["buy"] = mapping.pop("retail")
            if "retail" in unsure:
                unsure.remove("retail")
                unsure.add("buy")
        elif confidence["retail"] > Decimal(".2") or confidence["buy"] <= confidence["retail"] + Decimal(
            ".12"
        ):
            unsure.add("retail")
    note = ""
    if tab.get("relations") or not start or len(set(mapping) & set(PRICES)) < 2:
        potential = set(columns) - {mapping[f] for f in (*IDENTITY, "qty") if f in mapping}
        cost, original, rounded = price_roles(tab, data, potential)
        if original:
            if cost and ("buy" not in mapping or not start):
                mapping["buy"] = cost
                unsure.add("buy")
            if rounded and mapping.get("buy") in {rounded, original} and not cost:
                mapping.pop("buy", None)
                unsure.discard("buy")
            if original != mapping.get("buy") and (rounded or "retail" not in mapping):
                if not start or mapping.get("retail") in (None, original, rounded):
                    mapping["retail"] = original
                    unsure.add("retail")
            if rounded:
                note = f"Столбец {column_name(rounded)} содержит округлённые цены из {column_name(original)}. Для продажи предложена исходная цена. Можно выбрать округлённую."
            elif cost:
                note = f"Столбец {column_name(original)} рассчитан из {column_name(cost)}. Проверьте закупочную и розничную цену."
    if "retail" not in mapping and "buy" not in mapping:
        # Without semantic headers these are suggestions, never ready for bulk execution.
        available = []
        for i, vals in columns.items():
            if i in used or len(vals) < max(1, len(data) // 12):
                continue
            nums = [Decimal(q) for v in vals if (q := number(v))]
            if len(nums) / len(vals) < 0.70 or median(nums) < 2:
                continue
            if (
                len(nums) >= 4
                and all(b == a + 1 for a, b in zip(nums, nums[1:], strict=False))
                and len(columns) > 2
            ):
                continue
            # A second near-unique code column is common next to an article.
            if (
                len(vals) >= 12
                and len(set(vals)) > len(vals) * 0.82
                and len(nums) < len(vals) * 0.97
                and rates["sku"].get(i, 0) >= 3
            ):
                continue
            if any(
                k in header_text(headings.get(i, ""))
                for k in ("код", "номер", " id", "сумм", "вес", "объем", "остаток", "итого")
            ):
                continue
            available.append((i, median(nums), len(nums)))
        if available:
            # Price columns are often adjacent. Use overlap with known prices where possible.
            hints = Counter()
            for row in data:
                selected, _, _, _ = index.find({f: row.get(mapping.get(f)) for f in IDENTITY})
                if selected:
                    for col, _, _ in available:
                        val = number(row.get(col))
                        for fld in PRICES:
                            if val and val == selected.get(fld):
                                hints[col, fld] += 1
            for (col, fld), cnt in hints.most_common():
                if cnt >= 2 and fld not in mapping and col not in used:
                    mapping[fld] = col
                    used.add(col)
                    unsure.add(fld)
            if not set(mapping) & set(PRICES):
                ranked = sorted(available, key=lambda a: (-a[2], -int(a[0])))[:2]
                ranked.sort(key=lambda a: a[1], reverse=True)
                if len(ranked) == 2:
                    mapping["buy"] = ranked[1][0]
                    mapping["retail"] = ranked[0][0]
                    unsure.update(PRICES)
                else:
                    field = "retail" if kind == "price" else "buy"
                    mapping[field] = ranked[0][0]
                    unsure.add(field)
            if kind == "price" and len(set(mapping) & set(PRICES)) == 1 and len(available) == 2:
                other = next((c for c, _, _ in available if c not in set(mapping.values())), None)
                if other is not None:
                    field = "buy" if "retail" in mapping else "retail"
                    mapping[field] = other
                    unsure.add(field)
    if "retail" in mapping and "buy" not in mapping and kind == "receipt":
        mapping["buy"] = mapping.pop("retail")
        unsure.discard("retail")
        unsure.add("buy")
    if kind == "price":
        mapping.pop("qty", None)
        unsure.discard("qty")
    if not set(mapping) & set(IDENTITY):
        unsure.add("sku")
    if not set(mapping) & set(PRICES):
        if kind == "receipt":
            unsure.add("buy")
        elif len(mapping) < 2:
            unsure.add("retail")
    if kind == "receipt" and "qty" not in mapping:
        unsure.add("qty")
    # Keep headerless title/identifier guesses reviewable, even for perfect matches.
    if not start:
        unsure.update(mapping)
    cols = []
    for i in sorted(set(columns) | set(headings) | {j for _, r in rows for j in r}, key=int):
        vals = columns.get(i, [])
        cols.append(
            {
                "value": i,
                "letter": column_name(i),
                "label": headings.get(i, "")[:80],
                "sample": list(dict.fromkeys(v[:55] for v in vals))[:3],
            }
        )
    hits = max([rates[f].get(mapping.get(f), 0) for f in IDENTITY])
    score = best + min(hits, 80) * 15 + min(len(data), 60) + 100 * len(set(mapping) & set(PRICES))
    return {
        "name": tab["name"],
        "header": start,
        "last": rows[-1][0],
        "mapping": mapping,
        "uncertain": sorted(unsure),
        "columns": cols,
        "count": len(rows),
        "score": score,
        "hits": hits,
        "price_note": note,
    }


def validate_mapping(tab, spec, kind):
    if not isinstance(spec, dict) or not isinstance(spec.get("mapping"), dict):
        raise ValueError("Укажите соответствие столбцов.")
    m = spec["mapping"]
    header = spec.get("header", 0)
    if type(header) is not int or not 0 <= header < tab["rows"][-1][0]:
        raise ValueError("Проверьте номер строки заголовков.")
    if any(
        f not in FIELDS
        or not isinstance(i, str)
        or not re.fullmatch(r"0|[1-9]\d{0,2}", i)
        or int(i) >= tab["width"]
        for f, i in m.items()
    ):
        raise ValueError("Выбран неизвестный столбец.")
    if len(set(m.values())) != len(m):
        raise ValueError("Один столбец можно использовать только в одном поле.")
    if not set(m).intersection(IDENTITY):
        raise ValueError("Для поиска нужен штрихкод, артикул или название.")
    if kind == "price" and (len(m) < 2 or "qty" in m):
        raise ValueError("Нужны признак для поиска и ещё один столбец для обновления.")
    if kind == "receipt" and set(m).intersection((*NEW_FIELDS, *EXTRA_FIELDS)):
        raise ValueError("Для приёмки выберите столбцы накладной.")
    if kind == "receipt" and not {"qty", "buy"}.issubset(m):
        raise ValueError("Для приёмки нужны количество и закупочная цена.")
    return {"header": header, "mapping": m, "uncertain": []}


def extract(tab, spec, kind):
    m = spec["mapping"]
    for row_id, values in tab["rows"]:
        if row_id <= spec["header"]:
            continue
        src = {field: values.get(i, "") for field, i in m.items()}
        first = next((v for v in values.values() if v), "")
        if FOOTER.match(norm(first)) or FOOTER.match(norm(src.get("title", ""))):
            continue
        has_identity = any(key(src.get(f), f) for f in IDENTITY)
        has_value = any(src.get(f) for f in (*PRICES, "qty", *NEW_FIELDS, *EXTRA_FIELDS))
        if not has_identity and not has_value:
            continue
        if not has_value and len(values) == 1 and not (src.get("sku") or src.get("barcode")):
            continue
        if any(keywords(src.get(f, ""), kind).get(f, 0) >= 60 for f in IDENTITY) and (
            sum(bool(keywords(v, kind)) for v in src.values()) >= 2
        ):
            continue
        yield row_id, src


def parse_values(src, kind):
    changes = {}
    errors = []
    for field in (*PRICES, "qty"):
        if field not in src or (field == "qty" and kind != "receipt"):
            continue
        s = src[field]
        if (not s or (kind == "price" and number(s, allow_zero=True) == "0")) and (
            kind == "price" or field == "retail"
        ):
            continue
        v = number(s, field == "qty")
        if v:
            changes[field] = v
        else:
            issue = s.removeprefix("⚠ ") if s.startswith("⚠ ") else "укажите положительное число"
            errors.append(f"{LABELS[field]} — {issue.lower()}.")
    if kind == "price" and not changes and not errors:
        errors.append("Нет цены для обновления.")
    if kind == "receipt" and not {"buy", "qty"}.issubset(changes) and not errors:
        errors.append("Нужны количество и цена закупки.")
    return changes, errors
