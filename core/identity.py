import hashlib
import hmac
import re
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login, logout
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_GET, require_http_methods, require_POST

from .models import Acceptance, Account, Challenge
from .security import UserError, audit, digest, ip, take

DOCUMENTS = ("terms", "consent", "policy")


def documents():
    from .archive import policy

    days = policy().days
    result = {}
    for name in DOCUMENTS:
        content = (settings.BASE_DIR / "legal" / f"{name}.txt").read_text(encoding="utf-8").strip()
        for k, value in {
            "support": settings.SUPPORT_EMAIL,
            "operator": settings.OPERATOR,
            "hours": settings.DRAFT_HOURS,
            "days": max(days, settings.HISTORY_DAYS),
            "archive": f"до {days} дней после загрузки" if days else "только на время обработки",
        }.items():
            content = content.replace("{{" + k + "}}", str(value))
        result[name] = {"content": content, "version": hashlib.sha256(content.encode()).hexdigest()}
    return result


@require_GET
def legal(request, kind):
    if kind not in DOCUMENTS:
        from django.http import Http404

        raise Http404
    doc = documents()[kind]
    if request.GET.get("version") and request.user.is_authenticated:
        saved = get_object_or_404(
            Acceptance, user=request.user, document=kind, version=request.GET["version"]
        )
        doc = {"content": saved.content, "version": saved.version}
    parts = doc["content"].split("\n\n")
    return render(
        request,
        "legal.html",
        {
            "title": parts[0],
            "sections": [p.split("\n", 1) for p in parts[1:]],
            "version": doc["version"][:12],
        },
    )


def phone(raw):
    phone = re.sub(r"[\s()+-]", "", str(raw))
    if re.fullmatch("9[0-9]{9}", phone):
        return "+7" + phone
    if re.fullmatch("[78][0-9]{10}", phone):
        return "+7" + phone[1:]
    raise UserError("Введите телефон с кодом страны +7.")


def masked(number):
    return f"+7 {number[2:5]} •••-••-{number[-2:]}"


def captcha(value, remote):
    if not value or len(value) > 8192 or not settings.CAPTCHA_SECRET:
        return False
    try:
        r = requests.post(
            "https://smartcaptcha.cloud.yandex.ru/validate",
            data={"secret": settings.CAPTCHA_SECRET, "token": value, "ip": remote},
            timeout=(3, 5),
            allow_redirects=False,
        )
        out = r.json()
        return (
            r.status_code == 200 and out.get("status") == "ok" and out.get("host") == settings.PUBLIC_HOST
        )
    except (requests.RequestException, ValueError, AttributeError):
        return False


def send_code(number, action):
    template = (
        "Код регистрации в Updater — {code}. Действует 5 минут."
        if action == "register"
        else "Код входа в Updater — {code}. Никому не сообщайте код."
    )
    if settings.GATEBOT_TOKEN and settings.GATEBOT_URL.startswith("https://"):
        try:
            r = requests.post(
                settings.GATEBOT_URL + "/api/v1/codes/sms",
                headers={"Authorization": "Bearer " + settings.GATEBOT_TOKEN},
                json={"phone": number, "template": template},
                timeout=(3, 12),
                allow_redirects=False,
            )
            code = r.json() if r.status_code == 200 else None
            if isinstance(code, str) and re.fullmatch("[0-9]{6}", code):
                return code
        except (ValueError, requests.RequestException):
            pass
    audit("sms.error", level="error", details="Gatebot не подтвердил отправку.")
    raise UserError("Не удалось отправить SMS. Повторите через минуту.")


def begin(request, action, versions):
    p = request.POST
    number = phone(p.get("phone", ""))
    if action == "register" and (
        p.get("consent") != "1" or p.get("terms") != "1" or p.get("versions") != digest(*versions.values())
    ):
        raise UserError("Ознакомьтесь с актуальными документами и подтвердите оба согласия.")
    addr = ip(request)
    take("captcha:" + addr, 45, 600)
    if not captcha(p.get("smart-token", ""), addr):
        raise UserError("Пройдите проверку Яндекса ещё раз.")
    take("sms-ip:" + addr, 30, 3600)
    take("sms-delay:" + number, 1, 60)
    take("sms-phone:" + number, 8, 3600)
    exists = User.objects.filter(username=number, is_active=True).exists()
    if action == "register" and exists:
        raise UserError("Номер уже зарегистрирован. Выберите «Войти».")
    if action == "login" and not exists:
        raise UserError("Нет активного кабинета. Зарегистрируйтесь или обратитесь в поддержку.")
    ch = Challenge.objects.create(
        number_hash=digest("phone", number),
        ip_hash=digest("ip", addr),
        action=action,
        documents=versions if action == "register" else {},
    )
    otp = send_code(number, action)
    with transaction.atomic():
        Challenge.objects.filter(number_hash=ch.number_hash, used=False).exclude(pk=ch.pk).update(
            used=True, proof=""
        )
        ch.proof = digest("sms", ch.pk, otp)
        ch.save(update_fields=["proof"])
    request.session.cycle_key()
    request.session["verification"] = {
        "id": str(ch.pk),
        "number": number,
        "action": action,
        "expires": int(ch.created.timestamp()) + 300,
    }
    audit("sms.sent", details="Регистрация" if action == "register" else "Вход")


@transaction.atomic
def confirm(pending, otp):
    ch = (
        Challenge.objects.select_for_update()
        .filter(
            pk=pending["id"],
            action=pending["action"],
            used=False,
            number_hash=digest("phone", pending["number"]),
            attempts__lt=5,
            created__gt=timezone.now() - timedelta(minutes=5),
        )
        .first()
    )
    if not ch or not ch.proof:
        return None
    valid = bool(re.fullmatch("[0-9]{6}", otp)) and hmac.compare_digest(ch.proof, digest("sms", ch.pk, otp))
    ch.attempts += 1
    if valid or ch.attempts >= 5:
        ch.proof = ""
        ch.used = True
    ch.save()
    return ch if valid else None


@transaction.atomic
def register(number, challenge, docs):
    if challenge.documents != {k: v["version"] for k, v in docs.items()}:
        raise UserError("Редакция документов изменилась. Подтвердите её и запросите код заново.")
    admin = bool(settings.ADMIN_PHONE and number == settings.ADMIN_PHONE)
    account = User(username=number, is_staff=admin, is_superuser=admin)
    account.set_unusable_password()
    account.save()
    Account.objects.create(user=account)
    Acceptance.objects.bulk_create(
        [
            Acceptance(user=account, document=k, challenge=challenge.pk, source=challenge.ip_hash, **v)
            for k, v in docs.items()
        ]
    )
    audit("user.registered", account, "Регистрация подтверждена по SMS.")
    return account


@sensitive_post_parameters()
@never_cache
@require_http_methods(["GET", "POST"])
def entry(request, action):
    if request.user.is_authenticated:
        return redirect("home")
    docs = documents()
    versions = {k: v["version"] for k, v in docs.items()}
    pending = request.session.get("verification")
    if pending and (pending["expires"] <= time.time() or pending["action"] != action):
        request.session.pop("verification", None)
        pending = None
    ready = bool(
        settings.CAPTCHA_KEY and settings.CAPTCHA_SECRET and settings.GATEBOT_URL and settings.GATEBOT_TOKEN
    )
    if request.method == "POST":
        try:
            if "reset" in request.POST:
                request.session.pop("verification", None)
                return redirect(request.path)
            if not ready:
                raise UserError("Вход временно недоступен. Обратитесь в поддержку.")
            if not pending:
                begin(request, action, versions)
                return redirect(request.path)
            challenge = confirm(pending, request.POST.get("otp", "").strip())
            if not challenge:
                raise UserError("Код неверный или истёк. После пяти попыток запросите новый.")
            request.session.pop("verification", None)
            number = pending["number"]
            pending = None
            user = (
                register(number, challenge, docs)
                if action == "register"
                else User.objects.filter(username=number, is_active=True).first()
            )
            if not user:
                raise UserError("Кабинет недоступен.")
            login(request, user)
            audit("user.login", user, "Вход подтверждён по SMS.")
            if request.session.get("market"):
                return redirect("market_confirm")
            return redirect("home")
        except IntegrityError:
            messages.error(request, "Номер уже использован. Выберите вход или обратитесь в поддержку.")
        except UserError as exc:
            messages.error(request, str(exc))
    return render(
        request,
        "auth.html",
        {
            "signup": action == "register",
            "key": settings.CAPTCHA_KEY,
            "ready": ready,
            "pending": masked(pending["number"]) if pending else "",
            "versions": digest(*versions.values()),
            "typed": request.POST.get("phone", "")[:22],
        },
    )


@require_POST
def signout(request):
    if request.user.is_authenticated:
        audit("user.logout", request.user)
    logout(request)
    return redirect("landing")
