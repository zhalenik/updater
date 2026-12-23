"""Label exports from verified protocol rows or an up-to-date branch snapshot. No external printer or network access."""

import io
import json
from decimal import Decimal, InvalidOperation
from pathlib import Path

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods, require_POST

from catalog.numbers import norm, number

from . import printcatalog
from . import printlayout as layout
from .imports import branch, current
from .jobs import TERMINAL
from .models import Account, LabelTemplate
from .security import UserError, api, audit, positive, take, text

MAX_COPIES = 5000
FONT = "UpdaterLabels"
PDF_LOCK = layout.LOCK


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
        "pk", "title", "row", "good", "source", "before", "observed", "created_good", "new_item"
    ).iterator(chunk_size=300):
        observed = line.observed
        price = observed.get("retail")
        if run.kind == "receipt" and price is None and not line.created_good:
            price = line.before.get("retail")
        label = caption(price)
        stock = observed.get("stock", {})
        yield {
            "id": line.pk,
            "name": observed.get("title") or line.title,
            **{
                k: observed.get(k, line.before.get(k) or line.new_item.get(k) or line.source.get(k, ""))
                for k in ("sku", "barcode", "category", "unit")
            },
            "retail": number(price) or "",
            "old": number(line.before.get("retail")) or "",
            "row": line.row,
            "label": label,
            "changed": run.kind == "receipt" or label != caption(line.before.get("retail")),
            "count": copies(observed.get("received")),
            "amount": observed.get("received"),
            "balances": {
                str(w["id"]): [copies(stock.get(str(w["id"]))), stock.get(str(w["id"]))]
                for w in run.storages
            }
            if run.kind != "receipt"
            else {},
        }


def quantities(raw):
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
    return quantities


def selection(request, run):
    counts = quantities(request.POST.get("counts"))
    # Select ids and copies only. Never accept prices from a submitted form.
    if run:
        rows = entries(run, list(counts))
        title = run.branch
    else:
        snapshot = printcatalog.checked(request.user, request.POST.get("catalog"))
        rows = snapshot["items"]
        title = printcatalog.active(request.user).title
    found = {item["id"]: item for item in rows if item["id"] in counts and item["label"]}
    if found.keys() != counts.keys():
        raise UserError("В списке есть товар без подтверждённой цены.")
    return [(found[pk], q) for pk, q in counts.items()], title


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


def preferences(request):
    design = (
        layout.validate(layout.parse(request.POST.get("layout")))
        if "layout" in request.POST
        else layout.DEFAULT
    )
    options = layout.options(layout.parse(request.POST.get("params", "{}")))
    kind = layout.choice(request.POST.get("format", "pdf"), layout.TYPES)
    if kind in {"pdf", "print"}:
        layout.arrangement(design, options)
    return design, options, kind


@api
@require_POST
@transaction.atomic
def templates(request):
    take(f"label_template:{request.user.id}", 50, 60)
    Account.objects.select_for_update().get(user=request.user)
    saved = request.user.label_templates.all()
    key = request.POST.get("id")
    template = saved.filter(pk=positive(key)).first() if key else None
    if key and not template:
        raise UserError("Шаблон не найден. Обновите список.", 404)
    if request.POST.get("action") == "delete":
        if not template:
            raise UserError("Выберите сохранённый шаблон.")
        template.delete()
        audit("labels.delete", request.user, "Удалён шаблон ценника.")
    else:
        name = text(request.POST.get("name"), 60, True)
        design, opt, kind = preferences(request)
        if saved.exclude(pk=template.pk if template else None).filter(name__iexact=name).exists():
            raise UserError(
                "У вас уже есть шаблон с таким именем. Укажите другое имя или замените существующий шаблон."
            )
        if not template:
            if saved.count() >= 30:
                raise UserError("Можно сохранить до 30 шаблонов. Удалите ненужные.")
            template = LabelTemplate(user=request.user)
        template.name = name
        template.content = dict(layout=design, params=opt, format=kind)
        template.save()
        audit("labels.save", request.user, "Сохранён шаблон ценника.")
    return JsonResponse({"templates": list(saved.values("id", "name", "content")), "selected": template.pk})


@api
@require_POST
def preview(request):
    take(f"label_preview:{request.user.id}", 150, 60)
    design = layout.validate(layout.parse(request.POST.get("layout")))
    opt = layout.options(layout.parse(request.POST.get("params", "{}")))
    example = layout.parse(request.POST.get("example"))
    # This preview is never a source of export values. Data only, no URLs or printer commands.
    clean = {
        k: text(example.get(k, ""), 350) for k in ("name", "sku", "barcode", "category", "unit", "branch")
    }
    for k in ("retail", "old"):
        clean[k] = number(example.get(k)) or ""
    row = layout.values(clean, design, clean["branch"])
    dpi = min(
        int(1500 * 25.4 / max(design["width"], design["height"])),
        opt["dpi"] if request.POST.get("thermal") == "1" else 600,
    )
    with layout.LOCK:
        sample = layout.raster(design, row, dpi, opt["mono"], opt["threshold"])
        return HttpResponse(layout.png(sample, dpi), content_type="image/png")


def export(request, run):
    take(f"labels:{request.user.id}", 12, 60)
    design, opt, kind = preferences(request)
    rows, title = selection(request, run)
    total = sum(n for row, n in rows)
    # Graphical exports and printer bitmaps share one PDF layout and the same fonts.
    groups = [(layout.values(row, design, title), n) for row, n in rows]
    if kind in ("xlsx", "niimbot", "csv"):
        data = layout.table(groups, design, opt, kind)
    else:
        with layout.LOCK:
            if kind in ("pdf", "print"):
                data = layout.pdf(groups, design, opt)
            else:
                data = layout.thermal(groups, design, opt, kind)
    ext = {"niimbot": "xlsx", "print": "pdf", "png": "zip", "tspl": "prn"}.get(kind, kind)
    verb = "inline" if kind == "print" else "attachment"
    prefix = "niimbot" if kind == "niimbot" else "labels"
    response = HttpResponse(data, content_type=layout.TYPES[kind])
    response["Content-Disposition"] = f'{verb}; filename="{prefix}-{total}.{ext}"'
    audit(
        "labels.export",
        request.user,
        f"{kind.upper()} · позиций — {len(groups)} · ценников — {total}.",
        run,
    )
    return response


@login_required
@require_http_methods(["GET", "POST"])
def labels(request, job=None):
    run = current(request, job) if job else None
    if run and (
        run.state not in TERMINAL or not run.succeeded or (run.kind == "rollback" and run.document)
    ):
        raise UserError("Ценники доступны после успешной записи товаров.", 409)
    if request.method == "POST":
        try:
            return export(request, run)
        except UserError as exc:
            if request.headers.get("Accept") == "application/json":
                return JsonResponse({"error": str(exc)}, status=exc.status)
            raise
    conn = branch(request.user)
    stores = run.storages if run else []
    default = next((s["id"] for s in stores if norm(s["title"]) == "товары"), None)
    if not default and stores:
        default = stores[0]["id"]
    return render(
        request,
        "labels.html",
        {
            "nav": "labels",
            "run": run,
            "entries": list(entries(run)) if run else [],
            "default": default,
            "limit": MAX_COPIES,
            "catalog_branch": conn,
            "print_branch": run.branch if run else (conn.title if conn else ""),
            "presets": list(request.user.label_templates.values("id", "name", "content")),
            "print_default": layout.DEFAULT,
            "data_tags": [(k, layout.TAGS[k]) for k in layout.DATA_TAGS],
            "layout_tags": layout.TAGS,
            "fonts": [(k, v[0]) for k, v in layout.FONTS.items()],
        },
    )
