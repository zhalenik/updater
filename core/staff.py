import re
import uuid
from datetime import timedelta
from urllib.parse import urlparse

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, Max, Q, Sum
from django.db.models.functions import TruncDate
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from . import deepseek, market
from .models import Account, Configuration, Connection, Event, Heartbeat, Mail, Payment, Run, Ticket
from .security import UserError, audit, positive, seal
from .views import paginate, period
from .yclients import configuration, token, valid_jwt

PAGES = {
    "overview": "Обзор",
    "users": "Пользователи",
    "runs": "Запуски",
    "logs": "События",
    "tickets": "Поддержка",
    "settings": "Настройки",
}


def require_owner(request):
    if not request.user.is_superuser:
        raise Http404


def overview(days):
    today = timezone.localdate()
    first = today - timedelta(days=days - 1)
    runs = Run.objects.filter(created__date__gte=first)
    numbers = runs.aggregate(
        total=Count("id"),
        people=Count("user", distinct=True),
        branches=Count("company", distinct=True),
        prices=Sum("succeeded", filter=Q(kind="price")),
        received=Sum("succeeded", filter=Q(kind="receipt")),
        errors=Count("id", filter=Q(state__in=("partial", "failed", "uncertain"))),
        size=Sum("size"),
        failed=Sum("failed"),
    )
    daily = {
        r["day"]: r
        for r in runs.order_by()
        .annotate(day=TruncDate("created"))
        .values("day")
        .annotate(
            prices=Sum("succeeded", filter=Q(kind="price")),
            received=Sum("succeeded", filter=Q(kind="receipt")),
            n=Count("id"),
        )
    }
    chart = []
    for i in range(days):
        day = first + timedelta(days=i)
        value = daily.get(day, {})
        chart.append(
            {
                "day": day,
                "prices": value.get("prices") or 0,
                "received": value.get("received") or 0,
                "n": value.get("n", 0),
            }
        )
    peak = max((e["prices"] + e["received"] for e in chart), default=1) or 1
    for row in chart:
        row["a"] = round(row["prices"] * 100 / peak, 3)
        row["b"] = round(row["received"] * 100 / peak, 3)
    return dict(
        days=days,
        chart=chart,
        metrics=numbers,
        users=Account.objects.count(),
        registered=Account.objects.filter(created__date__gte=first).count(),
        active=Account.objects.filter(until__gt=timezone.now(), user__is_active=True).count(),
        connections=Connection.objects.filter(state="active").count(),
        payments=Payment.objects.filter(created__date__gte=first).count(),
        sms=Event.objects.filter(code="sms.sent", created__date__gte=first).count(),
        queued=Run.objects.filter(state__in=("queued", "running", "reading", "preparing")).count(),
        unresolved=Ticket.objects.filter(closed=False).count(),
        errors=Event.objects.filter(level__in=("warning", "error")).select_related("user")[:6],
        top=runs.order_by()
        .values("user__username", "branch", "company")
        .annotate(n=Count("id"), items=Sum("succeeded"), last=Max("created"))
        .order_by("-items", "-n")[:10],
    )


def services():
    recent = set(
        Heartbeat.objects.filter(at__gte=timezone.now() - timedelta(seconds=100)).values_list(
            "name", flat=True
        )
    )
    conf = configuration()
    checks = [
        ("Обработка запусков", "worker" in recent),
        ("Очередь писем и очистка", "mail" in recent),
        ("Gatebot · SMS", bool(settings.GATEBOT_TOKEN and settings.GATEBOT_URL)),
        ("Яндекс SmartCaptcha", bool(settings.CAPTCHA_KEY and settings.CAPTCHA_SECRET)),
        (
            "SMTP",
            bool(
                settings.EMAIL_HOST
                and (settings.EMAIL_HOST_PASSWORD or settings.SMTP_READY)
                and settings.ADMIN_EMAIL
            ),
        ),
        ("Вход по логину YCLIENTS", bool(conf["YC_PARTNER"])),
        ("Маркетплейс YCLIENTS", market.enabled(conf)),
    ]
    return dict(
        checks=checks,
        configured={k: bool(v) for k, v in conf.items()},
        app_id=conf.get("YC_APP_ID", ""),
        market_url=conf.get("YC_MARKET_URL", ""),
        mail_failed=Mail.objects.filter(state="failed").count(),
        mail_pending=Mail.objects.filter(state__in=("queued", "sending")).count(),
        mail_sent=Mail.objects.filter(state="sent").count(),
        address=settings.ADMIN_EMAIL,
        server=settings.EMAIL_HOST,
        revision=settings.REVISION,
    )


@login_required
@require_http_methods(["GET"])
def system(request, section="overview"):
    require_owner(request)
    if section not in PAGES:
        raise Http404
    ctx = {"nav": "staff", "section": section, "pages": PAGES, "title": PAGES[section]}
    params = request.GET
    val = params.get("q", "").strip()[:100]
    status = params.get("status", "")
    account_id = params.get("account", "")
    account = int(account_id) if re.fullmatch(r"[1-9][0-9]{0,12}", account_id) else None
    if section == "overview":
        ctx.update(
            overview(int(params.get("days")) if params.get("days") in {"7", "14", "30", "90"} else 14)
        )
    if section == "users":
        users = (
            Account.objects.select_related("user")
            .annotate(total=Count("user__runs"), done=Sum("user__runs__succeeded"))
            .order_by("-last_activity")
        )
        if val:
            users = users.filter(Q(user__username__icontains=val) | Q(display_name__icontains=val))
        if status == "blocked":
            users = users.filter(user__is_active=False)
        elif status == "expired":
            users = users.filter(until__lte=timezone.now())
        from .models import TokenOrder

        if status == "tokens":
            users = users.filter(user__token_orders__state="pending")
        ctx.update(paginate(request, users))
        accounts = list(ctx["page"])
        pending = {
            o.user_id: o
            for o in TokenOrder.objects.filter(state="pending", user_id__in=[a.user_id for a in accounts])
        }
        for a in accounts:
            a.pending = pending.get(a.user_id)
            a.credit_id = uuid.uuid4()
            a.order_id = uuid.uuid4()
        ctx["token_requests"] = TokenOrder.objects.filter(state="pending").count()
    if section == "logs":
        events = period(Event.objects.select_related("user"), params)
        if val:
            events = events.filter(
                Q(details__icontains=val) | Q(code__icontains=val) | Q(user__username__icontains=val)
            )
        if account:
            events = events.filter(user_id=account)
        if status in {"error", "warning", "info"}:
            events = events.filter(level=status)
        ctx.update(paginate(request, events, 50))
    if section == "runs":
        runs = period(Run.objects.select_related("user"), params)
        if account:
            runs = runs.filter(user_id=account)
        if status in Run.State.values:
            runs = runs.filter(state=status)
        if val:
            runs = runs.filter(
                Q(user__username__icontains=val)
                | Q(branch__icontains=val)
                | Q(filename__icontains=val)
                | Q(id__istartswith=val)
            )
        ctx.update(paginate(request, runs))
        ctx["states"] = Run.State.choices
    if section == "tickets":
        tickets = Ticket.objects.select_related("user").order_by("closed", "-unread_team", "-updated")
        if val:
            tickets = tickets.filter(Q(subject__icontains=val) | Q(user__username__icontains=val))
        if status in ("open", "closed"):
            tickets = tickets.filter(closed=status == "closed")
        if status == "human":
            tickets = tickets.filter(closed=False, route__in=["team", "escalated"])
        if status == "assistant":
            tickets = tickets.filter(closed=False, route__in=["pending", "responding", "answered"])
        if account:
            tickets = tickets.filter(user_id=account)
        ctx.update(paginate(request, tickets))
    if section == "settings":
        from .archive import HARD_LIMIT
        from .models import Original

        totals = deepseek.usage()
        ctx.update(
            services(),
            ai_config=deepseek.config(),
            ai_ready=settings.AI_ENABLED,
            ai_stats=totals,
            ai_day=f"{totals['day'] / 1000000:.5f}",
            ai_month=f"{totals['month'] / 1000000:.5f}",
            file_max=HARD_LIMIT,
            original_count=Original.objects.count(),
            archive_size=Original.objects.aggregate(s=Sum("run__size"))["s"] or 0,
        )
    return render(request, "system.html", ctx)


@sensitive_post_parameters()
@login_required
@require_POST
@transaction.atomic
def configure(request):
    require_owner(request)
    p = request.POST
    if p.get("action") == "ai":
        conf = deepseek.config()
        for name, max_value in (("day_cents", 10000), ("month_cents", 100000)):
            value = p.get(name, "")
            if not re.fullmatch(r"[0-9]{1,6}", value) or not 0 <= int(value) <= max_value:
                raise UserError("Укажите допустимый лимит в центах США.")
            setattr(conf, name, int(value))
        if conf.day_cents > conf.month_cents:
            raise UserError("Дневной лимит не может превышать месячный.")
        conf.support = p.get("support") == "1"
        conf.documents = p.get("documents") == "1"
        conf.save()
        audit(
            "configuration.ai", request.user, f"AI · лимиты {conf.day_cents} и {conf.month_cents} центов."
        )
        messages.success(request, "Настройки AI сохранены.")
        return redirect("system", section="settings")
    if p.get("action") == "files":
        from .archive import apply_policy

        cfg = apply_policy(p.get("days", ""), p.get("megabytes", ""))
        audit(
            "configuration.files",
            request.user,
            f"Срок хранения — {cfg.days} дн. Лимит — {cfg.megabytes} МБ.",
        )
        messages.success(request, "Срок хранения и размер файла изменены. Перезапуск не требуется.")
        return redirect("system", section="settings")
    if p.get("action") == "retry":
        n = Mail.objects.filter(state="failed").update(state="queued", attempts=0, due=timezone.now())
        audit("smtp.requeued", request.user, f"Писем в очереди — {n}.")
        messages.success(request, f"Возвращено писем в очередь — {n}.")
        return redirect("system", section="settings")
    conf = configuration()
    fields = []
    for k in conf:
        value = p.get(k, "").strip()
        if not value:
            continue
        if k == "YC_APP_ID":
            positive(value)
            if (
                conf.get(k)
                and value != str(conf[k])
                and Connection.objects.filter(mode="market", state="active").exists()
            ):
                raise UserError("Нельзя менять приложение, пока есть активные установки.")
        elif k.endswith("_JWT"):
            if not valid_jwt(value):
                raise UserError("Неверный формат JWT.")
        elif k == "YC_MARKET_URL":
            url = urlparse(value)
            if (
                url.scheme != "https"
                or url.netloc not in ("yclients.ru", "yclients.com", "www.yclients.ru", "www.yclients.com")
                or url.query
                or url.fragment
                or len(value) > 300
                or "\\" in value
            ):
                raise UserError("Укажите ссылку HTTPS на карточку YCLIENTS.")
        else:
            token(value)
        conf[k] = value
        fields.append(k)
    if not fields:
        raise UserError("Заполните хотя бы одно поле.")
    Configuration.objects.update_or_create(key="yclients", defaults={"value": seal(conf, "yclients")})
    audit("configuration.updated", request.user, ", ".join(fields))
    messages.success(request, "Настройки сохранены. Секреты скрыты.")
    return redirect("system", section="settings")


@login_required
@require_POST
@transaction.atomic
def manage_user(request, pk):
    require_owner(request)
    account = get_object_or_404(Account.objects.select_for_update(), user_id=pk)
    if request.POST.get("action") in ("issue", "decline", "grant"):
        from .tokens import credit

        messages.success(request, credit(request.user, account, request.POST))
        return redirect("system", section="users")
    if account.user.is_superuser:
        raise UserError("Управление системным администратором недоступно.", 403)
    action = request.POST.get("action")
    if action == "extend":
        from .views import month_later

        account.until = month_later(max(timezone.now(), account.until))
        account.trial = False
        account.save(update_fields=["until", "trial"])
    elif action in {"block", "restore"}:
        account.user.is_active = action == "restore"
        account.user.save(update_fields=["is_active"])
        if action == "block":
            Run.objects.filter(user=account.user, state__in=("running", "queued")).update(stop=True)
    else:
        raise UserError("Неизвестная операция.")
    audit("admin." + action, request.user, f"Пользователь № {pk}.")
    messages.success(request, "Изменения сохранены.")
    return redirect("system", section="users")
