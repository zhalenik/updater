"""Read-only, paginated source. Read from the current draft or the owner's original."""

import base64
import re
from datetime import datetime
from decimal import Decimal

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from catalog.limits import InvalidWorkbook
from catalog.matching import column_name
from catalog.numbers import norm, number

from .archive import read
from .imports import current, parse_upload
from .models import Draft
from .security import UserError, api, take, unseal


def integer(raw, minimum, maximum):
    if (
        not raw
        or len(raw) > 8
        or not raw.isascii()
        or not raw.isdigit()
        or not minimum <= int(raw) <= maximum
    ):
        raise UserError("Проверьте номер листа, страницы или строки.")
    return int(raw)


def order_key(value):
    text = norm(value)
    negative = text.startswith("-")
    numeric = number(text.removeprefix("-"), allow_zero=True)
    if numeric is None:
        numeric = number(text.removeprefix("-"), quantity=True, allow_zero=True)
    if numeric is not None:
        return 0, Decimal(numeric) * (-1 if negative else 1)
    if re.fullmatch(r"\d{2}\.\d{2}\.\d{4}(?: \d{2}:\d{2}:\d{2})?", text):
        try:
            return 1, datetime.strptime(text, "%d.%m.%Y %H:%M:%S" if " " in text else "%d.%m.%Y")
        except ValueError:
            pass
    return 2, tuple((0, int(part)) if part.isdecimal() else (1, part) for part in re.split(r"(\d+)", text))


@require_GET
@api
def source(request, job):
    run = current(request, job)
    take(f"sheet:{run.user_id}", 120, 60)
    if run.state == "review" and run.expires > timezone.now():
        data = Draft.objects.filter(run=run).values_list("workbook", flat=True).first()
        if not data:
            raise UserError("Черновик уже закрыт.", 409)
        book = unseal(data, f"book:{run.pk}")
    elif run.finished:
        take(f"archive-preview:{run.user_id}", 25, 60)
        try:
            book = parse_upload(read(run), run.filename.rsplit(".", 1)[-1].lower())
        except InvalidWorkbook as exc:
            raise UserError(str(exc)) from exc
    else:
        raise UserError("Просмотр доступен в черновике и после завершения операции.", 409)
    clean = request.GET.get("clean") == "1" or request.GET.get("sample") == "1"
    if book.get("pages") and not clean:
        i = integer(request.GET.get("sheet", "0"), 0, len(book["pages"]) - 1)
        if request.GET.get("image") == "1":
            return HttpResponse(
                base64.b64decode(book["pages"][i], validate=True), content_type="image/jpeg"
            )
        return JsonResponse(
            {"index": i, "pdf": True, "sheets": [f"Страница {n + 1}" for n in range(len(book["pages"]))]}
        )
    tabs = book["sheets"] if clean else book.get("original_sheets", book["sheets"])
    i = integer(request.GET.get("sheet", "0"), 0, len(tabs) - 1)
    sheet = tabs[i]
    if not sheet["width"]:
        raise UserError("Нет распознанной таблицы на этой странице.")
    width = max([sheet["width"]] + [m[3] + 1 for m in sheet.get("merges", [])])
    size = min(80, max(20, 7200 // width))
    q = norm(request.GET.get("q", "")[:100])
    display = sheet.get("display", {})
    rows = [(n, {**row, **display.get(str(n), {})}) for n, row in sheet["rows"]]
    if q:
        rows = [(n, cells) for n, cells in rows if any(q in norm(v) for v in cells.values())]
    sort = request.GET.get("sort", "")
    header = integer(request.GET.get("header", "0"), 0, 1048576)
    if sort:
        col = str(integer(sort, 0, width - 1))
        direction = request.GET.get("direction", "asc")
        if direction not in ("asc", "desc"):
            raise UserError("Проверьте направление сортировки.")
        body = [r for r in rows if r[0] > header and r[1].get(col)]
        body.sort(key=lambda r: order_key(r[1][col]), reverse=direction == "desc")
        rows = (
            [r for r in rows if r[0] <= header]
            + body
            + [r for r in rows if r[0] > header and not r[1].get(col)]
        )
    if request.GET.get("sample") == "1":
        rows = [r for r in rows if r[0] >= header][:8]
    pages = max(1, (len(rows) + size - 1) // size)
    page = min(integer(request.GET.get("page", "1"), 1, 20000), pages)
    if request.GET.get("at"):
        target = integer(request.GET.get("at"), 1, 1048576)
        location = next(
            (k for k, (n, _) in enumerate(rows) if n == target or not sort and n >= target), len(rows)
        )
        page = min(pages, location // size + 1)
    part = rows[(page - 1) * size : page * size]
    merges = []
    if part and not q and not sort:
        top = part[0][0]
        bottom = part[-1][0]
        merges = [m for m in sheet.get("merges", []) if top <= m[0] <= bottom]
    formulas = sheet.get("formulas", {})
    # Map each *physical* row separately. Mixed tables can move a field halfway down a sheet.
    links = {}
    if book.get("normalized") and book.get("original_sheets"):
        normalized = book["sheets"][i]
        targets = normalized["spec"]["mapping"]
        for n, _ in part:
            raw = normalized.get("coords", {}).get(str(n), {})
            pairs = [(targets[f], col) for f, col in raw.items() if f in targets]
            if pairs:
                links[str(n)] = {a: int(b) for a, b in pairs} if clean else {b: int(a) for a, b in pairs}
    return JsonResponse(
        {
            "index": i,
            "sheets": [tab["name"] for tab in tabs],
            "rows": part,
            "links": links,
            "formulas": {str(n): formulas[str(n)] for n, _ in part if str(n) in formulas},
            "columns": [column_name(str(col)) for col in range(width)],
            "headings": [c["label"] for c in sheet.get("spec", {}).get("columns", [])],
            "merges": merges,
            "page": page,
            "pages": pages,
            "found": len(rows),
            "count": len(sheet["rows"]),
        }
    )
