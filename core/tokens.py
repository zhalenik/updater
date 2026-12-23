"""Service credits. Independent of provider usage. Mutations hold the account row lock."""

import re
import uuid

from django.db import transaction
from django.utils import timezone

from .models import Account, TokenEntry, TokenOrder
from .security import UserError, audit, take


def identifier(value):
    try:
        return uuid.UUID(value or "")
    except (ValueError, TypeError, AttributeError) as exc:
        raise UserError("Обновите страницу и повторите действие.") from exc


def amount(value):
    if not re.fullmatch(r"[1-9][0-9]{0,5}", value or "") or int(value) > 100000:
        raise UserError("Укажите целое число от 1 до 100 000.")
    return int(value)


@transaction.atomic
def order(user, data):
    take(f"token:{user.pk}", 12, 3600)
    Account.objects.select_for_update().get(user=user)
    if data.get("action") == "withdraw":
        changed = TokenOrder.objects.filter(
            pk=identifier(data.get("order")), user=user, state="pending"
        ).update(state="cancelled", decided=timezone.now())
        if changed:
            audit("tokens.withdraw", user, "Заявка на токены отозвана.")
        return "Обновили статус заявки."
    if data.get("agree") != "1":
        raise UserError("Подтвердите условия тестовой заявки.")
    n = amount(data.get("amount"))
    code = identifier(data.get("request_id"))
    if TokenOrder.objects.filter(pk=code, user=user).exists():
        return "Заявка уже принята."
    if TokenOrder.objects.filter(pk=code).exists() or user.token_orders.filter(state="pending").exists():
        raise UserError("Проверьте текущую заявку на странице подписки.", 409)
    TokenOrder.objects.create(pk=code, user=user, amount=n)
    audit("tokens.order", user, f"Тестовая заявка на {n} токенов. Денежных списаний нет.")
    return "Заявка отправлена администратору. Деньги не списываются."


@transaction.atomic
def credit(owner, account, data):
    if not owner.is_superuser or not owner.is_active:
        raise UserError("Недостаточно прав.", 403)
    account = Account.objects.select_for_update().get(pk=account.pk)
    action = data.get("action")
    code = identifier(data.get("request_id"))
    if TokenEntry.objects.filter(pk=code).exists():
        return "Операция уже выполнена."
    request = None
    if action in ("issue", "decline"):
        request = (
            TokenOrder.objects.select_for_update()
            .filter(pk=identifier(data.get("order")), user_id=account.user_id, state="pending")
            .first()
        )
        if not request:
            raise UserError("Заявка уже закрыта или недоступна.", 409)
        n = request.amount
        request.state = "granted" if action == "issue" else "declined"
        request.decided = timezone.now()
        request.save(update_fields=["state", "decided"])
        if action == "decline":
            audit(
                "admin.tokens.decline",
                owner,
                f"Отклонена заявка пользователя № {account.user_id} на {n} токенов.",
            )
            return "Заявка отклонена."
    elif action == "grant":
        n = amount(data.get("amount"))
    else:
        raise UserError("Выберите операцию с токенами.")
    if n + account.tokens > 10000000:
        raise UserError("Превышен лимит баланса.")
    account.tokens += n
    account.save(update_fields=["tokens"])
    TokenEntry.objects.create(
        pk=code, user_id=account.user_id, actor=owner, order=request, delta=n, balance=account.tokens
    )
    audit("admin.tokens.grant", owner, f"Номер пользователя {account.user_id}. Выдано {n} токенов.")
    audit("tokens.credit", account.user, f"Пополнение на {n}. Остаток — {account.tokens}.")
    return f"Зачислено токенов — {n}."


def reserve(run, lines, confirmation):
    """Called under the launch transaction, after all review validations."""
    n = sum(line.ai_used for line in lines)
    if not n:
        return
    if (
        not run.ai_mode
        or run.ai_status != "ready"
        or run.ai_reserved
        or type(confirmation) is not int
        or n != confirmation
    ):
        raise UserError("Подтвердите расход токенов повторно.", 409)
    account = Account.objects.select_for_update().get(user_id=run.user_id)
    if account.available_tokens < n:
        raise UserError(
            f"Нужно токенов — {n}, доступно — {account.available_tokens}. Уменьшите выборку или пополните баланс.",
            409,
        )
    account.held_tokens += n
    account.save(update_fields=["held_tokens"])
    run.ai_reserved = n
    audit("tokens.hold", run.user, f"Зарезервировано до {n} токенов.", run)


def settle(run):
    """Caller owns the run lock and persists state in the same commit."""
    if not run.ai_reserved:
        return
    account = Account.objects.select_for_update().get(user_id=run.user_id)
    n = run.lines.filter(ai_used=True, state="ok", selected=True).count()
    if n > run.ai_reserved or account.held_tokens < run.ai_reserved:
        raise RuntimeError("token ledger invariant")
    account.held_tokens -= run.ai_reserved
    account.tokens -= n
    account.save(update_fields=["held_tokens", "tokens"])
    if n:
        TokenEntry.objects.create(user_id=run.user_id, run=run, delta=-n, balance=account.tokens)
    audit(
        "tokens.settle",
        run.user,
        f"Списано {n}. Освобождено {run.ai_reserved - n}. Остаток — {account.tokens}.",
        run,
    )
    run.ai_charged = n
    run.ai_reserved = 0
