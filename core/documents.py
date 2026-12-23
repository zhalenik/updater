"""Separate AI read queue. External interpretations are cached only inside the encrypted draft."""

import csv
import logging
import time

from django.contrib.auth.decorators import login_required
from django.db import close_old_connections
from django.http import HttpResponse
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.views.decorators.http import require_GET

from catalog.matching import LABELS, Index

from . import ai_extract, ai_match, deepseek, jobs, review
from .models import Account, Draft, Run
from .security import UserError, audit, seal, take, unseal

logger = logging.getLogger("updater")
ERRORS = {
    "budget": "Лимит расходов на AI исчерпан.",
    "disabled": "AI-режим приостановлен.",
    "rate": "Достигнут лимит запросов за 24 часа.",
    "large": "Для AI разделите таблицу на небольшие части до 1 500 строк и 12 листов.",
    "no_rows": "AI агент не распознал товарные строки.",
    "incomplete": "Слишком много данных на странице для одного ответа.",
    "network": "Нет ответа от AI-агента.",
    "timeout": "Слишком долгий разбор. Разделите документ на части.",
    "balance": "Для AI нужен положительный баланс токенов.",
    "http_402": "Баланс провайдера AI исчерпан.",
    "http_429": "AI агент перегружен. Повторите попытку позже.",
}


def document_loop(stop):
    while not stop.is_set():
        close_old_connections()
        try:
            job = jobs.claim(ai_lane=True)
            if job:
                jobs.execute(job)
            else:
                stop.wait(1.3)
        except Exception as exc:
            logger.error("Document queue: %s", type(exc).__name__)
            stop.wait(4)


def process(run, original):
    deadline = time.monotonic() + 360

    def progress(label):
        jobs.guard(run)
        if time.monotonic() > deadline:
            raise deepseek.AIError("timeout")
        jobs.touch(run, label)

    ref = None
    clean = None
    try:
        if not Account.objects.get(user_id=run.user_id).available_tokens:
            raise deepseek.AIError("balance")
        placement = ai_extract.interpret(run, original, progress)
        progress("Проверяем строки документа и загружаем товары YCLIENTS")
        ref = review.reference(
            jobs.connector(run),
            original,
            run.kind,
            lambda n: jobs.touch(run, f"Получено товаров из YCLIENTS — {n}"),
        )
        idx = Index(ref["goods"])
        clean = ai_extract.normalize(original, placement, idx, run.kind)
        ai_match.propose(run, clean, idx, progress)
        run.ai_status = "ready"
        audit("ai.ready", run.user, "Документ распознан, предложены совпадения. Ожидается проверка.", run)
    except deepseek.AIError as exc:
        code = str(exc)
        note = ERRORS.get(code, "Ответ AI-агента не прошёл проверку.")
        audit("ai.document.error", run.user, f"Разбор документа · {code}", run, "warning")
        if clean:
            # Partial links cannot affect selection. Keep the already extracted, validated cells.
            for tab in clean["sheets"]:
                tab.pop("links", None)
            run.ai_status = "local"
            clean["notes"].insert(0, f"{note} Товары сопоставлены обычным способом. Списаний нет.")
        elif original.get("pages"):
            raise UserError(
                f"{note} Загрузите более чёткий PDF или таблицу Excel. Токены не списаны."
            ) from exc
        else:
            run.ai_status = "fallback"
            original["notes"].insert(0, f"{note} Выполнен обычный разбор Excel без списания токенов.")
            if ref is None:
                ref = review.reference(
                    jobs.connector(run),
                    original,
                    run.kind,
                    lambda n: jobs.touch(run, f"Получено товаров из YCLIENTS — {n}"),
                )
            return original, ref
    ref["normalized"] = True
    ref["sheets"] = [t["spec"] for t in clean["sheets"]]
    return clean, ref


def restore(run):
    if run.ai_status not in ("ready", "local"):
        raise UserError("Обычный разбор уже выполнен.")
    draft = run.draft
    book = unseal(draft.workbook, f"book:{run.pk}")
    if not book.get("original_sheets") or book.get("pages"):
        raise UserError("Режим без AI доступен для Excel.")
    book = {"sheets": book["original_sheets"], "notes": book["original_notes"]}
    ref = unseal(draft.reference, f"catalog:{run.pk}")
    ref.pop("normalized", None)
    ref["sheets"] = review.layouts(book, ref["goods"], run.kind)
    draft.workbook = seal(book, f"book:{run.pk}")
    draft.reference = seal(ref, f"catalog:{run.pk}")
    draft.save(update_fields=["workbook", "reference"])
    run.lines.all().delete()
    run.selection = review.default_selection(ref)
    run.ai_status = "regular"
    run.write_fields = []
    run.pricing = {}
    run.state = "preparing"
    run.message = "Возвращаемся к исходным столбцам Excel"
    audit("ai.restore", run.user, "Выбран обычный разбор без AI.", run)


def safe_cell(value):
    value = " ".join(str(value).split())
    return "'" + value if value.startswith(("=", "+", "-", "@", "＝", "＋", "－", "＠")) else value


@login_required
@require_GET
def plain(request, job):
    run = get_object_or_404(
        Run,
        user=request.user,
        pk=job,
        state="review",
        expires__gt=timezone.now(),
        ai_status__in=("ready", "local"),
    )
    take(f"clean:{run.user_id}", 30, 60)
    data = get_object_or_404(Draft.objects.only("workbook"), run=run)
    book = unseal(data.workbook, f"book:{run.pk}")
    response = HttpResponse(content_type="text/plain; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="updater-{str(run.pk)[:8]}.txt"'
    response.write("\ufeff")
    writer = csv.writer(response, delimiter="\t")
    for tab in book["sheets"]:
        if not tab["rows"]:
            continue
        layout = tab["spec"]["mapping"]
        writer.writerow([safe_cell(tab["name"])])
        writer.writerow(["Строка"] + [LABELS[f] for f in layout])
        for n, r in tab["rows"]:
            writer.writerow([n] + [safe_cell(r.get(c, "")) for c in layout.values()])
        writer.writerow([])
    return response
