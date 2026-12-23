"""Read-only, paginated source. Read from the current draft or the owner's original."""

import base64
from bisect import bisect_left

from django.http import HttpResponse, JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET

from catalog.limits import InvalidWorkbook
from catalog.matching import column_name
from catalog.numbers import norm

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
    if book.get("pages"):
        i = integer(request.GET.get("sheet", "0"), 0, len(book["pages"]) - 1)
        if request.GET.get("image") == "1":
            return HttpResponse(
                base64.b64decode(book["pages"][i], validate=True), content_type="image/jpeg"
            )
        return JsonResponse(
            {"index": i, "pdf": True, "sheets": [f"Страница {n + 1}" for n in range(len(book["pages"]))]}
        )
    tabs = book["sheets"]
    i = integer(request.GET.get("sheet", "0"), 0, len(tabs) - 1)
    sheet = tabs[i]
    width = max([sheet["width"]] + [m[3] + 1 for m in sheet.get("merges", [])])
    size = min(80, max(20, 7200 // width))
    q = norm(request.GET.get("q", "")[:100])
    rows = sheet["rows"]
    if q:
        rows = [(n, cells) for n, cells in rows if any(q in norm(v) for v in cells.values())]
    pages = max(1, (len(rows) + size - 1) // size)
    page = min(integer(request.GET.get("page", "1"), 1, 20000), pages)
    if request.GET.get("at"):
        target = integer(request.GET.get("at"), 1, 1048576)
        page = min(pages, bisect_left(rows, target, key=lambda pair: pair[0]) // size + 1)
    part = rows[(page - 1) * size : page * size]
    merges = []
    if part and not q:
        top = part[0][0]
        bottom = part[-1][0]
        merges = [m for m in sheet.get("merges", []) if top <= m[0] <= bottom]
    display = sheet.get("display", {})
    formulas = sheet.get("formulas", {})
    return JsonResponse(
        {
            "index": i,
            "sheets": [tab["name"] for tab in tabs],
            "rows": [[n, {**row, **display.get(str(n), {})}] for n, row in part],
            "formulas": {str(n): formulas[str(n)] for n, _ in part if str(n) in formulas},
            "columns": [column_name(str(col)) for col in range(width)],
            "merges": merges,
            "page": page,
            "pages": pages,
            "found": len(rows),
            "count": len(sheet["rows"]),
        }
    )
