"""Classify a small whitelist of same-row price relationships without evaluating Excel."""

import re
from collections import Counter
from decimal import Decimal

from .numbers import number

CELL = r"(?P<base>[A-Z]{1,3})(?P<row>[1-9][0-9]{0,6})"
RATE = r"(?P<rate>[0-9]{1,5}(?:\.[0-9]{1,5})?)"
ROUND = re.compile(
    r"(?:_XLFN\.)?(?:MROUND|ROUND|ROUNDUP|ROUNDDOWN|CEILING(?:\.MATH)?|FLOOR)\("
    + CELL
    + r"[,;]-?[0-9]{1,4}\)"
)
PLUS = re.compile(CELL + r"\+\(?" + r"(?P=base)(?P=row)\*" + RATE + r"%\)?")
FACTOR = re.compile(CELL + r"\*(?P<factor>1(?:\.\d{1,5})?|[2-9](?:\.\d{1,5})?)")
PCT = re.compile(CELL + r"\*\(1\+" + RATE + r"%\)")
MARGIN = re.compile(CELL + r"/\(1-" + RATE + r"%\)")


def classify(tab, formula, row, col):
    if not formula or row > 5000 or len(formula) > 160:
        return
    expr = re.sub(r"[\s$]", "", formula.upper())
    for test, kind in (
        (ROUND, "round"),
        (PLUS, "markup"),
        (FACTOR, "markup"),
        (PCT, "markup"),
        (MARGIN, "margin"),
    ):
        m = test.fullmatch(expr)
        if not m or int(m["row"]) != row:
            continue
        pos = 0
        for c in m["base"]:
            pos = pos * 26 + ord(c) - 64
        if pos - 1 == col or pos > 256 or col >= 256:
            return
        edges = tab.setdefault("relations", {})
        k = f"{pos - 1}:{col}:{kind}"
        if len(edges) < 2048 or k in edges:
            edges[k] = edges.get(k, 0) + 1
            return k
        return None


def price_roles(tab, rows, available):
    """Only numeric cached values support a proposed price role. No formula strings leave the parser."""
    if len(available) < 2:
        return None, None, None
    numeric = {}
    for col in available:
        numeric[col] = {i: Decimal(n) for i, r in enumerate(rows) if (n := number(r.get(col)))}
    supported = Counter()
    for edge, n in tab.get("relations", {}).items():
        a, b, kind = edge.split(":")
        if a not in numeric or b not in numeric:
            continue
        common = numeric[a].keys() & numeric[b].keys()
        if n < min(2, len(rows)) or not common:
            continue
        good = sum(
            (
                abs(numeric[b][i] / numeric[a][i] - 1) < Decimal(".25")
                if kind == "round"
                else numeric[b][i] > numeric[a][i]
            )
            for i in common
        )
        if good >= max(1, len(common) * 0.8) and n >= len(common) * 0.6:
            supported[a, b, kind] = good
    rounds = {a: b for (a, b, kind), _ in reversed(supported.most_common()) if kind == "round"}
    for (a, b, kind), _ in supported.most_common():
        if kind != "round":
            return a, b, rounds.get(b)
    if rounds:
        orig = next(iter(rounds))
        return None, orig, rounds[orig]
    # Some exports contain only the cached values, without the formulas.
    if len(rows) < 5 or len(available) > 12:
        return None, None, None
    for a in sorted(available, key=int):
        for b in sorted(available, key=int):
            if a == b:
                continue
            common = numeric[a].keys() & numeric[b].keys()
            if len(common) < max(5, len(rows) * 0.5):
                continue
            if len(set(numeric[a].values())) < 3:
                continue
            for scale in (10, 100, 1000, 1):
                pairs = [(numeric[a][i], numeric[b][i]) for i in common]
                if sum(x != y for x, y in pairs) < max(3, len(common) * 0.3):
                    continue
                if all(y % scale == 0 and abs(x - y) <= Decimal(scale) / 2 for x, y in pairs):
                    return None, a, b
    return None, None, None
