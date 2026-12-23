"""Short-lived, owner-scoped catalogue snapshots for printing without an import."""

import uuid
from datetime import timedelta

from django.db import transaction
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from . import jobs
from .imports import branch
from .models import Connection, PrintCatalog
from .security import UserError, api, audit, seal, take, unseal
from .yclients import API, YCError, allowed


def active(user):
    conn = branch(user)
    if not conn:
        raise UserError("Подключите филиал, чтобы выбрать товары.", 409)
    if not user.account.allowed:
        raise UserError("Для получения каталога продлите подписку.", 403)
    return conn


def available(user):
    conn = active(user)
    return PrintCatalog.objects.filter(
        connection=conn, generation=conn.generation, expires__gt=timezone.now()
    ).first()


def content(snap):
    return unseal(snap.snapshot, f"print:{snap.connection_id}:{snap.token}")


def checked(user, token):
    snap = available(user)
    if not snap or str(snap.token) != token or snap.state != "ready":
        raise UserError("Каталог обновился или истёк срок сверки. Загрузите товары заново.", 409)
    return content(snap)


def report(snap):
    out = {"state": snap.state, "message": snap.message}
    if snap.state == "ready":
        out.update(content(snap))
        out.update(token=str(snap.token), at=timezone.localtime(snap.updated).strftime("%H:%M"))
    return JsonResponse(out, json_dumps_params={"ensure_ascii": False})


@api
@require_POST
@transaction.atomic
def refresh(request):
    conn = active(request.user)
    if str(conn.id) != request.POST.get("branch"):
        raise UserError("Филиал изменился. Обновите страницу.", 409)
    Connection.objects.select_for_update().get(pk=conn.pk)
    snap = available(request.user)
    if (
        snap
        and snap.state in ("reading", "queued")
        and snap.updated > timezone.now() - timedelta(minutes=4)
    ):
        return report(snap)
    if snap and snap.state == "ready" and request.POST.get("force") != "1":
        return report(snap)
    take(f"label_load:{request.user.id}", 10, 600)
    snap, _ = PrintCatalog.objects.update_or_create(
        connection=conn,
        defaults={
            "generation": conn.generation,
            "token": uuid.uuid4(),
            "updated": timezone.now(),
            "state": "queued",
            "message": "Ждём загрузки каталога",
            "snapshot": b"",
            "expires": timezone.now() + timedelta(minutes=30),
        },
    )
    return report(snap)


@api
@require_GET
def status(request):
    snap = available(request.user)
    if not snap or str(snap.connection_id) != request.GET.get("branch"):
        raise UserError("Филиал изменился или каталог устарел. Обновите страницу.", 409)
    if snap.state in ("reading", "queued") and snap.updated < timezone.now() - timedelta(minutes=4):
        raise UserError("Загрузка прервалась. Нажмите «Обновить каталог».", 409)
    return report(snap)


def work():
    from .labels import caption, copies

    with transaction.atomic():
        snap = (
            PrintCatalog.objects.select_for_update()
            .filter(state="queued", expires__gt=timezone.now())
            .order_by("updated")
            .first()
        )
        if not snap:
            return False
        snap.state = "reading"
        snap.updated = timezone.now()
        snap.save(update_fields=["state", "updated"])
    conn = snap.connection
    target = PrintCatalog.objects.filter(connection=conn, token=snap.token)

    def guard(*, after_write=False):
        if not target.filter(
            connection__state="active",
            connection__generation=snap.generation,
            connection__user__is_active=True,
        ).exists():
            raise UserError("Подключение изменилось.")

    def progress(n):
        target.update(updated=timezone.now(), message=f"Получено товаров — {n}")
        jobs.pulse()

    try:
        guard()
        if conn.mode == "market":
            from .market import verify_active

            verify_active(conn)
        yc = API.for_connection(conn, guard=guard)
        perms = yc.permissions()
        try:
            stores = yc.warehouses(perms)
        except YCError:
            stores = []
        store_ids = {str(s["id"]) for s in stores if allowed(perms, "read", s["id"])}
        entries = []
        for g in yc.catalog(progress):
            row = dict(
                id=g["id"],
                name=g["title"],
                sku=g["sku"],
                barcode=g["barcode"],
                category=g["category"],
                unit=g.get("unit", ""),
                label=caption(g["retail"]),
                retail=g["retail"],
                old="",
                changed=True,
                balances={},
            )
            for k, v in g.get("stock", {}).items():
                if k in store_ids:
                    row["balances"][k] = [copies(v), v]
            entries.append(row)
        guard()
        data = {"stores": [s for s in stores if str(s["id"]) in store_ids], "items": entries}
        target.update(
            snapshot=seal(data, f"print:{conn.id}:{snap.token}"),
            state="ready",
            message="",
            updated=timezone.now(),
            expires=timezone.now() + timedelta(minutes=30),
        )
        audit("labels.catalog", conn.user, f"Загружено позиций для печати — {len(entries)}.")
    except Exception as exc:
        msg = str(exc) if isinstance(exc, UserError) else "Ошибка чтения каталога. Повторите загрузку."
        target.update(state="failed", snapshot=b"", message=msg[:200])
        audit("labels.error", conn.user, msg, level="warning")
    return True
