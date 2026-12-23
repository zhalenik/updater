from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.mail import EmailMessage
from django.db import transaction
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from . import assistant, deepseek
from .identity import masked
from .models import Mail, Message, Run, Ticket
from .security import UserError, audit, take, text


def add_message(ticket, user, body, staff):
    msg = Message.objects.create(ticket=ticket, author=user, body=body, staff=staff)
    ticket.updated = timezone.now()
    ticket.unread_user = staff
    ticket.unread_team = not staff
    ticket.save()
    if staff:
        ticket.route = "team"
        ticket.bot_started = None
        ticket.save(update_fields=["route", "bot_started"])
    elif not assistant.queue(ticket, msg):
        Mail.objects.create(message=msg)
    audit(
        "support.reply" if staff else "support.message",
        user,
        f"Обращение {str(ticket.pk)[:8]}.",
        ticket.run,
    )


@login_required
@require_http_methods(["GET", "POST"])
def inbox(request):
    if request.method == "POST":
        take(f"ticket:{request.user.pk}", 8, 3600)
        data = request.POST
        body = text(data.get("body"), 4000, True)
        subject = text(data.get("subject", ""), 110) or body.splitlines()[0][:90]
        run = None
        if data.get("run"):
            import uuid

            try:
                key = uuid.UUID(data["run"])
            except ValueError as exc:
                raise UserError("Проверьте номер запуска.") from exc
            run = get_object_or_404(Run, user=request.user, pk=key)
        with transaction.atomic():
            # Keep the older explicit "human" choice for forms opened before the release.
            use_ai = (
                data.get("channel") == "assistant"
                or data.get("notice") == "support-v2"
                and data.get("channel") != "human"
            ) and deepseek.enabled("support")
            ticket = Ticket.objects.create(
                user=request.user,
                subject=subject,
                run=run,
                route="pending" if use_ai else "team",
                ai_consent=timezone.now() if use_ai else None,
            )
            add_message(ticket, request.user, body, False)
        if not ticket.bot:
            messages.success(request, "Обращение передано сотруднику. Ответ появится здесь.")
        return redirect("ticket", ticket=ticket.pk)
    from django.core.paginator import Paginator

    page = Paginator(request.user.tickets.all(), 25).get_page(request.GET.get("page"))
    return render(request, "inbox.html", {"nav": "support", "page": page})


@login_required
@require_http_methods(["GET", "POST"])
def thread(request, ticket, staff=False):
    from django.http import Http404

    if staff and not request.user.is_superuser:
        raise Http404
    qs = Ticket.objects.select_related("user")
    if not staff:
        qs = qs.filter(user=request.user)
    if request.method == "POST":
        take(f"post:{request.user.pk}", 60, 600)
        with transaction.atomic():
            t = get_object_or_404(qs.select_for_update(), pk=ticket)
            if staff and request.POST.get("action") in ("close", "open"):
                t.closed = request.POST["action"] == "close"
                t.route = "team"
                t.bot_started = None
                t.updated = timezone.now()
                t.unread_user = True
                t.unread_team = False
                t.save()
                audit(
                    "support.close" if t.closed else "support.reopen",
                    request.user,
                    f"Обращение {str(t.pk)[:8]}.",
                )
            elif t.closed:
                raise UserError("Обращение закрыто. Создайте новое.")
            elif request.POST.get("action") == "handoff":
                if staff:
                    t.route = "team"
                    t.bot_started = None
                    t.updated = timezone.now()
                    t.unread_team = False
                    t.unread_user = True
                    t.save()
                    audit("support.take", request.user, f"Обращение {str(t.pk)[:8]}.", t.run)
                else:
                    raise UserError("Напишите сообщение в этом обращении.")
            else:
                add_message(t, request.user, text(request.POST.get("body", ""), 4000, True), staff)
        return redirect("staff_ticket" if staff else "ticket", ticket=t.pk)
    t = get_object_or_404(qs, pk=ticket)
    key = "unread_team" if staff else "unread_user"
    if request.GET.get("refresh") == "1":
        try:
            since = int(request.GET.get("since", "0"))
        except (ValueError, TypeError):
            since = 0
        since = max(0, min(since, 2**63 - 1))
        recent = list(t.messages.filter(pk__gt=since).order_by("id")[:60])
        if recent and getattr(t, key) and recent[-1].pk == t.messages.last().pk:
            Ticket.objects.filter(pk=t.pk, updated=t.updated).update(**{key: False})
        return JsonResponse(
            {
                "closed": t.closed,
                "route": t.route,
                "bot": t.bot,
                "pending": t.waiting_bot,
                "messages": [
                    {
                        "id": m.pk,
                        "body": m.body,
                        "staff": m.staff,
                        "assistant": m.assistant,
                        "time": timezone.localtime(m.created).strftime("%d.%m, %H:%M"),
                    }
                    for m in recent
                ],
            }
        )
    if getattr(t, key):
        Ticket.objects.filter(pk=t.pk, updated=t.updated).update(**{key: False})
    return render(
        request, "thread.html", {"ticket": t, "operator": staff, "nav": "staff" if staff else "support"}
    )


def deliver():
    now = timezone.now()
    with transaction.atomic():
        msg = Mail.objects.select_for_update().filter(state="queued", due__lte=now).order_by("due").first()
        if not msg:
            return False
        msg.state = "sending"
        msg.attempts += 1
        msg.due = now + timedelta(minutes=5)
        msg.save()
    t = msg.message.ticket
    try:
        if not settings.ADMIN_EMAIL or not settings.EMAIL_HOST or not settings.DEFAULT_FROM_EMAIL:
            raise RuntimeError("Mail not configured")
        topic = "нужен сотрудник" if t.route == "escalated" else "новое сообщение"
        subject = f"Updater · {topic} № {str(t.pk)[:8]}"
        body = (
            f"От пользователя {masked(t.user.username)}\n\n{deepseek.scrub(t.subject)}\n\n{deepseek.scrub(msg.message.body)}\n\n"
            f"Открыть обращение и ответить\nhttps://{settings.PUBLIC_HOST}/system/tickets/{t.pk}/"
        )
        if EmailMessage(subject, body, to=[settings.ADMIN_EMAIL]).send() != 1:
            raise RuntimeError("No confirmation")
    except Exception as exc:
        msg.state = "failed" if msg.attempts >= 5 else "queued"
        msg.due = timezone.now() + timedelta(minutes=min(60, 2**msg.attempts))
        msg.save()
        audit(
            "smtp.error",
            details=f"Письмо {msg.pk} · попытка {msg.attempts} · {type(exc).__name__}",
            level="error",
        )
    else:
        msg.state = "sent"
        msg.sent = timezone.now()
        msg.save()
        audit("smtp.sent", details=f"Письмо {msg.pk} · обращение {str(t.pk)[:8]}.")
    return True
