"""Server-side sale rules. Never trust a client-calculated amount or round twice."""

import re
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal

from .matching import parse_values
from .numbers import number


def rule(data):
    if not isinstance(data, dict):
        raise ValueError("Укажите правило цены.")
    source = data.get("source", "file")
    adjust = data.get("adjust", "none")
    buy = data.get("update_buy", True)
    up = data.get("only_up", False)
    if source not in ("file", "markup", "margin", "index") or type(buy) is not bool or type(up) is not bool:
        raise ValueError("Выберите источник цены.")
    if adjust not in ("none", "round", "pretty"):
        raise ValueError("Выберите вариант округления.")
    out = {"source": source, "adjust": adjust, "update_buy": buy}
    if up:
        out["only_up"] = True
    if source != "file":
        percent = str(data.get("percent", "")).strip().replace(",", ".")
        if source == "index":
            if (
                not re.fullmatch(r"[+-]?[0-9]{1,5}(?:\.[0-9]{1,4})?", percent)
                or not -100 < Decimal(percent) <= 10000
            ):
                raise ValueError("Индексация должна быть больше −100% и не выше 10 000%.")
        elif not re.fullmatch(r"[0-9]{1,5}(?:\.[0-9]{1,4})?", percent) or Decimal(percent) > 10000:
            raise ValueError("Введите процент от 0 до 10 000, до четырёх знаков после запятой.")
        if source == "margin" and Decimal(percent) >= 100:
            raise ValueError("Маржа должна быть меньше 100%.")
        out["percent"] = format(Decimal(percent).normalize(), "f")
    if adjust != "none":
        step = data.get("step")
        direction = data.get("direction")
        if type(step) is not int or step not in ((1, 10, 100, 1000) if adjust == "round" else (99, 999)):
            raise ValueError("Проверьте шаг округления или окончание цены.")
        if direction not in ("near", "up"):
            raise ValueError("Выберите направление округления.")
        out.update(step=step, direction=direction)
    return out


def describe(pricing):
    if not pricing:
        return "Из таблицы"
    mode = pricing["source"]
    first = (
        "Из таблицы"
        if mode == "file"
        else {"markup": "Наценка ", "margin": "Маржа ", "index": "Индексация "}[mode]
        + pricing["percent"].replace(".", ",")
        + "%"
    )
    parts = [first]
    if pricing["adjust"] != "none":
        action = (
            "до " + str(pricing["step"]) + " ₽"
            if pricing["adjust"] == "round"
            else "окончание " + str(pricing["step"])
        )
        parts.append(action + (" вверх" if pricing["direction"] == "up" else " к ближайшей"))
    if pricing.get("only_up"):
        parts.append("только повышение")
    return " · ".join(parts)


def sale(original, pricing):
    amount = Decimal(original)
    mode = pricing["source"]
    if mode != "file":
        percent = Decimal(pricing["percent"])
        if mode == "margin":
            amount = amount * 100 / (100 - percent)
        else:
            amount = amount * (100 + percent) / 100
    adjust = pricing["adjust"]
    if adjust != "none":
        offset = 1 if adjust == "pretty" else 0
        step = pricing["step"] + offset
        method = ROUND_HALF_UP if pricing["direction"] == "near" else ROUND_CEILING
        multiple = ((amount + offset) / step).to_integral_value(rounding=method)
        # Only positive selling prices are valid, including for the nearest option.
        amount = max(1, multiple) * step - offset
    else:
        amount = amount.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    if not 0 < amount <= Decimal("999999999.99"):
        raise ValueError("Расчётная цена вне диапазона от 0,01 до 999 999 999,99 ₽.")
    return format(Decimal(amount).normalize(), "f")


def plan(src, kind, pricing):
    if not pricing:
        return parse_values(src, kind)
    calculated = pricing["source"] in ("markup", "margin")
    fields = src.copy()
    if calculated:
        fields.pop("retail", None)
    if not calculated and not pricing["update_buy"] and kind == "price":
        fields.pop("buy", None)
    values, errors = parse_values(fields, kind)
    basis = values.get("buy" if calculated else "retail")
    if calculated and not basis:
        errors = ["Для расчёта цены нужна положительная закупочная цена."]
    if basis:
        try:
            values["retail"] = sale(basis, pricing)
        except ValueError as exc:
            values.pop("retail", None)
            errors.append(str(exc))
    if kind == "price" and not pricing["update_buy"]:
        values.pop("buy", None)
    return values, errors


def sample(src, pricing):
    raw = number(src.get("retail" if pricing["source"] in ("file", "index") else "buy"))
    if raw:
        return {"from": raw, "to": sale(raw, pricing)}
    return None
