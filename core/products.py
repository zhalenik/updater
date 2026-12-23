"""Per-run write allowlist, immutable linking and checks for catalogue changes."""

import re
from collections import Counter
from decimal import Decimal

from catalog import pricing
from catalog.matching import EDITABLE, EXTRA_FIELDS, IDENTITY, LABELS, PRICES, Index
from catalog.numbers import key, number

from .security import UserError, text
from .yclients import allowed

ATTRS = (*IDENTITY, *EXTRA_FIELDS)
THRESHOLDS = ("critical_amount", "desired_amount")
LIMITS = {"sku": 80, "title": 200, "barcode": 100, "comment": 500}
FILTER_NOTE = "Пропущено правилом «Только повышение». Цена продажи не выросла."
FIELD_NOTE = "Выберите поля для обновления. Пустые ячейки оставят карточку без изменений."


def fields(run):
    if run.kind != "price":
        return ()
    if run.indexed:
        return ("retail",)
    if run.write_fields:
        return tuple(run.write_fields)
    return PRICES if run.pricing.get("update_buy", True) else ("retail",)


def validate_fields(data):
    if (
        not isinstance(data, list)
        or not data
        or len(data) > len(EDITABLE)
        or any(x not in EDITABLE for x in data)
        or len(set(data)) != len(data)
    ):
        raise UserError("Выберите поля карточки, которые нужно обновить.")
    return [k for k in EDITABLE if k in data]


def source(src, f):
    return src.get("new_" + f, src.get(f, ""))


def attribute(raw, field):
    # An empty spreadsheet cell can never clear existing data.
    if raw in (None, ""):
        return None
    if field in THRESHOLDS:
        value = number(raw, True, True)
        if value is None:
            raise UserError(f"{LABELS[field]} — укажите неотрицательное количество до тысячных.")
        return value
    value = text(raw, LIMITS[field])
    if not value:
        return None
    if value.startswith(("⚠", "=", "+", "@")) or re.search(r"[\n\r\t]", value):
        raise UserError(f"{LABELS[field]} — проверьте содержимое ячейки.")
    if field in ("sku", "barcode") and (
        not key(value, field)
        or re.fullmatch(r"\d+(?:[.,]\d+)?[eE][+-]?\d+", value)
        or value.startswith("-")
    ):
        raise UserError(f"{LABELS[field]} — укажите код текстом без формул и экспоненты.")
    return value


def plan(run, src):
    if run.kind != "price":
        return pricing.plan(src, run.kind, run.pricing)
    write = fields(run)
    values, errors = {}, []
    if "retail" in write or "buy" in write:
        calc = "retail" in write and run.pricing.get("source") in ("margin", "markup")
        subset = {k: src[k] for k in PRICES if k in src and (k in write or k == "buy" and calc)}
        rule = run.pricing if "retail" in write else {}
        values, errors = pricing.plan(subset, "price", rule)
        values = {k: v for k, v in values.items() if k in write}
    for f in ATTRS:
        if f not in write:
            continue
        try:
            val = attribute(source(src, f), f)
            if val is not None:
                values[f] = val
        except UserError as exc:
            errors.append(str(exc))
    if values and "Нет цены для обновления." in errors:
        errors.remove("Нет цены для обновления.")
    if not values and not errors:
        errors.append("Нет заполненных значений для выбранных полей.")
    return values, errors


def attributes(before, values, perms, idx):
    changes = {}
    for f in ATTRS:
        if f not in values or before.get(f) == values[f]:
            continue
        if not allowed(perms, f):
            raise UserError("Нет права на изменение карточек товаров.")
        if f in IDENTITY:
            same = idx.by[f].get(key(values[f], f), set()) - {before["id"]}
            if same:
                raise UserError(f"{LABELS[f]} уже используется в другой карточке. Сверьте данные.")
        changes[f] = values[f]
    if set(changes).intersection(THRESHOLDS):
        low, high = (changes.get(f, before.get(f)) for f in THRESHOLDS)
        if low and high and Decimal(low) > Decimal(high) > 0:
            raise UserError("Критичный остаток превышает желаемый.")
    return changes


def raised(before, after):
    old = number(before.get("retail"), allow_zero=True)
    new = number(after.get("retail"))
    return bool(new and old is not None and Decimal(new) > Decimal(old))


def filter_line(run, line):
    if run.kind != "price" or not run.pricing.get("only_up") or not line.good:
        return
    if line.group in {"error", "missing"} or raised(line.before, line.after):
        return
    line.selected = False
    line.group = "filtered"
    line.note = (
        FILTER_NOTE
        if number(line.before.get("retail"), allow_zero=True) is not None
        else "Нет исходной цены продажи. Повышение не подтверждено."
    )


def validate_changes(run, line):
    if not line.after or not set(line.after).issubset(fields(run)):
        raise UserError("Состав изменений не соответствует выбранным полям. Пересчитайте таблицу.")
    if run.pricing.get("only_up") and not raised(line.before, line.after):
        raise UserError(FILTER_NOTE)
    for k, v in line.after.items():
        if k in PRICES:
            if not number(v):
                raise UserError("Проверьте цену.")
        elif attribute(v, k) != v:
            raise UserError("Проверьте значения полей.")


def duplicate_targets(lines):
    proposed = Counter(
        (k, key(line.after[k], k))
        for line in lines
        if line.group == "matched"
        for k in IDENTITY
        if k in line.after
    )
    return {pair for pair, n in proposed.items() if n > 1}


def protect_catalog(api, lines, progress):
    # Re-read before any side effects. An intervening new code or name must not create duplicates.
    changing = [line for line in lines if set(line.after) & set(IDENTITY)]
    if not changing:
        return
    if duplicate_targets(changing):
        raise UserError("Несколько товаров получат одинаковые названия или коды.")
    live = Index(api.catalog(progress))
    for line in changing:
        for f in IDENTITY:
            if f in line.after and live.by[f].get(key(line.after[f], f), set()) - {line.good}:
                raise UserError(
                    f"Строка {line.row}. {LABELS[f]} уже используется в каталоге. Сверьте товары заново."
                )
