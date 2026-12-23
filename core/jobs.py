"""Durable job state. Database transitions commit before outbound side effects."""

import logging
from datetime import timedelta
from decimal import Decimal

from django.db import connection, transaction
from django.utils import timezone

from catalog.matching import IDENTITY, Index
from catalog.numbers import key

from . import products, review
from .models import Account, Connection, Draft, Event, Heartbeat, Line, Run
from .security import UserError, audit, seal, unseal
from .yclients import API, UNKNOWN, YCError, allowed, amount, blocked, item

logger = logging.getLogger("updater")
TERMINAL = {"done", "partial", "failed", "cancelled", "expired", "uncertain"}
WRITING = {"queued", "running"}


class Stopped(Exception):
    pass


def pulse():
    Heartbeat.objects.update_or_create(name="worker", defaults={"at": timezone.now()})


def touch(run, msg):
    run.updated = timezone.now()
    run.message = msg[:400]
    Run.objects.filter(pk=run.pk, state=run.state).update(updated=run.updated, message=run.message)
    pulse()


@transaction.atomic
def finish(run, state, msg):
    current = Run.objects.select_for_update().get(pk=run.pk)
    if current.state in TERMINAL:
        return
    if current.started:
        from .models import PrintCatalog

        PrintCatalog.objects.filter(connection__company=current.company, state="ready").delete()
        current.lines.filter(state__in=("pending", "review")).update(state="skipped", selected=False)
        current.lines.filter(state="created").update(
            state="created_only", note="Карточка создана. Приход не подтверждён."
        )
        current.lines.filter(state="inflight").update(state="unknown", note=UNKNOWN)
        current.lines.update(candidates=[])
        current.succeeded = current.lines.filter(state="ok").count()
        current.failed = current.lines.filter(state__in=("failed", "unknown", "created_only")).count()
        current.processed = current.succeeded + current.failed
        if current.lines.filter(state="unknown").exists():
            state = "uncertain"
        elif current.succeeded and current.succeeded < current.total:
            state = "partial"
        elif current.lines.filter(created_good=True).exists() and state != "done":
            state = "partial" if state != "uncertain" else state
            msg += " Новые карточки сохранены. Сверьте их перед повторной приёмкой."
    else:
        current.lines.all().delete()
        current.stats = {}
    Draft.objects.filter(run=current).delete()
    if current.ai_reserved:
        from .tokens import settle

        settle(current)
    current.state = state
    current.finished = current.updated = timezone.now()
    current.message = msg[:400]
    current.submitting = False
    current.revision += 1
    current.save()
    level = "error" if state in {"failed", "uncertain"} else "warning" if state == "partial" else "info"
    audit(
        f"run.{state}",
        current.user,
        f"{current.get_kind_display()} · {current.succeeded} из {current.total}. {msg}",
        current,
        level,
    )


def expire(run):
    if run.kind == "rollback":
        text = "Срок сверки истёк. Откройте исходную операцию в истории и нажмите «Откатить» ещё раз."
    elif run.indexed:
        text = "Срок черновика истёк. Выберите товары заново в разделе «Индексация цен»."
    else:
        text = "Срок черновика истёк. Загрузите файл ещё раз."
    finish(run, "expired", text)


@transaction.atomic
def claim(ai_lane=None):
    qs = Run.objects.filter(state__in=("queued", "preparing")).order_by("updated")
    if ai_lane is True:
        qs = qs.filter(state="preparing", ai_status="pending")
    elif ai_lane is False:
        qs = qs.exclude(state="preparing", ai_status="pending")
    run = qs.select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked).first()
    if not run:
        return None
    run.updated = timezone.now()
    if run.state == "preparing":
        run.state = "reading"
        run.message = (
            "Подготавливаем документ к AI-разбору"
            if run.ai_status == "pending"
            else "Получаем каталог YCLIENTS"
        )
    else:
        run.state = "running"
        run.started = run.updated
        run.message = "Проверяем права и актуальность данных"
    run.save()
    return run


def guard(run, allow_stop=True):
    if run.state in TERMINAL:
        raise Stopped()
    valid = Run.objects.filter(
        pk=run.pk,
        state=run.state,
        user__is_active=True,
        connection__state="active",
        connection__generation=run.generation,
        connection__user_id=run.user_id,
        connection__company=run.company,
    )
    if allow_stop:
        valid = valid.filter(stop=False)
    if not valid.exists():
        raise Stopped()
    if (run.state == "running" or run.ai_status == "pending") and not Account.objects.select_related(
        "user"
    ).get(user_id=run.user_id).allowed:
        raise UserError("Срок подписки закончился. Продлите её перед новым запуском.")
    if (timezone.now() - run.updated).total_seconds() > 12:
        touch(run, run.message)


def connector(run):
    guard(run)
    conn = Connection.objects.get(pk=run.connection_id)
    if conn.mode == "market":
        from .market import verify_active

        verify_active(conn)
    # A stop is a boundary between cards. A GET confirming a write that is already
    # acknowledged can finish, but account and connection revocation always take effect.
    return API.for_connection(
        conn, guard=lambda *, after_write=False: guard(run, allow_stop=not after_write)
    )


def read_draft(run):
    draft = Draft.objects.get(run=run)
    book = unseal(draft.workbook, f"book:{run.pk}")
    if draft.reference:
        ref = unseal(draft.reference, f"catalog:{run.pk}")
    elif run.ai_status == "pending":
        from .documents import process

        book, ref = process(run, book)
        run.selection = review.default_selection(ref)
        draft.workbook = seal(book, f"book:{run.pk}")
        draft.reference = seal(ref, f"catalog:{run.pk}")
    else:
        api = connector(run)
        ref = review.reference(
            api, book, run.kind, lambda n: touch(run, f"Получено товаров из YCLIENTS — {n}")
        )
        if run.indexed:
            from .indexing import materialize

            book = materialize(book, ref)
            draft.workbook = seal(book, f"book:{run.pk}")
        run.selection = review.default_selection(ref)
        draft.reference = seal(ref, f"catalog:{run.pk}")
    touch(run, "Сопоставляем строки, проверяем цены и дубли")
    lines, notes = review.prepare(run, book, ref)
    with transaction.atomic():
        current = Run.objects.select_for_update().get(pk=run.pk)
        guard(run)
        if timezone.now() >= current.expires:
            return expire(current)
        current.lines.all().delete()
        Line.objects.bulk_create(lines, batch_size=250)
        draft.save(update_fields=["reference", "workbook"] if run.indexed or run.ai_mode else ["reference"])
        current.ai_status = run.ai_status
        current.stats = review.stats(current)
        current.selection = run.selection
        current.storages = ref["warehouses"]
        current.notes = notes
        current.state = "review"
        current.total = len(lines)
        current.revision += 1
        current.updated = timezone.now()
        current.message = (
            "Проверьте соответствие столбцов."
            if not lines
            else ("Каталог проверен" if run.indexed else "Файл обработан")
        )
        current.save()
        audit(
            "run.review",
            run.user,
            f"Строк в таблице — {len(lines)}. В каталоге — {len(ref['goods'])}.",
            run,
        )


def write_line(line, state, note="", observed=None):
    line.state = state
    line.note = note[:400]
    line.changed = timezone.now()
    if observed is not None:
        line.observed = observed
    line.save()


def verify_card(line, g, kind):
    reason = blocked(g, kind)
    if reason:
        raise UserError(reason)
    fields = ["id", "title", "sku", "barcode", "unit_id", "service_unit_id", "category_id", "ratio"]
    if kind == "price":
        fields.extend(["buy", "retail", "modified"])
        fields.extend(k for k in products.ATTRS if k in line.after and k not in fields)
    if any(line.before.get(k) != g.get(k) for k in fields):
        raise UserError("Карточка изменилась после сверки. Повторите сверку заново.")


def update_and_verify(run, line, api, raw, *, restoring=False):
    """Stop before a write or finish reading its result. Never replay a write."""
    guard(run)
    write_line(line, "inflight", "Восстанавливаем значения" if restoring else "Отправляем изменения")
    try:
        if restoring:
            api.restore_card(raw, line.after)
        else:
            api.update_prices(raw, line.after)
    except Stopped:
        # The API guard stopped this attempt before transmission.
        write_line(line, "pending", "Остановлено до отправки")
        raise
    try:
        return api.read(line.good, after_write=True)
    except (UserError, Stopped) as exc:
        raise YCError(UNKNOWN, unknown=True) from exc


def apply_prices(run, api, perms, lines):
    for line in lines:
        products.validate_changes(run, line)
    products.protect_catalog(api, lines, lambda n: touch(run, f"Контроль кодов и названий · {n} товаров"))
    for line in lines:
        guard(run)
        touch(run, f"Обновляем карточку · строка {line.row}")
        try:
            if not all(allowed(perms, f) for f in line.after):
                raise UserError("Недостаточно прав для изменения выбранных полей.")
            raw = api.read(line.good)
            before = item(raw, run.company)
            if perms.get("storages_goods_prime_cost_view_access") is not True:
                before["buy"] = ""
            verify_card(line, before, "price")
            from .rollback import remember

            remember(line, raw)
            fresh = item(update_and_verify(run, line, api, raw), run.company)
            if perms.get("storages_goods_prime_cost_view_access") is not True:
                fresh["buy"] = ""
            line.observed = review.snapshot(fresh)
            line.observed["stock"] = {
                str(s["id"]): fresh.get("stock", {}).get(str(s["id"]))
                for s in run.storages
                if allowed(perms, "read", s["id"])
            }
            if any(
                fresh[k] != line.after.get(k, before[k]) for k in ("retail", "buy", *products.ATTRS)
            ) or any(fresh[k] != before[k] for k in ("unit_id", "service_unit_id", "category_id", "ratio")):
                raise YCError(
                    "Результат отличается от ожидаемого. Проверьте карточку в YCLIENTS.", unknown=True
                )
            write_line(line, "ok", "Изменения подтверждены", line.observed)
            run.succeeded += 1
        except UserError as exc:
            unknown = getattr(exc, "unknown", False)
            write_line(line, "unknown" if unknown else "failed", str(exc))
            run.failed += 1
            if unknown or getattr(exc, "code", None) in (0, 401, 403, 429):
                raise
            if run.failed >= 5 and run.failed >= run.succeeded:
                raise UserError("Несколько ошибок подряд. Проверьте протокол и подключение.") from exc
        run.processed += 1
        Run.objects.filter(pk=run.pk).update(
            processed=run.processed, succeeded=run.succeeded, failed=run.failed, updated=timezone.now()
        )
    if run.failed:
        finish(
            run,
            "partial" if run.succeeded else "failed",
            "Часть товаров не обновлена. Причины указаны в протоколе.",
        )
    else:
        finish(run, "done", "Изменения записаны и проверены в YCLIENTS.")


def verify_transactions(run, lines, rows):
    if not isinstance(rows, list) or len(lines) != len(rows):
        return False
    expected = {line.good: line for line in lines}
    for t in rows:
        try:
            if not isinstance(t, dict) or t.get("deleted") or int(t.get("type_id", 3)) != 3:
                return False
            line = expected.pop(int(t.get("good_id", 0)), None)
            if (
                not line
                or str(t.get("document_id")) != run.document
                or str(t.get("storage_id")) != str(run.warehouse)
                or str(t.get("company_id")) != str(run.company)
                or amount(t.get("amount"), True) != line.after["qty"]
                or amount(t.get("cost_per_unit")) != line.after["buy"]
            ):
                return False
        except (TypeError, ValueError, KeyError):
            return False
    return not expected


def receive(run, api, perms, lines):
    if not allowed(perms, "receipt", run.warehouse) or run.warehouse not in {
        s["id"] for s in api.warehouses(perms)
    }:
        raise UserError("Склад недоступен. Проверьте права пользователя YCLIENTS.")
    idx = Index(api.catalog(lambda n: touch(run, f"Повторно сверяем каталог · {n}")))
    new = [line for line in lines if line.group == "new"]
    if new and not allowed(perms, "create"):
        raise UserError("Отсутствует право создавать новые карточки.")
    # Validate *all* rows before the first write.
    for line in lines:
        try:
            if line.group == "new":
                if any(idx.by[f].get(key(line.new_item.get(f), f)) for f in IDENTITY):
                    raise UserError("Такой товар уже есть в каталоге. Повторите сверку.")
            else:
                g = idx.items.get(line.good)
                if not g:
                    raise UserError("Товар больше недоступен в этом филиале.")
                verify_card(line, g, "receipt")
                line.before = review.snapshot(g, run.warehouse)
        except UserError as exc:
            write_line(line, "failed", str(exc))
            raise
    Line.objects.bulk_update(lines, ["before"], batch_size=200)
    for i, line in enumerate(new):
        guard(run)
        touch(run, f"Создаём карточки · {i + 1} из {len(new)}")
        write_line(line, "inflight", "Создаём товар")
        try:
            created = api.create(line.new_item, line.after)
            if created in idx.items:
                raise YCError(UNKNOWN, unknown=True)
            line.good = created
            line.created_good = True
            line.before = {"qty": "0"}
            write_line(line, "created", "Карточка создана. Ожидает приёмки.")
            confirmed = item(api.read(created, after_write=True), run.company)
            if (
                any(
                    key(confirmed.get(k), k) != key(line.new_item.get(k), k)
                    for k in IDENTITY
                    if line.new_item.get(k)
                )
                or confirmed["unit_id"] != line.new_item["unit_id"]
                or confirmed["category_id"] != line.new_item["category_id"]
            ):
                raise YCError("Новая карточка отличается от запроса. Приёмка остановлена.", unknown=True)
            idx.items[created] = confirmed
        except Stopped:
            if not line.created_good:
                write_line(line, "pending", "Остановлено до создания карточки")
            raise
        except UserError as exc:
            write_line(
                line,
                "unknown"
                if getattr(exc, "unknown", False)
                else "created_only"
                if line.created_good
                else "failed",
                str(exc),
            )
            raise
    guard(run)
    touch(run, "Отправляем один документ прихода в YCLIENTS")
    with transaction.atomic():
        # Serialize the transition with cancel(). Only the first of these two actions may win.
        current = Run.objects.select_for_update().get(pk=run.pk)
        guard(run)
        current.submitting = True
        current.save(update_fields=["submitting"])
        run.submitting = True
        run.lines.filter(selected=True).update(state="inflight", note="Проверяем приход")
    try:
        run.document, rows = api.receive(run.warehouse, run.invoice, lines, str(run.pk)[:12])
        Run.objects.filter(pk=run.pk).update(document=run.document)
        if not verify_transactions(run, lines, rows):
            rows = api.transactions(run.document)
        if not verify_transactions(run, lines, rows):
            raise YCError(UNKNOWN, unknown=True)
    except (UserError, Stopped) as exc:
        unknown = bool(run.document) or getattr(exc, "unknown", False)
        state = "unknown" if unknown else "failed"
        reason = UNKNOWN if unknown else str(exc) or "Приёмка остановлена."
        run.lines.filter(selected=True).update(state=state, note=reason, changed=timezone.now())
        if unknown:
            raise YCError(UNKNOWN, unknown=True) from exc
        raise
    for line in lines:
        line.state = "ok"
        line.note = "Создан и принят" if line.created_good else "Принят на склад"
        line.changed = timezone.now()
        line.observed = {
            "received": line.after["qty"],
            "card": review.snapshot(idx.items[line.good]) if line.created_good else {},
            "retail": idx.items[line.good].get("retail"),
            "sku": idx.items[line.good].get("sku"),
            "barcode": idx.items[line.good].get("barcode"),
            "unit": idx.items[line.good].get("unit"),
            "category": idx.items[line.good].get("category"),
            "buy": line.after["buy"],
            "balance": amount(Decimal(line.before.get("qty") or "0") + Decimal(line.after["qty"]), True),
        }
    with transaction.atomic():
        Line.objects.bulk_update(
            lines, ["state", "note", "changed", "observed", "good", "created_good"], batch_size=200
        )
        finish(run, "done", "Приход подтверждён. Все позиции документа сверены с накладной.")


def execute(run):
    try:
        guard(run)
        if run.state == "reading":
            if run.kind == "rollback":
                from .rollback import prepare

                prepare(run)
            else:
                read_draft(run)
            return
        api = connector(run)
        perms = api.permissions()
        lines = list(run.lines.filter(selected=True, state="pending"))
        if sum(row.ai_used for row in lines) != run.ai_reserved:
            raise UserError("Резерв токенов изменился. Операция остановлена.")
        if len(lines) != run.total or not lines:
            raise UserError("Состав запуска изменился. Повторите проверку.")
        if run.kind == "price":
            apply_prices(run, api, perms, lines)
        elif run.kind == "receipt":
            receive(run, api, perms, lines)
        elif run.kind == "rollback":
            from .rollback import execute as reverse

            reverse(run, api, perms, lines)
        else:
            raise UserError("Неизвестный тип операции.")
    except Stopped:
        finish(run, "cancelled", "Запуск остановлен. Уже подтверждённые операции сохранены.")
    except UserError as exc:
        finish(run, "uncertain" if getattr(exc, "unknown", False) else "failed", str(exc))
    except Exception as exc:
        name = exc.__class__.__name__
        logger.error("Run %s: %s", run.pk, name)
        audit("worker.exception", run.user, name, run, "error")
        finish(run, "failed", "Ошибка обработки. Укажите номер запуска в поддержке.")


def clean():
    from django.conf import settings
    from django.contrib.sessions.models import Session

    from .models import AIRequest, Challenge, Limit, MarketIntent, PrintCatalog

    now = timezone.now()
    for r in Run.objects.filter(state__in=["preparing", "review"], expires__lte=now)[:50]:
        with transaction.atomic():
            locked = Run.objects.select_for_update().get(pk=r.pk)
            if locked.state in ("preparing", "review") and locked.expires <= now:
                expire(locked)
    for r in Run.objects.filter(state__in=["reading", "running"], updated__lt=now - timedelta(minutes=8))[
        :30
    ]:
        with transaction.atomic():
            locked = Run.objects.select_for_update().get(pk=r.pk)
            if locked.state in ("reading", "running") and locked.updated < now - timedelta(minutes=8):
                finish(
                    locked,
                    "failed",
                    "Работа прервалась. Проверьте выполненные операции. Повторная отправка отключена.",
                )
    PrintCatalog.objects.filter(expires__lte=now).delete()
    PrintCatalog.objects.exclude(connection__state="active").delete()
    Session.objects.filter(expire_date__lt=now).delete()
    Limit.objects.filter(expires__lt=now).delete()
    Challenge.objects.filter(created__lt=now - timedelta(hours=24)).delete()
    MarketIntent.objects.filter(created__lt=now - timedelta(hours=1)).delete()
    from .archive import purge

    purge(now)
    cutoff = now - timedelta(days=settings.HISTORY_DAYS)
    AIRequest.objects.filter(state="reserved", created__lt=now - timedelta(minutes=15)).update(
        state="unknown"
    )
    AIRequest.objects.filter(created__lt=min(cutoff, now - timedelta(days=32))).delete()
    from .rollback import OPEN

    # A long-lived source archive must not outlive the evidence that it was
    # already reversed. Otherwise the history action could become available twice.
    # Deleting the source clears the FK. A later sweep may then expire the reversal.
    expired = (
        Run.objects.filter(finished__lt=cutoff, original__isnull=True)
        .exclude(rollbacks__state__in=OPEN)
        .exclude(rollback_of__isnull=False, started__isnull=False)
    )
    for old in expired[:25]:
        with transaction.atomic():
            locked = Run.objects.select_for_update().filter(pk=old.pk).first()
            if locked and not locked.rollbacks.filter(state__in=OPEN).exists():
                locked.delete()
    Event.objects.filter(created__lt=cutoff).delete()
