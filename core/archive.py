"""Per-run encrypted originals, distinct from transient parsing artifacts."""

import base64
import hashlib
import os
from datetime import timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF
from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.utils.http import content_disposition_header
from django.views.decorators.http import require_http_methods

from catalog.limits import MAX_BYTES, MIB

from .models import FilePolicy, Original, Run
from .security import UserError, audit, take

HARD_LIMIT = MAX_BYTES // MIB


def policy():
    return FilePolicy.objects.filter(pk=1).first() or FilePolicy(pk=1)


def apply_policy(days, size):
    if not days.isascii() or not days.isdecimal() or len(days) > 4 or not 0 <= int(days) <= 3650:
        raise UserError("Срок хранения должен быть от 0 до 3650 дней.")
    if not size.isascii() or not size.isdecimal() or len(size) > 2 or not 1 <= int(size) <= HARD_LIMIT:
        raise UserError(f"Допустимый размер файла — от 1 до {HARD_LIMIT} МБ.")
    from django.db.models import OuterRef, Subquery

    with transaction.atomic():
        cfg, _ = FilePolicy.objects.select_for_update().get_or_create(pk=1)
        if int(days) < cfg.days:
            # Never extend a retention window after a reduction, even if the setting changes twice before the sweep.
            deadline = Subquery(
                Run.objects.filter(pk=OuterRef("run_id")).values("created")[:1]
            ) + timedelta(days=int(days))
            Original.objects.filter(expires__gt=deadline).update(expires=deadline)
        cfg.days = int(days)
        cfg.megabytes = int(size)
        cfg.save()
        return cfg


def cipher(run):
    key = HKDF(algorithm=hashes.SHA256(), length=32, salt=run.pk.bytes, info=b"updater-archive-v1").derive(
        base64.urlsafe_b64decode(settings.VAULT_KEY)
    )
    return AESGCM(key)


def scope(run):
    return f"{run.pk}/{run.user_id}/{run.file_hash}".encode()


def store(run, raw, days):
    if not days:
        return
    nonce = os.urandom(12)
    content = nonce + cipher(run).encrypt(nonce, raw, scope(run))
    Original.objects.create(run=run, ciphertext=content, expires=run.created + timedelta(days=days))


def until(run):
    stop = Original.objects.filter(run=run).values_list("expires", flat=True).first()
    if not stop:
        return None
    limit = min(stop, run.created + timedelta(days=policy().days))
    return limit if limit > timezone.now() else None


def read(run):
    if not until(run):
        raise UserError("Исходный файл удалён или истёк срок хранения.", 409)
    record = get_object_or_404(Original, run=run)
    blob = bytes(record.ciphertext)
    try:
        raw = cipher(run).decrypt(blob[:12], blob[12:], scope(run))
    except (InvalidTag, ValueError) as exc:
        raise UserError("Нарушена целостность архива. Обратитесь в поддержку.", 409) from exc
    if hashlib.sha256(raw).hexdigest() != run.file_hash:
        raise UserError("Не удалось проверить файл.", 409)
    return raw


def purge(now):
    current = policy()
    cutoff = now - timedelta(days=current.days)
    expired = Original.objects.filter(expires__lte=now) | Original.objects.filter(run__created__lte=cutoff)
    ids = list(expired.values_list("pk", flat=True)[:100])
    if ids:
        Original.objects.filter(pk__in=ids).delete()
    return current.days


@login_required
@require_http_methods(["GET", "POST"])
def file(request, job):
    run = get_object_or_404(Run, user=request.user, pk=job)
    if request.method == "POST":
        if request.POST.get("action") != "erase":
            raise UserError("Укажите действие.")
        with transaction.atomic():
            if Original.objects.filter(run=run).delete()[0]:
                audit("file.erased", request.user, "Оригинал удалён владельцем.", run)
        messages.success(request, "Оригинал удалён из архива. Протокол сохранён.")
        return redirect("run", job=job)
    take(f"download:{request.user.id}", 20, 60)
    data = read(run)
    response = HttpResponse(data, content_type="application/octet-stream")
    response["Content-Disposition"] = content_disposition_header(True, run.filename)
    response["X-Content-Type-Options"] = "nosniff"
    audit("file.download", request.user, "Скачан исходный файл.", run)
    return response
