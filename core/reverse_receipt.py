"""Cancel only our own unchanged receipt. Never set an absolute stock quantity."""

from datetime import datetime, timedelta
from decimal import Decimal

from django.db import transaction
from django.utils import timezone

from . import jobs, review
from .models import Line, Run
from .rollback import LAYOUT, MISSING, base_line, conflict, masked, progress, receipt_target
from .security import UserError
from .yclients import UNKNOWN, YCError, allowed, amount, blocked, item, optional_id, transaction_cost

DOCUMENT = "Состав документа в YCLIENTS изменился. Откат приёмки заблокирован."
ACTIVITY = "Есть последующие складские операции. Отменить приход безопасно не получится."
NEW = "Новая карточка изменилась или использовалась после создания. Удаление заблокировано."
UNVERIFIED = "Не удалось подтвердить отмену прихода. Проверьте документ и остатки в YCLIENTS. Повторная отправка заблокирована."


def gone(api, document):
    try:
        doc = api.storage_document(document)
    except YCError as exc:
        if exc.code != 404:
            raise
    else:
        if not (doc.get("deleted") is True and str(doc.get("id")) == document):
            return False
    try:
        rows = api.transactions(document)
    except YCError as exc:
        if exc.code == 404:
            return True
        raise
    return isinstance(rows, list) and all(
        isinstance(t, dict) and str(t.get("document_id")) == document and t.get("deleted") is True
        for t in rows
    )


def permission(source, api, perms, created):
    if not allowed(perms, "undo_receipt", source.warehouse) or source.warehouse not in {
        w["id"] for w in api.warehouses(perms)
    }:
        raise UserError("Нет доступа к складу или права удалять складские операции.")
    if created and (
        not allowed(perms, "undo_creation")
        or perms.get("storages_goods_prime_cost_view_access") is not True
    ):
        raise UserError(
            "Для удаления созданных карточек нужны права на все склады, себестоимость и удаление товаров."
        )


def document(api, source, originals):
    doc = api.storage_document(source.document)
    expected = f"Приёмка {source.invoice} · Updater {str(source.id)[:12]}"
    if (
        str(doc.get("id")) != source.document
        or str(doc.get("type_id")) != "3"
        or str(doc.get("storage_id")) != str(source.warehouse)
        or str(doc.get("company_id")) != str(source.company)
        or doc.get("deleted")
        or doc.get("comment") != expected
        or doc.get("is_paid")
        or doc.get("finance_transactions")
        or doc.get("payment_id")
        or doc.get("bill_id")
    ):
        raise UserError(DOCUMENT)
    if api.finances(source.document) != []:
        raise UserError("У документа есть связанная оплата. Проверьте приёмку и финансы в YCLIENTS.")
    txs = api.transactions(source.document)
    if not jobs.verify_transactions(source, originals, txs):
        raise UserError(DOCUMENT)
    by_good = {old.good: old for old in originals}
    ids = set()
    for t in txs:
        pk = optional_id(t.get("id"))
        good = optional_id(t.get("good_id"))
        if (
            not pk
            or pk in ids
            or not good
            or str(t.get("type_id")) != "3"
            or str(t.get("operation_unit_type")) != "1"
            or amount(t.get("discount")) != "0"
            or amount(t.get("cost")) != amount(transaction_cost(by_good[good].after))
            or t.get("is_consignment_good")
            or any(
                t.get(k) not in (0, "0", None, "")
                for k in ("record_id", "client_id", "supplier_id", "service_id", "pkg_amount")
            )
        ):
            raise UserError(DOCUMENT)
        ids.add(pk)
    return ids


def check_movements(run, api, source, originals, ids):
    # Check the complete changed-after window, not simply the balance. A sale and a
    # compensating receipt can leave exactly the same quantity on the shelf.
    cutoff = source.started.replace(microsecond=0) - timedelta(seconds=1)
    affected = {old.good for old in originals}
    found = set()
    seen = set()
    for page in range(1, 101):
        jobs.touch(run, f"Проверяем движения после приёмки · страница {page}")
        rows = api.movements(cutoff, page)
        for t in rows:
            good = t.get("good")
            code = optional_id(good.get("id")) if isinstance(good, dict) else 0
            pk = optional_id(t.get("id"))
            if not pk or not code or pk in seen:
                raise UserError("Не удалось полностью сверить движения товаров. Отмена заблокирована.")
            seen.add(pk)
            if code not in affected:
                continue
            if str(t.get("document_id")) == source.document:
                if pk in ids:
                    found.add(pk)
                    continue
                if not ids and t.get("deleted") is True:
                    continue
                raise UserError(DOCUMENT)
            for name in ("create_date", "last_change_date"):
                try:
                    when = datetime.fromisoformat(t.get(name))
                except (TypeError, ValueError) as exc:
                    raise UserError("Нельзя проверить даты движения товаров.") from exc
                if timezone.is_naive(when) or when >= cutoff:
                    raise UserError(ACTIVITY)
        if len(rows) < 100:
            if found != ids:
                raise UserError("Исходные товарные операции недоступны для полной сверки.")
            return
    raise UserError("Слишком много последующих движений для надёжной сверки. Отмена заблокирована.")


def verify_good(g, source, old, removed):
    if not g or g.get("id") != old.good:
        raise UserError("Товар не найден в филиале.")
    reason = blocked(g, "receipt")
    if reason:
        raise UserError(reason)
    if (
        old.before.get("qty") in (None, "")
        or not old.observed.get("balance")
        or not old.observed.get("received")
    ):
        raise UserError(MISSING)
    if old.observed["received"] != old.after.get("qty") or old.observed["balance"] != amount(
        Decimal(old.before["qty"]) + Decimal(old.after["qty"]), True
    ):
        raise UserError(MISSING)
    qty = old.before["qty"] if removed else old.observed["balance"]
    if g["stock"].get(str(source.warehouse), "0") != qty:
        raise UserError("Остаток на складе отличается от протокола. Проверьте движения товара.")
    if old.created_good:
        stored = old.observed.get("card")
        if (
            old.group != "new"
            or not old.new_item
            or not stored
            or not stored.get("modified")
            or stored != review.snapshot(g)
            or old.before["qty"] != "0"
            or any(n != "0" for w, n in g["stock"].items() if w != str(source.warehouse))
        ):
            raise UserError(NEW)
    elif old.group == "new" or any(
        g.get(k) != old.before.get(k) for k in (*LAYOUT, "sku", "barcode", "title")
    ):
        raise UserError("Изменились реквизиты товара. Сверьте его с исходной накладной.")


def plan(run, api, perms, source, originals, idx):
    lines = []
    issue = None
    try:
        permission(source, api, perms, any(old.created_good for old in originals))
        if run.receipt_removed:
            if not source.rollbacks.exclude(pk=run.pk).filter(receipt_removed=True).exists() or not gone(
                api, source.document
            ):
                raise UserError(UNVERIFIED)
            ids = set()
        else:
            ids = document(api, source, originals)
        check_movements(run, api, source, originals, ids)
    except UserError as exc:
        issue = str(exc)
    previous = set()
    if run.receipt_removed:
        previous = set(
            Line.objects.filter(
                run__rollback_of=source, run__receipt_removed=True, state="ok", observed__removed=True
            ).values_list("good", flat=True)
        )
    for old in originals:
        live = masked(idx.items.get(old.good, {}), perms)
        line = base_line(run, old, live)
        line.after = receipt_target(old)
        if not allowed(perms, "read", source.warehouse):
            line.before.pop("qty", None)
        expected = old.before.get("qty") if run.receipt_removed else old.observed.get("balance")
        if expected is not None and "qty" in line.before and line.before["qty"] != expected:
            line.source["expected"] = {"qty": expected}
        try:
            if issue:
                raise UserError(issue)
            if old.good in previous and old.created_good and not live:
                line.group = "same"
                line.note = "Карточка уже удалена."
            else:
                verify_good(live, source, old, run.receipt_removed)
                if old.created_good:
                    line.note = "Карточка создана при приёмке. Будет удалена вместе с приходом."
                elif run.receipt_removed:
                    line.group = "same"
                    line.note = "Остаток уже восстановлен."
                else:
                    line.note = "Отменим приход в исходном документе."
        except UserError as exc:
            conflict(line, str(exc))
        lines.append(line)
    return lines


def mark_submission(run):
    with transaction.atomic():
        current = Run.objects.select_for_update().get(pk=run.pk)
        jobs.guard(run)
        current.submitting = True
        current.save(update_fields=["submitting"])
        run.submitting = True
        if not run.receipt_removed:
            run.lines.update(state="inflight", note="Проверяем отмену документа", changed=timezone.now())


def cancel_document(run, api, source, originals):
    if not run.receipt_removed:
        jobs.touch(run, "Отменяем документ прихода и проверяем остатки")
        # No writes are retried, even when the provider acknowledged an asynchronous operation.
        try:
            api.remove_receipt(source.document)
        except UserError as exc:
            if not getattr(exc, "unknown", False):
                run.lines.update(state="failed", note=str(exc)[:400], changed=timezone.now())
            raise
        # A 202 can arrive before deletion becomes visible. Poll only the read endpoints.
        for _ in range(3):
            if gone(api, source.document):
                break
        else:
            raise YCError(UNVERIFIED, unknown=True)
    live = {
        g["id"]: g for g in api.catalog(lambda n: jobs.touch(run, f"Сверяем восстановленные остатки · {n}"))
    }
    for old in originals:
        if old.created_good and run.receipt_removed and old.good not in live:
            continue
        if (
            old.good not in live
            or live[old.good]["stock"].get(str(source.warehouse), "0") != old.before["qty"]
        ):
            raise YCError(UNVERIFIED, unknown=True)
    with transaction.atomic():
        Run.objects.filter(pk=run.pk, state="running").update(receipt_removed=True)
        run.receipt_removed = True
        run.lines.filter(state="inflight").update(state="pending", note="Документ отменён")
    return live


def execute(run, api, perms, source, originals, lines):
    # Validate document ownership, exact transactions and absence of payments once more at the boundary.
    if not run.receipt_removed:
        document(api, source, originals)
    mark_submission(run)
    live = cancel_document(run, api, source, originals)
    for old, line in zip(originals, lines, strict=True):
        if not old.created_good or line.group == "same":
            after = {"qty": old.before["qty"], "removed": old.created_good}
            jobs.write_line(
                line,
                "ok",
                "Карточка уже удалена" if old.created_good else "Остаток восстановлен и проверен",
                after,
            )
            progress(run)
    removing = [
        (old, line)
        for old, line in zip(originals, lines, strict=True)
        if old.created_good and line.group != "same"
    ]
    for i, (old, line) in enumerate(removing, 1):
        jobs.guard(run)
        jobs.touch(run, f"Проверяем созданные при приёмке карточки · {i} из {len(removing)}")
        sent = False
        try:
            verify_good(live.get(old.good), source, old, True)
            current = item(api.read(old.good), source.company)
            verify_good(current, source, old, True)
            jobs.write_line(line, "inflight", "Удаляем созданную при приёмке карточку")
            api.remove_created_good(old.good)
            sent = True
            try:
                api.read(old.good)
            except YCError as exc:
                if exc.code != 404:
                    raise
            else:
                raise YCError(UNKNOWN, unknown=True)
            jobs.write_line(
                line, "ok", "Приход отменён, созданная карточка удалена", {"qty": "0", "removed": True}
            )
            progress(run)
        except (UserError, jobs.Stopped) as exc:
            if sent or getattr(exc, "unknown", False):
                jobs.write_line(line, "unknown", UNKNOWN)
                raise YCError(
                    "Приход отменён. Удаление новой карточки не подтверждено. Проверьте каталог в YCLIENTS.",
                    unknown=True,
                ) from exc
            jobs.write_line(line, "failed", str(exc) or "Операция остановлена")
            raise UserError(
                "Документ отменён. Не все созданные карточки удалены. Сверьте протокол перед повторной попыткой."
            ) from exc
    jobs.finish(
        run,
        "done",
        "Приход отменён. Остатки проверены по всем позициям накладной."
        + (" Созданные при приёмке карточки удалены." if run.rollback_meta["created_cards"] else ""),
    )
