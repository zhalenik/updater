"""Marketplace registration and lifecycle. No app installation on an incoming GET."""

import base64
import binascii
import hashlib
import hmac
import json
import re
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import IntegrityError, transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .connections import attach
from .identity import phone
from .installer import current_installer
from .models import Account, Connection, Installation, MarketIntent, Run
from .security import UserError, audit, digest, ip, payload, positive, seal, take, unseal
from .yclients import API, configuration, valid_jwt

DISABLED = "Подключение через маркетплейс пока недоступно. Войдите в кабинет и выберите другой способ."
INVALID = "Данные перехода не подтверждены. Откройте Updater из карточки YCLIENTS ещё раз."


def enabled(conf):
    return bool(
        re.fullmatch(r"[1-9]\d{0,14}", str(conf["YC_APP_ID"]))
        and valid_jwt(conf["YC_PARTNER_JWT"])
        and valid_jwt(conf["YC_APP_JWT"])
        and conf["YC_MARKET_SIGNATURE"]
    )


def parse_redirect(q, secret):
    one = q.getlist("salon_id")
    many = q.getlist("salon_ids[]")
    if (one and many) or len(one) > 1 or not 1 <= len(one or many) <= 50:
        raise UserError(INVALID)
    ids = list(dict.fromkeys(positive(i) for i in one or many))
    encoded = q.get("user_data", "")
    sig = q.get("user_data_sign", "")
    if (
        len(q.getlist("user_data")) != 1
        or len(q.getlist("user_data_sign")) != 1
        or not secret
        or not re.fullmatch(r"[0-9a-fA-F]{64}", sig)
        or len(encoded) > 12000
    ):
        raise UserError(INVALID)
    try:
        raw = base64.b64decode(encoded, validate=True)
        if not hmac.compare_digest(sig.lower(), hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()):
            raise ValueError()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        actors = {positive(data[k]) for k in ("user_id", "id") if k in data}
        if len(actors) != 1:
            raise ValueError()
        if "salon_id" in data and ids != [positive(data["salon_id"])]:
            raise ValueError()
        return {
            "companies": ids,
            "actor": str(actors.pop()),
            "phone": digest("market-phone", phone(data.get("phone", ""))),
        }
    except (ValueError, TypeError, binascii.Error, RecursionError) as exc:
        raise UserError(INVALID) from exc


def status(api, company, app):
    data, _ = api.call("GET", f"/marketplace/salon/{positive(company)}/application/{positive(app)}")
    if not isinstance(data, dict) or not isinstance(data.get("connection_status"), dict):
        raise UserError(INVALID)
    state = data["connection_status"]
    if str(state.get("salon_id")) != str(company) or str(state.get("marketplace_application_id")) != str(
        app
    ):
        raise UserError(INVALID)
    return data


def verify_active(conn):
    conf = configuration()
    if not enabled(conf) or str(conf["YC_APP_ID"]) != str(conn.application):
        raise UserError(DISABLED)
    data = status(API(conf["YC_PARTNER_JWT"]), conn.company, conn.application)
    if current_installer(data, conn.company, conn.application) != conn.actor:
        raise UserError("Установка в YCLIENTS не подтверждена. Подключите приложение заново.")


@require_GET
def begin(request):
    conf = configuration()
    if not enabled(conf):
        raise UserError(DISABLED, 503)
    take("market:" + ip(request), 20, 600)
    info = parse_redirect(request.GET, conf["YC_MARKET_SIGNATURE"])
    obj = MarketIntent()
    info["app"] = str(conf["YC_APP_ID"])
    obj.data = seal(info, f"market:{obj.pk}")
    obj.save()
    request.session["market"] = str(obj.pk)
    return redirect("market_confirm" if request.user.is_authenticated else "register")


def installer_pending(data, actor, company, app):
    logs = data.get("logs")
    if not isinstance(logs, list) or not logs or not all(isinstance(log, dict) for log in logs):
        return False
    last = max(str(log.get("changed_at") or "") for log in logs)
    recent = [log for log in logs if log.get("changed_at") == last]
    if not last or len(recent) != 1:
        return False
    log = recent[0]
    return (
        log.get("status_to") == "pending"
        and log.get("source") == "marketplace"
        and str(log.get("user_id")) == actor
        and str(log.get("salon_id", company)) == str(company)
        and str(log.get("marketplace_application_id", app)) == str(app)
    )


def activate(user, intent, info, company, conf):
    app = info["app"]
    inst, _ = Installation.objects.get_or_create(company=company)
    old = inst.generation
    client = API(conf["YC_PARTNER_JWT"])
    data = status(client, company, app)
    if data["connection_status"].get("status") == "pending":
        if not installer_pending(data, info["actor"], company, app):
            raise UserError(INVALID)
        with transaction.atomic():
            attempt = Installation.objects.select_for_update().get(company=company)
            if (
                attempt.generation != old
                or attempt.status == "requesting"
                and attempt.updated > timezone.now() - timedelta(minutes=5)
            ):
                raise UserError("Подключение уже обрабатывается. Проверьте его позже.")
            attempt.status = "requesting"
            attempt.save()
        client.call(
            "POST",
            "/marketplace/partner/callback",
            body={"salon_id": company, "application_id": int(app)},
            write=True,
        )
        data = status(client, company, app)
    if current_installer(data, company, app) != info["actor"]:
        raise UserError("Установка не подтверждена для этого пользователя YCLIENTS.")
    api = API(conf["YC_APP_JWT"], company=company)
    perms = api.permissions()
    api.page(1, 1)
    title = api.company_title()
    with transaction.atomic():
        locked = Installation.objects.select_for_update().get(company=company)
        if locked.generation != old or not MarketIntent.objects.filter(
            pk=intent.pk, used=False, created__gte=timezone.now() - timedelta(hours=1)
        ).update(used=True, data=b""):
            raise UserError(INVALID)
        attach(user, company, title, "market", None, perms, actor=info["actor"], application=app)
        locked.generation += 1
        locked.status = "active"
        locked.save()


@login_required
@require_http_methods(["GET", "POST"])
def confirm(request):
    conf = configuration()
    intent = MarketIntent.objects.filter(
        pk=request.session.get("market"), used=False, created__gte=timezone.now() - timedelta(hours=1)
    ).first()
    if not intent or not enabled(conf):
        raise UserError(INVALID)
    info = unseal(intent.data, f"market:{intent.pk}")
    if info["app"] != str(conf["YC_APP_ID"]) or not hmac.compare_digest(
        info["phone"], digest("market-phone", request.user.username)
    ):
        raise UserError("Войдите с подтверждённым номером установщика YCLIENTS.", 403)
    if request.method == "POST":
        try:
            take(f"market-user:{request.user.pk}", 8, 600)
            company = positive(request.POST.get("company"))
            if company not in info["companies"] or request.POST.get("confirm") != "1":
                raise UserError(INVALID)
            activate(request.user, intent, info, company, conf)
            request.session.pop("market", None)
            messages.success(request, "Приложение подключено.")
            return redirect("home")
        except UserError as exc:
            messages.error(request, str(exc))
        except IntegrityError:
            messages.error(request, "Этот филиал уже подключён к другому кабинету.")
    return render(request, "market.html", {"nav": "connections", "companies": info["companies"]})


@transaction.atomic
def deactivate(company, app, event):
    install, _ = Installation.objects.select_for_update().get_or_create(company=company)
    desired = "frozen" if event == "freeze" else "uninstalled"
    if install.status == desired or install.status == "uninstalled" and desired == "frozen":
        return
    install.status = desired
    install.generation += 1
    install.save()
    for c in (
        Connection.objects.select_for_update()
        .filter(company=company, mode="market", application=str(app))
        .exclude(state="disabled")
    ):
        c.state = desired
        c.generation += 1
        c.credential = b""
        c.permissions = {}
        c.save()
        Account.objects.filter(active_connection=c).update(active_connection=None)
        Run.objects.filter(connection=c, state__in=("queued", "running")).update(stop=True)
        from .jobs import finish

        for r in Run.objects.filter(connection=c, state__in=("preparing", "reading", "review")):
            finish(r, "cancelled", "Установка YCLIENTS приостановлена.")
        audit("market." + desired, c.user, f"Филиал {company}.", level="warning")


@csrf_exempt
@sensitive_post_parameters()
@require_POST
def webhook(request):
    try:
        data = payload(request, 8192)
        conf = configuration()
        secret = conf["YC_MARKET_SIGNATURE"]
        value = data.get("partner_token")
        if (
            not secret
            or not isinstance(value, str)
            or not hmac.compare_digest(secret.encode(), value.encode())
            or str(positive(data.get("application_id"))) != str(conf["YC_APP_ID"])
            or data.get("event") not in ("freeze", "uninstall")
        ):
            raise UserError(INVALID)
        company = positive(data.get("salon_id"))
    except UserError:
        return JsonResponse({"success": False}, status=403)
    deactivate(company, conf["YC_APP_ID"], data["event"])
    return JsonResponse({"success": True})
