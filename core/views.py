import calendar
import uuid
from datetime import datetime, timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import connection, transaction
from django.db.models import OuterRef, Q, Subquery, Sum
from django.http import JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_GET, require_http_methods

from .models import Account, Heartbeat, Payment, Run
from .security import UserError, audit, text


@require_GET
def landing(request):
    if request.user.is_authenticated:
        return redirect("home")
    return render(request, "landing.html")


def linked_runs(user):
    from .rollback import LINKED

    children = user.runs.filter(rollback_of_id=OuterRef("pk"), state__in=LINKED)
    return user.runs.annotate(
        reversal_id=Subquery(children.values("pk")[:1]),
        reversal_state=Subquery(children.values("state")[:1]),
    )


@login_required
@require_GET
def home(request, kind="price"):
    account = request.user.account
    recent = linked_runs(request.user).filter(kind=kind)
    if account.active_connection_id:
        recent = recent.filter(connection_id=account.active_connection_id)
    return render(request, "upload.html", {"nav": kind, "receipt": kind == "receipt", "recent": recent[:4]})


@login_required
@require_GET
def detail(request, job):
    run = get_object_or_404(Run, user=request.user, pk=job)
    return render(
        request,
        "run.html",
        {
            "run": run,
            "nav": ("indexing" if run.indexed else run.kind)
            if not run.finished and run.kind != "rollback"
            else "history",
        },
    )


def period(qs, params):
    for k, op in [("from", "gte"), ("to", "lt")]:
        val = params.get(k, "")
        if val:
            try:
                t = timezone.make_aware(datetime.strptime(val, "%Y-%m-%d"))
                if k == "to":
                    t += timedelta(days=1)
                qs = qs.filter(**{f"created__{op}": t})
            except (ValueError, OverflowError):
                continue
    return qs


def paginate(request, rows, n=25):
    q = request.GET.copy()
    q.pop("page", None)
    return {"page": Paginator(rows, n).get_page(request.GET.get("page")), "query": q.urlencode()}


@login_required
@require_GET
def history(request):
    params = request.GET
    qs = period(linked_runs(request.user), params)
    if params.get("kind") in Run.Kind.values:
        qs = qs.filter(kind=params["kind"])
    if params.get("status") in Run.State.values:
        qs = qs.filter(state=params["status"])
    if (
        params.get("branch", "").isascii()
        and params.get("branch", "").isdigit()
        and len(params["branch"]) < 16
    ):
        qs = qs.filter(company=int(params["branch"]))
    val = params.get("q", "").strip()[:100]
    if val:
        qs = qs.filter(
            Q(filename__icontains=val)
            | Q(invoice__icontains=val)
            | Q(document__icontains=val)
            | Q(branch__icontains=val)
            | Q(id__istartswith=val)
        )
    ctx = paginate(request, qs)
    ctx.update(
        nav="history",
        states=Run.State.choices,
        kinds=Run.Kind.choices,
        branches=request.user.connections.all().only("company", "title"),
        completed=qs.aggregate(n=Sum("succeeded"))["n"] or 0,
    )
    return render(request, "history.html", ctx)


def month_later(when):
    start = timezone.localtime(when)
    year = start.year + int(start.month == 12)
    month = start.month % 12 + 1
    return start.replace(year=year, month=month, day=min(start.day, calendar.monthrange(year, month)[1]))


@login_required
@require_http_methods(["GET", "POST"])
def billing(request):
    if request.method == "POST":
        if request.POST.get("action") in ("tokens", "withdraw"):
            from .tokens import order

            messages.success(request, order(request.user, request.POST))
            return redirect("billing")
        if request.POST.get("agree") != "1":
            raise UserError("Подтвердите тестовое продление.")
        try:
            request_id = uuid.UUID(request.POST.get("request_id", ""))
        except ValueError as exc:
            raise UserError("Обновите страницу подписки.") from exc
        with transaction.atomic():
            account = Account.objects.select_for_update().get(user=request.user)
            if not Payment.objects.filter(request_id=request_id).exists():
                if account.until > timezone.now() + timedelta(days=31):
                    raise UserError("Доступ уже продлён. Следующее продление станет доступно позже.")
                start = max(timezone.now(), account.until)
                account.until = month_later(start)
                account.trial = False
                account.save(update_fields=["trial", "until"])
                Payment.objects.create(
                    user=request.user,
                    amount=settings.MONTHLY_PRICE,
                    start=start,
                    end=account.until,
                    request_id=request_id,
                )
                audit(
                    "billing.simulated",
                    request.user,
                    "ЮMoney · тестовое продление на календарный месяц. Списаний нет.",
                )
                messages.success(request, "Тестовая подписка продлена. Списаний нет.")
        return redirect("billing")
    return render(
        request,
        "billing.html",
        {
            "nav": "billing",
            "request_id": str(uuid.uuid4()),
            "entries": request.user.payments.order_by("-created")[:30],
            "token_request_id": str(uuid.uuid4()),
            "pending": request.user.token_orders.filter(state="pending").first(),
            "decision": request.user.token_orders.exclude(state="pending").first(),
            "movements": request.user.token_entries.select_related("run")[:50],
            "holds": request.user.runs.filter(ai_reserved__gt=0),
            "can_renew": request.user.account.until <= timezone.now() + timedelta(days=31),
        },
    )


@login_required
@require_http_methods(["GET", "POST"])
def profile(request):
    if request.method == "POST":
        account = request.user.account
        account.display_name = text(request.POST.get("name", ""), 80)
        account.save(update_fields=["display_name"])
        messages.success(request, "Имя сохранено.")
        return redirect("profile")
    docs = request.user.acceptance_set.order_by("document")
    return render(
        request,
        "profile.html",
        {
            "nav": "profile",
            "docs": docs,
            "events": request.user.events.filter(
                code__in=["user.login", "user.logout", "connection.active", "connection.disabled"]
            ).order_by("-created")[:10],
        },
    )


@require_GET
def health(request):
    with connection.cursor() as c:
        c.execute("SELECT 1")
    return JsonResponse({"status": "ok", "version": settings.VERSION, "revision": settings.REVISION})


@require_GET
def ready(request):
    fresh = (
        Heartbeat.objects.filter(
            at__gte=timezone.now() - timedelta(seconds=100), name__in=["mail", "worker"]
        ).count()
        == 2
    )
    if fresh and settings.PARSER_URL:
        import requests

        try:
            res = requests.get(
                settings.PARSER_URL.rstrip("/") + "/health/", timeout=(1, 2), allow_redirects=False
            )
            fresh = res.status_code == 200
        except requests.RequestException:
            fresh = False
    return JsonResponse({"status": "ok" if fresh else "waiting"}, status=200 if fresh else 503)
