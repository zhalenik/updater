"""Price-only labels from verified protocol rows. No external printer or network access."""

import io
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path
from threading import Lock

from django.contrib.auth.decorators import login_required
from django.http import HttpResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from catalog.numbers import norm, number

from .imports import current
from .jobs import TERMINAL
from .security import UserError, audit, take

MAX_COPIES = 5000
FONT = "UpdaterLabels"
PDF_LOCK = Lock()


def caption(raw):
    value = number(raw)
    if not value:
        return ""
    amount = Decimal(value)
    return (
        format(amount, ".0f") if amount == amount.to_integral_value() else format(amount, ".2f")
    ).replace(".", ",") + "р."


def copies(raw):
    if raw in (None, ""):
        return None
    try:
        n = Decimal(str(raw))
        if not n.is_finite() or n < 0 or n > MAX_COPIES or n != n.to_integral_value():
            return None
        return int(n)
    except (ValueError, InvalidOperation):
        return None


def entries(run, ids=None):
    rows = run.lines.filter(state="ok")
    if ids is not None:
        rows = rows.filter(pk__in=ids)
    for line in rows.only(
        "pk", "title", "row", "good", "source", "before", "observed", "created_good"
    ).iterator(chunk_size=300):
        observed = line.observed
        price = observed.get("retail")
        if run.kind == "receipt" and price is None and not line.created_good:
            price = line.before.get("retail")
        label = caption(price)
        if ids is not None:
            yield line.pk, label
            continue
        stock = observed.get("stock", {})
        yield {
            "id": line.pk,
            "name": line.title,
            "sku": line.before.get("sku") or line.source.get("sku", ""),
            "row": line.row,
            "label": label,
            "changed": run.kind == "receipt" or label != caption(line.before.get("retail")),
            "count": copies(observed.get("received")),
            "amount": observed.get("received"),
            "balances": {
                str(w["id"]): [copies(stock.get(str(w["id"]))), stock.get(str(w["id"]))]
                for w in run.storages
            }
            if run.kind == "price"
            else {},
        }


def selection(run, raw):
    try:
        orders = json.loads(raw)
    except (ValueError, TypeError, RecursionError) as exc:
        raise UserError("Проверьте выбранные позиции.") from exc
    if not isinstance(orders, list) or not 1 <= len(orders) <= MAX_COPIES:
        raise UserError(f"Выберите от 1 до {MAX_COPIES} ценников.")
    quantities = {}
    total = 0
    for order in orders:
        if not isinstance(order, list) or len(order) != 2:
            raise UserError("Проверьте список ценников.")
        pk, quantity = order
        if (
            type(pk) is not int
            or not 0 < pk < 2**63
            or pk in quantities
            or type(quantity) is not int
            or quantity < 1
        ):
            raise UserError("Укажите целое количество для каждой уникальной позиции.")
        quantities[pk] = quantity
        total += quantity
        if total > MAX_COPIES:
            raise UserError(f"За один раз можно напечатать до {MAX_COPIES} ценников.")
    # The client selects lines and copies only. Never accept a price supplied in a form.
    verified = dict(entries(run, list(quantities)))
    if verified.keys() != quantities.keys() or not all(verified.values()):
        raise UserError("В списке есть товар без подтверждённой цены.")
    return [verified[pk] for pk, q in quantities.items() for _ in range(q)]


def excel(captions):
    from openpyxl import Workbook

    output = io.BytesIO()
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Ценники")
    sheet.column_dimensions["A"].width = 18
    sheet.append(["Цена"])
    for value in captions:
        sheet.append([value])
    book.save(output)
    return output.getvalue()


def pdf(captions):
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.pdfgen.canvas import Canvas

    with PDF_LOCK:
        if FONT not in pdfmetrics.getRegisteredFontNames():
            pdfmetrics.registerFont(TTFont(FONT, str(Path(__file__).with_name("labels.ttf"))))
        out = io.BytesIO()
        c = Canvas(out, pagesize=(30 * mm, 10 * mm), pageCompression=1)
        c.setTitle("Ценники 30 × 10 мм")
        # Actual Inter Bold glyph boxes in the embedded 2048-unit subset (deploy/make_font.py).
        for value in captions:
            digits = value.removesuffix("р.")
            top = 1514 if "9" in digits else 1510 if any(ch in digits for ch in "02368") else 1490
            bottom = -22 if "9" in digits else -20 if any(ch in digits for ch in "03568") else 0
            size = 7 * mm * 2048 / (top - bottom)
            suffix = size * 0.66
            w = pdfmetrics.stringWidth(digits, FONT, size)
            entire = w + 0.21 * mm + pdfmetrics.stringWidth("р.", FONT, suffix)
            horizontal = min(1, 28.2 * mm / entire)
            c.saveState()
            c.translate(
                (30 * mm - horizontal * entire) / 2,
                (2.43 if "," in digits else 2.1) * mm - bottom * size / 2048,
            )
            c.scale(horizontal, 1)
            c.setFont(FONT, size)
            c.drawString(0, 0, digits)
            c.setFont(FONT, suffix)
            c.drawString(w + 0.21 * mm, 0, "р.")
            c.restoreState()
            c.showPage()
        c.save()
        return out.getvalue()


@login_required
@require_http_methods(["GET", "POST"])
def labels(request, job):
    run = current(request, job)
    if run.state not in TERMINAL or not run.succeeded:
        raise UserError("Ценники доступны после успешной записи товаров.", 409)
    if request.method == "POST":
        take(f"labels:{request.user.id}", 12, 60)
        kind = request.POST.get("format")
        if kind not in ("pdf", "xlsx"):
            raise UserError("Выберите формат ценников.")
        copies = selection(run, request.POST.get("counts"))
        data = pdf(copies) if kind == "pdf" else excel(copies)
        response = HttpResponse(
            data,
            content_type="application/pdf"
            if kind == "pdf"
            else "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        response["Content-Disposition"] = f'attachment; filename="niimbot-{str(job)[:8]}.{kind}"'
        audit("labels.export", request.user, f"{kind.upper()} · ценников — {len(copies)}.", run)
        return response
    default = next((s["id"] for s in run.storages if norm(s["title"]) == "товары"), None)
    if not default and run.storages:
        default = run.storages[0]["id"]
    return render(
        request,
        "labels.html",
        {
            "nav": "history",
            "run": run,
            "entries": list(entries(run)),
            "default": default,
            "limit": MAX_COPIES,
        },
    )
