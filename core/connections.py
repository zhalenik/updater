import time

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods, require_POST

from .models import Account, Connection, Run
from .security import UserError, audit, digest, positive, seal, take, unseal
from .yclients import API, allowed, configuration, valid_jwt


@transaction.atomic
def attach(user, company, title, mode, credential, perms, *, actor="", application=""):
    account = Account.objects.select_for_update().get(user=user)
    conn = Connection.objects.select_for_update().filter(user=user, company=company).first()
    if conn and conn.runs.filter(state__in=("running", "queued")).exists():
        raise UserError("Дождитесь завершения операции по филиалу.")
    if not conn:
        conn = Connection(user=user, company=company)
    else:
        conn.generation += 1
    conn.title = title or f"Филиал {company}"
    conn.state = "active"
    conn.mode = mode
    conn.actor = str(actor)
    conn.application = str(application)
    conn.permissions = perms
    conn.credential = seal(credential, f"conn:{user.pk}:{company}") if credential else b""
    conn.save()
    account.active_connection = conn
    account.save(update_fields=["active_connection"])
    audit("connection.active", user, f"Филиал {company} · {mode}.")
    return conn


def pending_data(request):
    encrypted = request.session.get("yc_pending")
    if encrypted:
        data = unseal(encrypted.encode(), f"pending:{request.user.pk}")
        if time.time() - data["time"] < 600:
            return data
        request.session.pop("yc_pending", None)
    return {}


def pending_save(request, **kwargs):
    request.session["yc_pending"] = seal(
        {"time": time.time(), **kwargs}, f"pending:{request.user.pk}"
    ).decode()


def attach_private(user, company, title, mode, credential):
    api = (
        API(credential, company=company)
        if mode == "jwt"
        else API(configuration()["YC_PARTNER"], credential, company)
    )
    perms = api.permissions()
    api.page(1, 1)
    if not title:
        title = api.company_title()
    return attach(user, company, title, mode, credential, perms)


def password_step(request, pending, conf):
    p = request.POST
    login = p.get("login", "").strip()
    password = p.get("password", "")
    secret = p.get("second", "").strip()
    uuid = ""
    if pending.get("challenge"):
        if not secret or digest("yc-login", login) != pending.get("identity"):
            raise UserError("Укажите прежний логин, пароль и код YCLIENTS.")
        uuid = pending["challenge"]
    if not conf["YC_PARTNER"]:
        raise UserError("Для этого способа входа нужен партнёрский ключ. Используйте JWT приложения.")
    response = API(conf["YC_PARTNER"]).authorize(login, password, secret, uuid)
    if "challenge" in response:
        pending_save(request, challenge=response["challenge"], identity=digest("yc-login", login))
        return
    credential = response["token"]
    companies = API(conf["YC_PARTNER"], credential).companies()
    pending_save(request, companies=companies, token=credential)


@sensitive_post_parameters()
@login_required
@require_http_methods(["GET", "POST"])
def connections(request):
    from .market import enabled

    user = request.user
    p = request.POST
    conf = configuration()
    pending = pending_data(request)
    if request.method == "POST":
        try:
            take(f"yc:{user.pk}", 15, 600)
            action = p.get("action")
            if action == "reset":
                request.session.pop("yc_pending", None)
                return redirect("connections")
            if action == "login":
                password_step(request, pending, conf)
                return redirect("connections")
            if action == "jwt":
                value = p.get("token", "").strip()
                if not valid_jwt(value):
                    raise UserError("Введите JWT приложения, выданный в кабинете разработчика YCLIENTS.")
                attach_private(user, positive(p.get("company")), "", "jwt", value)
            elif action == "choose":
                company = positive(p.get("company"))
                if str(company) not in pending.get("companies", {}):
                    raise UserError("Заново войдите в YCLIENTS и выберите филиал из списка.")
                attach_private(user, company, pending["companies"][str(company)], "login", pending["token"])
            elif action in ("disable", "check"):
                conn = get_object_or_404(Connection, pk=positive(p.get("connection")), user=user)
                if action == "disable":
                    with transaction.atomic():
                        obj = Connection.objects.select_for_update().get(pk=conn.pk)
                        obj.credential = b""
                        obj.state = "disabled"
                        obj.generation += 1
                        obj.permissions = {}
                        obj.save()
                        Account.objects.filter(user=user, active_connection=obj).update(
                            active_connection=None
                        )
                        Run.objects.filter(connection=obj, state__in=("running", "queued")).update(
                            stop=True
                        )
                        from .jobs import finish

                        for r in Run.objects.filter(
                            connection=obj, state__in=("preparing", "reading", "review")
                        ):
                            finish(r, "cancelled", "Подключение отключено.")
                    request.session.pop("yc_pending", None)
                    audit("connection.disabled", user, f"Филиал {conn.company}.")
                    messages.success(request, "Подключение удалено из Updater. История сохранена.")
                else:
                    if conn.mode == "market":
                        from .market import verify_active

                        verify_active(conn)
                    api = API.for_connection(conn)
                    perms = api.permissions()
                    api.page(1, 1)
                    Connection.objects.filter(
                        pk=conn.pk, state="active", generation=conn.generation
                    ).update(permissions=perms, checked=timezone.now())
                    audit("connection.checked", user, f"Филиал {conn.company}.")
                    messages.success(request, "Каталог доступен. Права проверены.")
                return redirect("connections")
            else:
                raise UserError("Выберите способ подключения.")
            request.session.pop("yc_pending", None)
            messages.success(request, "Филиал подключён. Можно загрузить таблицу.")
            return redirect("home")
        except UserError as exc:
            audit("connection.error", user, str(exc), level="warning")
            messages.error(request, str(exc))
        except IntegrityError:
            messages.error(request, "Подключение изменилось. Обновите страницу.")
    branches = list(user.connections.exclude(state="disabled").order_by("title"))
    for conn in branches:
        conn.grants = [
            label
            for k, label in [
                ("retail", "Продажа"),
                ("buy", "Себестоимость"),
                ("receipt", "Приход"),
                ("create", "Создание"),
            ]
            if allowed(conn.permissions, k)
        ]
    return render(
        request,
        "connections.html",
        {
            "nav": "connections",
            "branches": branches,
            "companies": pending.get("companies", {}),
            "second": bool(pending.get("challenge")),
            "has_login": bool(conf["YC_PARTNER"]),
            "market_url": conf["YC_MARKET_URL"] if enabled(conf) else "",
            "jwt_first": p.get("action") == "jwt" or not conf["YC_PARTNER"],
        },
    )


@login_required
@require_POST
def choose_branch(request):
    conn = get_object_or_404(
        Connection, user=request.user, pk=positive(request.POST.get("connection")), state="active"
    )
    Account.objects.filter(user=request.user).update(active_connection=conn)
    audit("branch.selected", request.user, f"Филиал {conn.company}.")
    return redirect(
        {"receipt": "receipt", "labels": "catalog_labels", "indexing": "indexing"}.get(
            request.POST.get("next"), "home"
        )
    )
