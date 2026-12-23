"""Independent checks for suggestions from document recognition."""

import re
from collections import Counter

from .matching import EXTRA_FIELDS, IDENTITY, LABELS, NEW_FIELDS, PRICES, column_name, header_candidate
from .numbers import key, norm, number

COST_FIELDS = (*PRICES, "qty")
MAPPED_FIELDS = (*COST_FIELDS, *IDENTITY, *EXTRA_FIELDS, *NEW_FIELDS)
DIGITS = re.compile(r"(?<![\w.,+-])\d{1,12}(?:[.,]\d{1,4})?(?![\d.,])")
GROUPED = re.compile(r"(?<![\w.,+-])\d{1,3}(?:[ '\u2019]\d{3}){1,3}(?:[.,]\d{1,4})?(?![\d.,])")


def line_evidence(source, total, lines):
    """Match identifiers on a single text line, then consume a distinct value per numeric field.

    An image alone, a wrapped table or ambiguous matches need a human check. Never
    search the entire page for numbers that might belong to a different item.
    """
    identities = [norm(source.get(k)) for k in IDENTITY if key(source.get(k), k)]
    if not identities:
        return "Проверьте название и коды в PDF."
    patterns = [re.compile(r"(?<!\w)" + re.escape(value) + r"(?!\w)") for value in identities]
    matches = [line for line in lines if all(pattern.search(line) for pattern in patterns)]
    if len(matches) != 1:
        return "Сверьте строку с PDF. Название и коды не указывают на одну строку."
    line = matches[0]
    # Remove product names, sizes and codes so an article or 250 ml cannot support a price.
    for pattern in sorted(patterns, key=lambda p: len(p.pattern), reverse=True):
        line = pattern.sub(" | ", line)
    line = re.sub(r"^\s*\d{1,5}[.)]?\s+(?=\|)", "", line)
    values = [(source[k], k == "qty") for k in COST_FIELDS if source.get(k)]
    if total.strip():
        values.append((total, False))
    required = Counter()
    for raw, quantity in values:
        value = number(raw, quantity)
        if value is None:
            return "Проверьте формат чисел в строке PDF."
        required[value] += 1
    # A price of 400 cannot be evidenced by the end of 1 400. A sequence such as
    # 3 800.00 can also be qty=3 and unit price=800, but only if both are required.
    line = re.sub(r"\d+(?:[.,]\d+)?\s*%", " | ", line)
    for match in GROUPED.finditer(line):
        token = number(match.group(), True) or number(match.group())
        if token and required[token]:
            required[token] -= 1
        elif "'" not in match.group() and "’" not in match.group():
            parts = Counter(number(p, True) or number(p) for p in match.group().split())
            if None not in parts and parts <= required:
                required.subtract(parts)
        start, end = match.span()
        line = line[:start] + "|" * (end - start) + line[end:]
    for match in DIGITS.finditer(line):
        token = number(match.group(), True) or number(match.group())
        if token and required[token]:
            required[token] -= 1
    if any(required.values()):
        return "Числа не подтверждаются в строке этого товара. Сверьте цену и количество в PDF."
    return ""


def explicit_header(row, kind):
    candidates, score = header_candidate(row, kind)
    if score < 220:
        return {}
    fields = {
        k: [col for col, points in candidates.items() if points.get(k, 0) >= 95] for k in MAPPED_FIELDS
    }
    if not any(fields[k] for k in IDENTITY) or not any(
        fields[k] for k in (*COST_FIELDS, *EXTRA_FIELDS, *NEW_FIELDS)
    ):
        return {}
    return {k: cols[0] for k, cols in fields.items() if len(cols) == 1}


def header_warnings(tab, positions, kind):
    """Cautious check against the nearest explicit header, including repeated sections."""
    expected = {}
    warnings = {}
    for n, row in tab["rows"]:
        header = explicit_header(row, kind)
        if header:
            expected = header
            if n in positions:
                warnings[n] = "Строка похожа на повторный заголовок. Проверьте её перед обработкой."
            continue
        if n not in positions or not expected:
            continue
        assigned = positions[n][0]
        for field in MAPPED_FIELDS:
            column = assigned.get(field)
            target = expected.get(field)
            if column is None or target is None or target == column:
                continue
            if not row.get(column) and not row.get(target):
                continue
            # The column may shift mid-sheet. Make the disagreement visible instead of overriding it.
            warnings[n] = (
                f"{LABELS[field]} — AI агент выбрал {column_name(column)}{n}, "
                f"по заголовку ожидается {column_name(target)}{n}. Сверьте с исходником."
            )
            break
    return warnings
