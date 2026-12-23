import hashlib
import io
import json
from decimal import Decimal

import requests
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Case, IntegerField, Q, Value, When
from django.http import HttpResponse, JsonResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from catalog import pricing
from catalog.limits import MAX_BYTES, MAX_OUTPUT, InvalidWorkbook
from catalog.matching import LABELS, PRICES
from catalog.numbers import norm

from . import archive, products, review, rollback
from .jobs import TERMINAL, finish
from .models import Account, Connection, Draft, Line, Run
from .security import UserError, api, audit, digest, payload, positive, seal, take, text, unseal


def parse_upload(raw, ext):
    if len(raw) > MAX_BYTES:
        raise InvalidWorkbook("Размер книги превышает 50 МБ.")
    if ext not in ("xls", "xlsx", "pdf"):
        raise InvalidWorkbook("Допустимы XLS, XLSX и PDF.")
    if settings.LOCAL and not settings.PARSER_URL:
        from catalog.books import parse

        return parse(raw, ext)
    try:
        with requests.post(
            settings.PARSER_URL.rstrip("/") + "/" + ext,
            data=raw,
            headers={"Content-Type": "application/octet-stream"},
            timeout=(3, 34),
            allow_redirects=False,
            stream=True,
        ) as resp:
            if resp.status_code != 200:
                raise ValueError()
            data = resp.raw.read(MAX_OUTPUT + 1)
            if len(data) > MAX_OUTPUT:
                raise ValueError()
            out = json.loads(data)
            if not isinstance(out, dict):
                raise ValueError()
            if "error" in out:
                raise InvalidWorkbook(str(out["error"])[:300])
            if not isinstance(out.get("sheets"), list) or not out["sheets"]:
                raise ValueError()
            return out
    except InvalidWorkbook:
        raise
    except (requests.RequestException, ValueError, OSError) as exc:
        raise InvalidWorkbook("Обработчик таблиц занят. Попробуйте загрузить файл через минуту.") from exc


def branch(user):
    return Connection.objects.filter(
        pk=user.account.active_connection_id, user=user, state="active"
    ).first()


def pending_count(user):
    return Run.objects.filter(user=user, state__in=("preparing", "reading", "review")).count()


def current(request, job, lock=False):
    runs = Run.objects.filter(user_id=request.user.pk)
    if lock:
        runs = runs.select_for_update()
    return get_object_or_404(runs, pk=job)


def editable(request, job, data):
    r = current(request, job, True)
    if r.state != "review" or r.expires <= timezone.now():
        raise UserError("Черновик закрыт или истёк. Обновите страницу.", 409)
    if type(data.get("revision")) is not int or data["revision"] != r.revision:
        raise UserError("Таблица изменилась в другой вкладке. Данные обновлены, проверьте их ещё раз.", 409)
    if not Connection.objects.filter(
        pk=r.connection_id, user=request.user, company=r.company, generation=r.generation, state="active"
    ).exists():
        raise UserError("Подключение изменилось. Создайте новый запуск.", 409)
    return r


@require_POST
@api
def upload(request):
    user = request.user
    take(f"upload:{user.pk}", 20, 600)
    kind = request.POST.get("kind")
    if kind not in {"price", "receipt"}:
        raise UserError("Выберите операцию.")
    conn = branch(user)
    if not conn or str(conn.pk) != request.POST.get("branch"):
        raise UserError("Выберите подключённый филиал и обновите страницу.", 409)
    if not user.account.allowed:
        raise UserError("Подписка закончилась. Продлите её для новой загрузки.", 403)
    if pending_count(user) >= 4:
        raise UserError("У вас 4 открытых черновика. Завершите или отмените один в истории.")
    file = request.FILES.get("file")
    if not file or getattr(request, "upload_error", None):
        note = getattr(request, "upload_error", "Выберите файл Excel.")
        audit("upload.rejected", user, note, level="warning")
        raise UserError(note)
    ai_mode = request.POST.get("ai_mode") == "1"
    if file.name.lower().endswith(".pdf") and not ai_mode:
        raise UserError("Включите AI-режим для разбора PDF и подтвердите передачу документа.")
    if ai_mode:
        from .deepseek import enabled

        if request.POST.get("ai_consent") != "1":
            raise UserError("Для AI-разбора подтвердите передачу данных внешнему AI-агенту.")
        if not enabled("documents"):
            raise UserError("AI-режим временно недоступен. Загрузите Excel без AI.")
        if user.account.available_tokens < 1:
            raise UserError(
                "Для AI-режима нужен положительный баланс токенов. Пополните его в разделе «Подписка»."
            )
        take(f"aiupload:{user.pk}", 12, 3600)
    raw = file.read(MAX_BYTES + 1)
    file.close()
    run = Run(
        user=user,
        connection=conn,
        company=conn.company,
        generation=conn.generation,
        branch=conn.title,
        kind=kind,
        filename=file.name[:160],
        ai_mode=ai_mode,
        ai_status="pending" if ai_mode else "",
        size=len(raw),
        file_hash=hashlib.sha256(raw).hexdigest(),
        message="Проверяем файл",
    )
    try:
        book = parse_upload(raw, file.name.rsplit(".", 1)[-1].lower())
    except InvalidWorkbook as exc:
        run.state = "failed"
        run.finished = timezone.now()
        run.message = str(exc)
        run.save()
        audit("upload.invalid", user, str(exc), run, "warning")
        return JsonResponse({"error": str(exc), "url": f"/app/runs/{run.pk}/"}, status=422)
    with transaction.atomic():
        Account.objects.select_for_update().get(user=user)
        if pending_count(user) >= 4:
            raise UserError("Закройте один из открытых черновиков.")
        current_policy = archive.policy()
        if len(raw) > current_policy.megabytes * 1024 * 1024:
            raise UserError(f"Файл больше {current_policy.megabytes} МБ.", 413)
        run.save()
        if ai_mode:
            audit(
                "ai.consent",
                user,
                "Подтверждена отправка данных документа и признаков товаров внешнему AI-агенту для сверки.",
                run,
            )
        keep = request.POST.get("keep_days")
        saved_days = (
            min(current_policy.days, int(keep))
            if keep is not None and keep.isascii() and keep.isdecimal() and len(keep) <= 4
            else current_policy.days
        )
        if request.POST.get("no_archive") != "1":
            archive.store(run, raw, saved_days)
        del raw
        Draft.objects.create(run=run, workbook=seal(book, f"book:{run.pk}"))
        audit("run.upload", user, f"Листов — {len(book['sheets'])}, объём — {file.size} байт.", run)
    return JsonResponse({"url": f"/app/runs/{run.pk}/"}, status=201)


def compact(r):
    return {
        "id": str(r.pk),
        "kind": r.kind,
        "rollback": rollback.meta(r),
        "indexed": r.indexed,
        "ai": r.ai_status,
        "pdf": r.filename.lower().endswith(".pdf"),
        "reserved": r.ai_reserved,
        "charged": r.ai_charged,
        "fields": list(products.fields(r)),
        "pricing": r.pricing,
        "pricing_label": pricing.describe(r.pricing),
        "labels": r.state in TERMINAL and r.succeeded > 0 and not (r.kind == "rollback" and r.document),
        "archive": archive.until(r) if r.state in TERMINAL else None,
        "state": r.state,
        "label": r.get_state_display(),
        "message": r.message,
        "progress": r.progress,
        "processed": r.processed,
        "total": r.total,
        "ok": r.succeeded,
        "amount": format(
            sum((Decimal(group.get("amount", "0")) for group in r.stats.values()), Decimal("0.00")), "f"
        ),
        "failed": r.failed,
        "stats": r.stats,
        "selected": sum(g["selected"] for g in r.stats.values()),
        "revision": r.revision,
        "warehouse": r.warehouse,
        "warehouse_name": r.warehouse_name,
        "invoice": r.invoice,
        "document": r.document,
        "stopping": r.stop,
        "started": bool(r.started),
        "submitting": r.submitting,
        "expires": timezone.localtime(r.expires).strftime("%d.%m, %H:%M"),
        "finished": r.state in TERMINAL,
    }


def goods_label(g):
    return {k: g.get(k, "") for k in ("id", *products.ATTRS, "retail", "buy", "unit", "category")}


def line_data(line, run):
    return {
        "id": line.id,
        "row": line.row,
        "sheet": line.sheet,
        "source": line.source,
        "title": line.title,
        "group": line.group,
        "state": line.state,
        "selected": line.selected,
        "method": line.method,
        "ai_used": line.ai_used,
        "good": line.good,
        "note": line.note,
        "before": line.before,
        "after": line.after,
        "planned": line.after
        if line.method == "manual"
        else products.plan(run, line.source)[0]
        if (run.pricing or run.write_fields) and run.state == "review"
        else {},
        "observed": line.observed,
        "new": line.new_item,
        "created": line.created_good,
        "candidates": line.candidates,
    }


def filtered(r, args):
    qs = r.lines.all()
    group = args.get("group", "")
    if not group and r.state == "review" and r.pricing.get("only_up"):
        qs = qs.exclude(group="filtered")
    if group in review.GROUPS:
        qs = qs.filter(group=group)
    elif group == "attention":
        qs = qs.filter(group__in=("error", "check"))
    elif group == "selected":
        qs = qs.filter(selected=True)
    elif group == "ignored":
        qs = qs.filter(selected=False)
    elif group == "issues":
        qs = qs.filter(state__in=["failed", "unknown", "created_only"])
    elif group in {"ok", "skipped", "pending"}:
        qs = qs.filter(state=group)
    value = args.get("q", "").strip()[:90]
    if value:
        f = (
            Q(title__icontains=value)
            | Q(source__sku__icontains=value)
            | Q(source__title__icontains=value)
            | Q(source__barcode__icontains=value)
            | Q(source__new_barcode__icontains=value)
            | Q(source__new_sku__icontains=value)
            | Q(before__barcode__icontains=value)
            | Q(before__sku__icontains=value)
            | Q(after__barcode__icontains=value)
            | Q(after__sku__icontains=value)
            | Q(new_item__barcode__icontains=value)
            | Q(new_item__sku__icontains=value)
        )
        if value.isascii() and value.isdigit() and len(value) <= 14:
            f |= Q(good=int(value)) | Q(row=int(value))
        qs = qs.filter(f)
    return qs


def get_reference(r):
    draft = get_object_or_404(Draft.objects.only("reference"), run=r)
    return unseal(draft.reference, f"catalog:{r.pk}")


@require_GET
@api
def state(request, job):
    r = current(request, job)
    if r.state == "review" and r.expires <= timezone.now():
        with transaction.atomic():
            r = current(request, job, True)
            if r.state == "review" and r.expires <= timezone.now():
                finish(r, "expired", "Срок черновика истёк. Загрузите файл ещё раз.")
                r.refresh_from_db()
    data = compact(r)
    if request.GET.get("light") == "1":
        if r.started:
            data["recent"] = [
                line_data(line, r)
                for line in r.lines.filter(changed__isnull=False).order_by("-changed", "-seq")[:8]
            ]
        return JsonResponse(data)
    if r.state == "review" and r.kind != "rollback":
        ref = get_reference(r)
        if r.ai_status in ("ready", "local"):
            data.update(
                available=request.user.account.available_tokens,
                charge=r.lines.filter(ai_used=True, selected=True).count(),
            )
        data["options"] = {k: ref[k] for k in ("sheets", "warehouses", "categories", "units")}
        data["create"] = ref["perms"].get("storages_goods_create_access") is True
        data["selection"] = r.selection
        data["notes"] = r.notes
        data["needs_mapping"] = any(s.get("uncertain") for s in r.selection.values())
        data["catalog_count"] = len(ref["goods"])
        if r.kind == "receipt" and r.warehouse and not data["options"]["warehouses"]:
            data["warehouse"] = None
    if r.state == "review" or r.started:
        qs = filtered(r, request.GET)
        if r.state == "running":
            qs = qs.order_by("-changed", "seq")
        elif r.state in TERMINAL:
            qs = qs.order_by(
                Case(
                    When(state="ok", then=Value(1)),
                    When(state="skipped", then=Value(2)),
                    default=Value(0),
                    output_field=IntegerField(),
                ),
                "seq",
            )
        pager = Paginator(qs, 40)
        page = pager.get_page(request.GET.get("page"))
        data.update(
            {
                "rows": [line_data(line, r) for line in page],
                "found": pager.count,
                "page": page.number,
                "pages": pager.num_pages,
            }
        )
        if r.state == "review" and r.kind != "rollback":
            keys = {k for line in data["rows"] for k in line["candidates"]}
            data["candidates"] = [goods_label(g) for g in ref["goods"] if g["id"] in keys]
    return JsonResponse(data)


@require_GET
@api
def find_goods(request, job):
    r = current(request, job)
    if r.state != "review" or r.expires <= timezone.now():
        raise UserError("Черновик недоступен.", 409)
    take(f"find:{r.user_id}", 180, 60)
    q = norm(request.GET.get("q", "")[:90])
    rows = get_reference(r)["goods"]
    words = q.split()
    picks = []
    exact = []
    for g in rows:
        values = [norm(g[f]) for f in ("id", "title", "sku", "barcode")]
        if q and q in values:
            exact.append(goods_label(g))
        elif len(picks) < 30 and all(w in " ".join(values) for w in words):
            picks.append(goods_label(g))
    return JsonResponse({"rows": (exact + picks)[:30]})


def advance(r):
    r.revision += 1
    r.updated = timezone.now()
    r.stats = review.stats(r)
    r.save()
    return JsonResponse(compact(r))


def validate_basis(selection, rule):
    if not rule:
        return
    calculated = rule["source"] in ("markup", "margin")
    if not calculated and rule["adjust"] == "none" and rule["update_buy"] and not rule.get("only_up"):
        return
    field = "buy" if calculated else "retail"
    if any(field not in spec["mapping"] for spec in selection.values()):
        label = "закупочной цены" if calculated else "цены продажи"
        raise UserError(f"Для этого правила укажите столбец {label} на каждом выбранном листе.")


def configure_fields(run, raw):
    if run.kind != "price" or run.indexed:
        raise UserError("Для этой операции состав полей задан.")
    write = products.validate_fields(raw)
    mapping = set().union(*(s["mapping"].keys() for s in run.selection.values()))
    calculated = run.pricing.get("source") in ("margin", "markup")
    for f in write:
        if f == "retail" and calculated and "buy" in mapping:
            continue
        if f not in mapping and "new_" + f not in mapping:
            raise UserError(f"Укажите столбец для поля «{LABELS[f]}» или снимите флажок.")
    original = products.fields(run)
    run.write_fields = write
    if "retail" not in write:
        run.pricing = {}
    elif run.pricing:
        run.pricing["update_buy"] = "buy" in write
    return tuple(write) != original


@require_POST
@api
@transaction.atomic
def revise(request, job):
    data = payload(request)
    run = editable(request, job, data)
    action = data.get("action")
    if run.kind == "rollback":
        if action != "recheck" or set(data) != {"action", "revision"}:
            raise UserError("Откат возможен только для всего списка. Изменение строк недоступно.", 409)
        take(f"rollback:{request.user.id}", 20, 600)
        run.lines.all().delete()
        run.state = "preparing"
        run.stats = {}
        run.updated = timezone.now()
        run.revision += 1
        run.message = "Повторно сверяем весь список с YCLIENTS"
        run.save()
        return JsonResponse(compact(run), status=202)
    if action == "regular":
        from .documents import restore

        restore(run)
    elif action == "mapping":
        if run.indexed:
            raise UserError("При индексации столбцы определяет каталог.")
        book = unseal(run.draft.workbook, f"book:{run.pk}")
        run.selection = review.mappings(book, data.get("sheets"), run.kind)
        if "fields" in data:
            configure_fields(run, data["fields"])
        if run.kind == "receipt" or "retail" in products.fields(run):
            validate_basis(run.selection, run.pricing)
        run.lines.all().delete()
        run.state = "preparing"
        run.message = "Собираем таблицу по выбранным столбцам"
        audit("run.mapping", run.user, "Обновлена схема столбцов.", run)
    elif action == "fields":
        if configure_fields(run, data.get("fields")):
            run.state = "preparing"
            run.message = "Сверяем выбранные поля"
            audit("run.fields", run.user, ", ".join(LABELS[k] for k in run.write_fields), run)
    elif action in ("pricing", "sample"):
        try:
            new_rule = pricing.rule(data.get("pricing"))
        except ValueError as exc:
            raise UserError(str(exc)) from exc
        if run.kind == "receipt":
            new_rule["update_buy"] = True
            new_rule.pop("only_up", None)
        if run.indexed:
            if new_rule["source"] == "file":
                raise UserError("Для индексации выберите источник из каталога.")
            if (
                new_rule["source"] in ("markup", "margin")
                and get_reference(run)["perms"].get("storages_goods_prime_cost_view_access") is not True
            ):
                raise UserError("Для этого расчёта нужен доступ к себестоимости в YCLIENTS.")
            new_rule["update_buy"] = False
        elif new_rule["source"] == "index":
            raise UserError("Индексация доступна только из каталога.")
        validate_basis(run.selection, new_rule)
        if action == "sample":
            take(f"price_preview:{request.user.pk}", 180, 60)
            for title, row, src in run.lines.exclude(method="manual").values_list("title", "row", "source")[
                :60
            ]:
                try:
                    example = pricing.sample(src, new_rule)
                except ValueError as exc:
                    raise UserError(str(exc)) from exc
                if example:
                    return JsonResponse({"row": row, "title": title, **example})
            return JsonResponse({})
        before_fields = products.fields(run)
        if run.kind == "price" and run.write_fields:
            run.write_fields = (
                ["retail"]
                + (["buy"] if new_rule["update_buy"] else [])
                + [k for k in before_fields if k not in PRICES]
            )
        if new_rule == pricing.rule({}):
            new_rule = {}
        if run.pricing != new_rule or products.fields(run) != before_fields:
            run.pricing = new_rule
            run.state = "preparing"
            run.message = "Пересчитываем цены из исходных значений"
            audit("run.pricing", run.user, pricing.describe(new_rule), run)
    elif action == "bulk":
        mode = data.get("mode")
        if mode not in ("include", "exclude"):
            raise UserError("Проверьте действие.")
        qs = filtered(run, {"group": text(data.get("group", ""), 16), "q": text(data.get("q", ""), 90)})
        if mode == "exclude":
            qs.update(selected=False, excluded=True)
        else:
            qs.filter(group__in=review.READY).update(selected=True, excluded=False)
    elif action == "warehouse":
        if run.kind != "receipt":
            raise UserError("Неизвестная операция.")
        ref = get_reference(run)
        target = positive(data.get("warehouse"))
        place = next((x for x in ref["warehouses"] if x["id"] == target), None)
        if not place:
            raise UserError("Выберите доступный склад.")
        run.warehouse = target
        run.warehouse_name = place["title"]
        run.invoice = text(data.get("invoice", ""), 100)
        by_id = {g["id"]: g["stock"].get(str(target), "0") for g in ref["goods"]}
        rows = list(run.lines.filter(good__isnull=False))
        for line in rows:
            line.before["qty"] = by_id.get(line.good, "0")
        Line.objects.bulk_update(rows, ["before"], batch_size=200)
    else:
        line = get_object_or_404(Line, run=run, pk=positive(data.get("id")))
        review.edit(line, run, get_reference(run) if action not in ("select", "skip") else {}, data)
    return advance(run)


@require_POST
@api
def launch(request, job):
    data = payload(request)
    if data.get("confirm") is not True:
        raise UserError("Подтвердите операцию.")
    try:
        with transaction.atomic():
            run = editable(request, job, data)
            if not request.user.account.allowed:
                raise UserError("Для запуска нужна действующая подписка.", 403)
            lines = list(run.lines.filter(selected=True))
            if run.kind == "rollback":
                rollback.validate(run, lines, data)
            else:
                review.validate_launch(run, lines)
            if run.ai_status in ("ready", "local") and data.get("verified") is not True:
                raise UserError("Сверьте распознанные строки с оригиналом и подтвердите результат.")
            if type(data.get("count")) is not int or data.get("count") != len(lines):
                raise UserError("Состав изменился. Проверьте количество строк.", 409)
            if run.kind == "receipt":
                if data.get("warehouse") != run.warehouse or data.get("invoice") != run.invoice:
                    raise UserError("Склад или накладная изменились. Проверьте ещё раз.", 409)
                from .yclients import transaction_cost

                total = format(sum(transaction_cost(line.after) for line in lines), "f")
                if data.get("amount") != total:
                    raise UserError("Сумма приёмки изменилась. Проверьте стоимость и количество.", 409)
                if type(data.get("create")) is not int or data.get("create") != sum(
                    bool(line.new_item) for line in lines
                ):
                    raise UserError("Подтвердите количество создаваемых карточек.")
                run.fingerprint = digest("receipt", run.company, run.warehouse, norm(run.invoice))
                prior = (
                    Run.objects.filter(
                        kind="receipt",
                        company=run.company,
                        state__in=("queued", "running", "done", "partial", "uncertain"),
                    )
                    .exclude(pk=run.pk)
                    .exclude(rollbacks__state="done")
                )
                if (
                    prior.filter(Q(fingerprint=run.fingerprint) | Q(file_hash=run.file_hash))
                    .exclude(state="partial", document="", submitting=False)
                    .exists()
                ):
                    raise UserError(
                        "Такая накладная или этот файл уже отправлялись. Сверьте историю и документы YCLIENTS.",
                        409,
                    )
            from .tokens import reserve

            reserve(run, lines, data.get("charge"))
            run.lines.filter(selected=True).update(state="pending")
            run.lines.filter(selected=False).update(state="skipped")
            run.state = "queued"
            run.total = len(lines)
            run.updated = timezone.now()
            run.revision += 1
            run.message = "Запуск подтверждён"
            run.save()
            # Retain only the selected projection and the run history, never the source workbook.
            Draft.objects.filter(run=run).delete()
            run.selection = {}
            run.notes = []
            run.save(update_fields=["selection", "notes"])
            audit("run.queued", request.user, f"Подтверждено позиций — {run.total}.", run)
            return JsonResponse(compact(run), status=202)
    except IntegrityError as exc:
        raise UserError(
            "Для этого филиала уже выполняется операция. Дождитесь её завершения.", 409
        ) from exc


@require_POST
@api
@transaction.atomic
def cancel(request, job):
    run = current(request, job, True)
    if run.state in TERMINAL:
        return JsonResponse(compact(run))
    if run.state == "running":
        if run.submitting:
            raise UserError("Документ уже отправляется. Дождитесь проверки результата.", 409)
        run.stop = True
        run.save(update_fields=["stop"])
        audit("run.stop", request.user, "Запрошена остановка.", run)
    else:
        finish(run, "cancelled", "Отменено пользователем.")
        run.refresh_from_db()
    return JsonResponse(compact(run))


def table_file(rows, filename):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter

    book = Workbook(write_only=True)
    sheet = book.create_sheet("Товары")
    sheet.freeze_panes = "B2"
    for i in range(1, 16):
        sheet.column_dimensions[get_column_letter(i)].width = 42 if i in (3, 12, 13) else 21
    for n, row in enumerate(rows):
        out = []
        for value in row:
            cell = WriteOnlyCell(sheet, value=value)
            if isinstance(value, str):
                # Prevent formulas even for external names starting with =, +, @ or -.
                cell.data_type = "s"
            if n == 0:
                cell.font = Font(name="Calibri", bold=True, color="FFFFFF")
                cell.fill = PatternFill("solid", fgColor="285CDE")
            out.append(cell)
        sheet.append(out)
    buf = io.BytesIO()
    book.save(buf)
    response = HttpResponse(
        buf.getvalue(), content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )
    response["Content-Disposition"] = f'attachment; filename="{filename}.xlsx"'
    return response


@require_GET
@login_required
def export(request, job):
    r = current(request, job)
    if r.state not in TERMINAL or not r.started:
        raise UserError("Протокол будет доступен после завершения.")
    take(f"export:{r.user_id}", 10, 60)

    def report():
        yield [
            "Лист",
            "Строка",
            "Товар",
            "ID YCLIENTS",
            "Артикул",
            "Штрихкод",
            "Продажа до",
            "Продажа после",
            "Закупка до",
            "Закупка после",
            "Принято",
            "Результат",
            "Комментарий",
            "Склад",
            "Документ",
            "Операция",
            "Исходный запуск",
            "Остаток до",
            "Остаток после",
            "Удалена новая карточка",
            *[s for k in products.ATTRS for s in (LABELS[k] + " до", LABELS[k] + " после")],
        ]
        for line in r.lines.iterator(chunk_size=300):
            before = line.before
            after = line.observed
            yield [
                line.sheet,
                line.row,
                line.title,
                line.good,
                line.source.get("sku", ""),
                line.source.get("barcode", ""),
                before.get("retail"),
                after.get("retail"),
                before.get("buy"),
                after.get("buy"),
                after.get("received"),
                {
                    "ok": "Выполнено",
                    "skipped": "Пропущено",
                    "failed": "Ошибка",
                    "unknown": "Сверить",
                    "created_only": "Карточка создана",
                }.get(line.state, "Не выполнено"),
                line.note,
                r.warehouse_name,
                r.document,
                r.get_kind_display(),
                str(r.rollback_of_id or ""),
                before.get("qty"),
                after.get("qty", after.get("balance")),
                "Да" if after.get("removed") else "",
                *[v for k in products.ATTRS for v in (before.get(k), after.get(k))],
            ]

    return table_file(report(), "updater-" + str(r.pk)[:12])


@require_GET
def example(request, kind):
    if kind not in ("price", "receipt"):
        raise UserError("Неизвестный тип файла.")
    rows = [
        ["Артикул", "Штрихкод", "Наименование", "Цена закупки", "Цена продажи"],
        ["A-0042", "4600000000015", "Шампунь увлажняющий, 250 мл", 890, 1390],
        ["B-0138", "4600000000022", "Маска питательная, 150 мл", 1200, 1850],
    ]
    if kind == "receipt":
        for row, v in zip(rows, ["Количество", 5, 3], strict=True):
            row.append(v)
    return table_file(rows, "updater-" + kind)
