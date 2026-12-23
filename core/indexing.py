"""Build a price review by immutable YCLIENTS ids without a supplier file."""

from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import render
from django.views.decorators.http import require_http_methods

from catalog import pricing
from catalog.matching import IDENTITY, PRICES

from . import printcatalog
from .imports import branch, pending_count
from .models import Account, Draft, Run
from .security import UserError, audit, payload, seal, take

LIMIT = 5000


@login_required
@require_http_methods(["GET", "POST"])
def start(request):
    if request.method == "GET":
        return render(
            request,
            "indexing.html",
            {"nav": "indexing", "catalog_branch": branch(request.user), "limit": LIMIT},
        )
    try:
        return create(request)
    except UserError as exc:
        return JsonResponse({"error": str(exc)}, status=exc.status)


def create(request):
    take(f"index:{request.user.id}", 18, 600)
    data = payload(request, 140000)
    selected = data.get("ids")
    if (
        not isinstance(selected, list)
        or not 1 <= len(selected) <= LIMIT
        or any(type(i) is not int or i <= 0 for i in selected)
        or len(set(selected)) != len(selected)
    ):
        raise UserError(f"Выберите от 1 до {LIMIT} разных товаров.")
    conn = printcatalog.active(request.user)
    if str(conn.id) != str(data.get("branch")):
        raise UserError("Филиал изменился. Обновите страницу.", 409)
    source = printcatalog.checked(request.user, data.get("catalog"))
    goods = {g["id"]: g for g in source["items"]}
    if any(v not in goods for v in selected):
        raise UserError("Выбранные карточки отсутствуют в этом каталоге.", 409)
    try:
        rule = pricing.rule(data.get("pricing", {"source": "index", "percent": "0"}))
    except ValueError as exc:
        raise UserError(str(exc)) from exc
    if rule["source"] not in ("index", "markup", "margin"):
        raise UserError("Выберите правило индексации.")
    rule["update_buy"] = False
    label = "Индексация · " + str(len(selected)) + " поз."
    requested = [{k: goods[pk][k] for k in ("id", "name", "sku", "barcode", "retail")} for pk in selected]
    with transaction.atomic():
        acc = Account.objects.select_for_update().get(user=request.user)
        if acc.active_connection_id != conn.pk:
            raise UserError("Филиал изменился.", 409)
        if pending_count(request.user) >= 4:
            raise UserError("У вас 4 открытых черновика. Завершите или отмените один в истории.")
        run = Run.objects.create(
            user=request.user,
            company=conn.company,
            branch=conn.title,
            connection=conn,
            generation=conn.generation,
            kind="price",
            filename=label,
            indexed=True,
            write_fields=["retail"],
            pricing=rule,
            message="Загружаем цены выбранных товаров",
        )
        Draft.objects.create(
            run=run, workbook=seal({"requested": requested, "sheets": []}, f"book:{run.pk}")
        )
        audit("run.index", request.user, pricing.describe(rule) + f" · {len(selected)} поз.", run)
    return JsonResponse({"url": f"/app/runs/{run.pk}/"}, status=201)


def materialize(book, ref):
    # The browser only selected ids. Fetch price and cost afresh from the branch.
    existing = {g["id"]: g for g in ref["goods"]}
    mapping = {k: str(i) for i, k in enumerate((*IDENTITY, *PRICES))}
    rows = []
    ids = []
    for n, old in enumerate(book["requested"], 1):
        pk = old["id"]
        g = existing.get(pk)
        if not g or any(
            old[k] != g["title" if k == "name" else k] for k in ("name", "sku", "barcode", "retail")
        ):
            raise UserError("Состав или цены каталога изменились. Обновите каталог и проверьте выбор.")
        ids.append(pk)
        rows.append([n, {i: g[k] for k, i in mapping.items()}])
    if ref["perms"].get("storages_goods_prime_cost_view_access") is not True:
        for _, cells in rows:
            cells[mapping["buy"]] = ""
    tab = {"name": "Каталог", "ids": ids, "width": len(mapping), "rows": rows}
    spec = {"mapping": mapping, "header": 0, "uncertain": []}
    ref["sheets"] = [{**spec, "name": "Каталог", "score": 1, "columns": [], "count": len(rows)}]
    return {
        "sheets": [tab],
        "notes": ["Склад и категория ограничивают выборку. Цена меняется в карточке товара всего филиала."],
    }
