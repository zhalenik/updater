"""A reversal is a separate, immutable batch. A search or client payload can never select its rows."""

from collections import Counter
from decimal import Decimal

from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_POST

from catalog.matching import EDITABLE, IDENTITY, LABELS, PRICES, Index
from catalog.numbers import key, number

from . import jobs, products, review
from .models import Account, Line, Run
from .security import UserError, api, audit, payload, take
from .yclients import UNKNOWN, YCError, allowed, blocked, item, sanitized

OPEN = ("preparing", "reading", "review", "queued", "running")
LINKED = (*OPEN, "done")
MISSING = "Нет полного протокола подтверждённых изменений. Откат остановлен."
OUTDATED = "После сверки данные изменились. Откройте исходную операцию и повторите проверку."
LAYOUT = ("id", "unit_id", "service_unit_id", "category_id", "ratio")
RAW = {"sku": "article", "buy": "actual_cost", "retail": "cost"}
LENGTHS = {"title": 250, "sku": 120, "barcode": 128, "comment": 500}


def remember(line, raw):
    """Keep the original values of fields that will be written, including blanks and whitespace."""
    for name in line.after:
        original = raw.get(RAW.get(name, name))
        if name in LENGTHS:
            if original is None:
                original = ""
            if isinstance(original, str) and len(original) <= LENGTHS[name] and "\x00" not in original:
                line.before[name] = original
            elif str(original) != line.before.get(name):
                line.before["incomplete"] = True
        elif original is not None and original != "":
            if Decimal(str(original)) != Decimal(line.before[name]):
                line.before["incomplete"] = True


def meta(run):
    if run.kind == "rollback":
        return {
            "source": str(run.rollback_of_id or ""),
            "receipt": bool(run.document),
            "created": run.rollback_meta.get("created_cards", 0),
            "removed": run.receipt_removed,
            "original_total": run.rollback_meta.get("original_total", run.total),
            "source_uncertain": bool(run.rollback_meta.get("source_uncertain")),
        }
    if not run.can_reverse:
        return None
    existing = run.rollbacks.filter(user_id=run.user_id, state__in=LINKED).only("id", "state").first()
    return {"id": str(existing.pk), "state": existing.state} if existing else {"available": True}


@require_POST
@api
def start(request, job):
    from .imports import current, pending_count

    data = payload(request)
    take(f"rollback:{request.user.id}", 20, 600)
    try:
        with transaction.atomic():
            source = current(request, job, True)
            if not source.can_reverse or source.state not in jobs.TERMINAL:
                raise UserError("В этом протоколе нет завершённой операции для отката.", 409)
            if type(data.get("revision")) is not int or data["revision"] != source.revision:
                raise UserError("Протокол изменился. Обновите страницу.", 409)
            if set(data) != {"revision"}:
                raise UserError("Откат возможен только для операции целиком.")
            existing = source.rollbacks.filter(user=request.user, state__in=LINKED).first()
            if existing:
                return JsonResponse({"url": f"/app/runs/{existing.pk}/"})
            account = Account.objects.select_for_update().get(user=request.user)
            conn = source.connection
            if (
                conn.user_id != request.user.id
                or conn.company != source.company
                or conn.state != "active"
                or account.active_connection_id != conn.pk
            ):
                raise UserError("Выберите исходный филиал в меню и проверьте подключение к YCLIENTS.", 409)
            if not account.allowed:
                raise UserError("Для отката нужна действующая подписка.", 403)
            if pending_count(request.user) >= 4:
                raise UserError("Завершите или отмените один из четырёх открытых черновиков в истории.")
            if Run.objects.filter(company=source.company, state__in=jobs.WRITING).exists():
                raise UserError("Дождитесь окончания операции в этом филиале.", 409)
            receipt = source.kind == "receipt"
            if receipt and source.rollbacks.filter(state="uncertain").exists():
                raise UserError(
                    "Отмена приёмки не подтверждена. Сначала сверьте документ в YCLIENTS с поддержкой.", 409
                )
            cards = source.lines.filter(created_good=True, state="ok").count() if receipt else 0
            run = Run.objects.create(
                user=request.user,
                connection=conn,
                company=source.company,
                generation=conn.generation,
                kind="rollback",
                rollback_of=source,
                receipt_removed=receipt and source.rollbacks.filter(receipt_removed=True).exists(),
                filename=source.filename,
                branch=conn.title,
                storages=source.storages,
                warehouse=source.warehouse if receipt else None,
                warehouse_name=source.warehouse_name if receipt else "",
                invoice=source.invoice if receipt else "",
                document=source.document if receipt else "",
                total=source.succeeded,
                rollback_meta={
                    "created_cards": cards,
                    "original_total": source.total,
                    "source_uncertain": source.state == "uncertain",
                },
                message="Сверяем протокол с YCLIENTS. Изменения ещё не отправлены.",
            )
            audit(
                "rollback.preview",
                request.user,
                f"Проверка отката № {str(source.id)[:8]}. Позиций — {run.total}.",
                run,
            )
            return JsonResponse({"url": f"/app/runs/{run.pk}/"}, status=201)
    except IntegrityError as exc:
        raise UserError("Проверка уже запущена. Откройте историю.", 409) from exc


def origin(run):
    source = Run.objects.filter(
        pk=run.rollback_of_id, user_id=run.user_id, connection_id=run.connection_id, company=run.company
    ).first()
    if (
        run.kind != "rollback"
        or not source
        or not source.can_reverse
        or source.succeeded != run.total
        or source.state not in jobs.TERMINAL
        or bool(run.document) != (source.kind == "receipt")
        or source.document != run.document
        or (
            run.document
            and (
                source.warehouse != run.warehouse
                or source.invoice != run.invoice
                or source.total != source.succeeded
            )
        )
    ):
        raise UserError(MISSING, 409)
    originals = list(source.lines.filter(state="ok", selected=True))
    if (
        not originals
        or len(originals) != run.total
        or not all(o.good for o in originals)
        or len({o.good for o in originals}) != len(originals)
    ):
        raise UserError(MISSING, 409)
    return source, originals


def price_target(old):
    if not old.after or set(old.after) - set(EDITABLE) or old.before.get("incomplete"):
        raise UserError(MISSING)
    if old.before.get("id") != old.good or old.observed.get("id") != old.good:
        raise UserError(MISSING)
    result = {}
    for f, new in old.after.items():
        if f not in old.before or old.observed.get(f) != new:
            raise UserError(MISSING)
        value = old.before[f]
        if f in PRICES or f in products.THRESHOLDS:
            if not isinstance(value, str) or number(value, f in products.THRESHOLDS, True) != value:
                raise UserError(
                    f"{LABELS[f]} — нет точного исходного числа. Автоматический откат недоступен."
                )
        elif not isinstance(value, str) or len(value) > LENGTHS[f] or (f == "title" and not value.strip()):
            raise UserError(MISSING)
        result[f] = value
    return result


def normalized(field, value):
    return sanitized(value, LENGTHS[field]) if field in LENGTHS else value


def masked(g, perms):
    if g and perms.get("storages_goods_prime_cost_view_access") is not True:
        return {**g, "buy": ""}
    return g


def base_line(run, old, good):
    existing = good or {}
    return Line(
        run=run,
        sheet=old.sheet,
        row=old.row,
        seq=old.seq,
        good=old.good,
        method="catalog",
        title=existing.get("title") or old.observed.get("title") or old.title,
        source={k: existing.get(k, old.observed.get(k, old.source.get(k, ""))) for k in IDENTITY},
        before=review.snapshot(existing, run.warehouse) if good else {},
        group="matched",
        selected=True,
    )


def conflict(row, note):
    row.group = "error"
    row.selected = False
    row.note = note[:400]


def price_check(old, line, good, perms, idx=None):
    line.after = price_target(old)
    if perms.get("storages_goods_prime_cost_view_access") is not True:
        if "buy" in line.after:
            del line.after["buy"]
            raise UserError("Недостаточно прав для сверки себестоимости.")
    if not good:
        raise UserError("Товар не найден в исходном филиале.")
    reason = blocked(good, "price")
    if reason:
        raise UserError(reason)
    for field in line.after:
        if not allowed(perms, field):
            raise UserError(f"Недостаточно прав на поле «{LABELS[field]}».")
    if any(old.observed.get(k) != good.get(k) for k in LAYOUT):
        raise UserError("Изменились категория или единицы измерения товара.")
    # Check every field the original run wrote, even if some have already reverted.
    restored = all(good[f] == normalized(f, v) for f, v in line.after.items())
    for name in IDENTITY:
        if name not in line.after and old.observed.get(name) != good[name]:
            raise UserError(f"Карточка изменилась после операции. Проверьте поле «{LABELS[name]}».")
    if restored:
        line.group = "same"
        line.note = "Уже восстановлено. Повторной записи не будет."
        return
    changed = {field: old.observed[field] for field in line.after if old.observed[field] != good[field]}
    if changed:
        line.source["expected"] = changed
        if len(changed) == 1:
            raise UserError(f"{LABELS[next(iter(changed))]} — после операции значение изменилось.")
        raise UserError("Несколько полей изменились после операции. Сверьте их с протоколом.")
    if idx is not None:
        for field in IDENTITY:
            code = key(line.after.get(field), field)
            if code and idx.by[field].get(code, set()) - {old.good}:
                raise UserError(f"{LABELS[field]} уже используется в другой карточке.")
    if set(line.after).intersection(products.THRESHOLDS):
        low, high = (line.after.get(f, good.get(f)) for f in products.THRESHOLDS)
        if low and high and Decimal(low) > Decimal(high) > 0:
            raise UserError("После восстановления критичный остаток превысит желаемый.")
    line.note = "Вернём исходные значения."


def plan(run, api, perms, source, originals):
    goods = api.catalog(lambda n: jobs.touch(run, f"Проверяем весь список · в каталоге {n}"))
    idx = Index(goods)
    if source.kind == "receipt":
        from . import reverse_receipt

        return reverse_receipt.plan(run, api, perms, source, originals, idx)
    result = []
    for old in originals:
        live = masked(idx.items.get(old.good, {}), perms)
        line = base_line(run, old, live)
        try:
            price_check(old, line, live, perms, idx)
        except UserError as exc:
            conflict(line, str(exc))
        result.append(line)
    codes = Counter(
        (k, key(r.after[k], k)) for r in result for k in IDENTITY if k in r.after and key(r.after[k], k)
    )
    for line in result:
        for k in IDENTITY:
            if k in line.after and codes[(k, key(line.after[k], k))] > 1:
                conflict(line, f"{LABELS[k]} повторяется в исходном списке.")
    return result


def prepare(run):
    source, originals = origin(run)
    api = jobs.connector(run)
    perms = api.permissions()
    lines = plan(run, api, perms, source, originals)
    with transaction.atomic():
        current = Run.objects.select_for_update().get(pk=run.pk)
        jobs.guard(run)
        if current.expires <= timezone.now():
            raise jobs.Stopped()
        current.lines.all().delete()
        Line.objects.bulk_create(lines, batch_size=200)
        current.stats = review.stats(current)
        current.state = "review"
        current.revision += 1
        current.updated = timezone.now()
        n = current.stats["error"]["count"]
        current.message = (
            "Сначала устраните расхождения. Изменения не отправлены."
            if n
            else "Сверены все подтверждённые позиции. Проверьте список перед откатом."
        )
        current.save()
        audit(
            "rollback.checked",
            current.user,
            f"Проверено позиций — {len(lines)}. Расхождений — {n}.",
            current,
        )


def validate(run, lines, data=None):
    source, originals = origin(run)
    if len(lines) != len(originals) or run.lines.count() != run.total:
        raise UserError("Нельзя откатить часть списка. Устраните все расхождения и повторите сверку.", 409)
    if run.user.account.active_connection_id != run.connection_id:
        raise UserError("Для отката выберите исходный филиал.", 409)
    if run.ai_mode or run.ai_reserved or run.ai_charged or run.write_fields:
        raise UserError(MISSING, 409)
    if data is not None:
        keys = {"confirm", "revision", "count", "rollback_of"}
        if source.kind == "receipt":
            keys |= {"document", "remove_cards"}
            if (
                data.get("document") != source.document
                or type(data.get("remove_cards")) is not int
                or data.get("remove_cards") != sum(old.created_good for old in originals)
            ):
                raise UserError("Подтвердите номер документа и количество удаляемых карточек.")
        if data.get("rollback_of") != str(source.pk) or set(data) != keys:
            raise UserError("Подтвердите откат всей операции.")
    for line, old in zip(lines, originals, strict=True):
        if (
            line.seq != old.seq
            or line.good != old.good
            or line.group not in ("matched", "same")
            or not line.selected
            or line.ai_used
            or line.created_good
            or line.state != ("review" if data is not None else "pending")
        ):
            raise UserError(MISSING, 409)
        if source.kind == "price" and line.after != price_target(old):
            raise UserError(MISSING, 409)
        if source.kind == "receipt" and line.after != receipt_target(old):
            raise UserError(MISSING, 409)
    return source, originals


def receipt_target(old):
    return {"qty": old.before.get("qty"), "remove": old.created_good, "received": old.after.get("qty")}


def check_batch(lines, fresh):
    bad = 0
    for line, checked in zip(lines, fresh, strict=True):
        if (
            checked.group == "error"
            or checked.group != line.group
            or checked.good != line.good
            or checked.after != line.after
            or checked.before != line.before
        ):
            jobs.write_line(line, "failed", checked.note if checked.group == "error" else OUTDATED)
            bad += 1
    if bad:
        raise UserError(
            f"Расхождений при повторной сверке — {bad}. Запись не начиналась. Повторите проверку из исходного протокола."
        )


def progress(run):
    run.processed += 1
    run.succeeded += 1
    Run.objects.filter(pk=run.pk, state="running").update(
        processed=run.processed, succeeded=run.succeeded, updated=timezone.now()
    )


def ensure_raw(raw, target):
    for name, value in target.items():
        exact = raw.get(RAW.get(name, name))
        if name in LENGTHS:
            if ("" if exact is None else str(exact)) != value:
                return False
        elif exact is None or exact == "" or Decimal(str(exact)) != Decimal(value):
            return False
    return True


def restore_prices(run, api, perms, lines, originals):
    for i, (line, old) in enumerate(zip(lines, originals, strict=True), start=1):
        jobs.guard(run)
        jobs.touch(run, f"Восстанавливаем товары · {i} из {len(lines)}")
        sent = False
        try:
            raw = api.read(line.good)
            before = masked(item(raw, run.company), perms)
            checked = base_line(run, old, before)
            price_check(old, checked, before, perms)
            if (
                checked.before != line.before
                or checked.group != line.group
                or checked.after != line.after
                or not ensure_raw(raw, line.after if line.group == "same" else old.after)
            ):
                raise UserError(OUTDATED)
            fresh = before
            if line.group != "same":
                jobs.write_line(line, "inflight", "Восстанавливаем значения")
                api.restore_card(raw, line.after)
                sent = True
                after = api.read(line.good)
                fresh = masked(item(after, run.company), perms)
                if (
                    not ensure_raw(after, line.after)
                    or any(fresh[k] != normalized(k, line.after.get(k, before[k])) for k in EDITABLE)
                    or any(fresh[k] != before[k] for k in LAYOUT)
                ):
                    raise YCError(UNKNOWN, unknown=True)
            observed = review.snapshot(fresh)
            observed.update(line.after)
            observed["stock"] = {
                str(w["id"]): fresh.get("stock", {}).get(str(w["id"]))
                for w in run.storages
                if allowed(perms, "read", w["id"])
            }
            jobs.write_line(
                line, "ok", "Восстановлено и проверено" if sent else "Уже было восстановлено", observed
            )
            progress(run)
        except (UserError, jobs.Stopped) as exc:
            unknown = sent or getattr(exc, "unknown", False)
            if unknown:
                jobs.write_line(line, "unknown", UNKNOWN)
                raise YCError(UNKNOWN, unknown=True) from exc
            if not isinstance(exc, jobs.Stopped):
                jobs.write_line(line, "failed", str(exc))
            raise
    jobs.finish(run, "done", "Исходные значения всего списка проверены в YCLIENTS. Откат завершён.")


def execute(run, api, perms, lines):
    source, originals = validate(run, lines)
    fresh = plan(run, api, perms, source, originals)
    check_batch(lines, fresh)
    jobs.guard(run)
    if source.kind == "receipt":
        from . import reverse_receipt

        reverse_receipt.execute(run, api, perms, source, originals, lines)
    else:
        restore_prices(run, api, perms, lines, originals)
