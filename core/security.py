import functools
import hmac
import io
import json
import logging
import re
import zlib
from datetime import timedelta

from cryptography.fernet import Fernet, InvalidToken
from django.conf import settings
from django.core.files.uploadedfile import InMemoryUploadedFile
from django.core.files.uploadhandler import FileUploadHandler, StopUpload
from django.db import transaction
from django.http import HttpResponse, JsonResponse
from django.shortcuts import render
from django.utils import timezone

from catalog.limits import MIB

from .models import Event, Limit

logger = logging.getLogger("updater")


class UserError(ValueError):
    def __init__(self, message, status=400):
        super().__init__(message)
        self.status = status


def audit(code, user=None, details="", run=None, level="info"):
    return Event.objects.create(
        user=user if getattr(user, "is_authenticated", False) else None,
        code=code,
        details=details[:400],
        run=run,
        level=level,
    )


def digest(*parts):
    return hmac.digest(
        settings.SECRET_KEY.encode(), "\0".join(str(v) for v in parts).encode(), "sha256"
    ).hex()


def seal(data, scope):
    raw = json.dumps(
        [str(scope), data], separators=(",", ":"), ensure_ascii=False, allow_nan=False
    ).encode()
    return Fernet(settings.VAULT_KEY).encrypt(zlib.compress(raw, 3))


def unseal(data, scope):
    try:
        stored, value = json.loads(zlib.decompress(Fernet(settings.VAULT_KEY).decrypt(bytes(data))))
        if stored == str(scope):
            return value
    except (InvalidToken, ValueError, zlib.error, TypeError):
        pass
    raise UserError("Не удалось открыть сохранённые данные. Подключитесь заново.", 409)


def ip(request):
    if settings.LOCAL:
        return request.META.get("REMOTE_ADDR", "")
    return request.META.get("HTTP_X_REAL_IP") or request.META.get("REMOTE_ADDR", "")


@transaction.atomic
def take(key, count, seconds):
    now = timezone.now()
    bucket, _ = Limit.objects.select_for_update().get_or_create(
        key=digest("limit", key), defaults={"expires": now + timedelta(seconds=seconds)}
    )
    if bucket.expires <= now:
        bucket.expires = now + timedelta(seconds=seconds)
        bucket.count = 0
    if bucket.count >= count:
        raise UserError("Слишком много запросов. Повторите через несколько минут.", 429)
    bucket.count += 1
    bucket.save()


def text(value, max_length=250, required=False):
    if (
        not isinstance(value, str)
        or len(value) > max_length
        or re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069\ud800-\udfff]", value)
    ):
        raise UserError("Проверьте длину и формат текста.")
    value = value.strip()
    if required and not value:
        raise UserError("Заполните обязательные поля.")
    return value


def positive(value):
    if type(value) not in (str, int) or not re.fullmatch(r"[1-9][0-9]{0,14}", str(value)):
        raise UserError("Проверьте идентификатор.")
    return int(value)


def payload(request, limit=65536):
    try:
        if request.content_type != "application/json" or len(request.body) > limit:
            raise ValueError()
        data = json.loads(request.body)
        if not isinstance(data, dict):
            raise ValueError()
        # Reject malformed Unicode before a value can be stored in JSONB.
        encoded = json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
        if b"\\u0000" in encoded:
            raise ValueError()
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise UserError("Некорректное содержимое запроса.") from exc


def api(fn):
    @functools.wraps(fn)
    def inner(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"error": "Сеанс завершён. Войдите снова."}, status=401)
        try:
            return fn(request, *args, **kwargs)
        except UserError as exc:
            return JsonResponse({"error": str(exc)}, status=exc.status)

    return inner


class WorkbookUpload(FileUploadHandler):
    """Bounded, in memory only. Do not rely on the client Content-Length or MIME type."""

    def new_file(self, *args, **kwargs):
        super().new_file(*args, **kwargs)
        if (
            self.request.path != "/api/upload/"
            or self.field_name != "file"
            or not re.fullmatch(
                r"[^/\\\x00-\x1f\u202a-\u202e\u2066-\u2069\ud800-\udfff]{1,150}\.(?:xlsx?|pdf)",
                self.file_name,
                re.I,
            )
        ):
            self.request.upload_error = "Выберите XLS, XLSX или PDF с коротким именем."
            raise StopUpload()
        self.file = io.BytesIO()

    def receive_data_chunk(self, raw_data, start):
        if start + len(raw_data) > self.request.upload_mb * MIB:
            self.request.upload_error = f"Файл больше {self.request.upload_mb} МБ. Разделите его на части."
            raise StopUpload()
        self.file.write(raw_data)

    def file_complete(self, file_size):
        self.file.seek(0)
        return InMemoryUploadedFile(
            self.file, self.field_name, self.file_name, "application/octet-stream", file_size, None
        )


class Headers:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        try:
            length = int(request.META.get("CONTENT_LENGTH") or "0")
        except ValueError:
            length = -1
        limit = MIB
        error = "Превышен размер запроса."
        if request.path == "/api/upload/":
            from .archive import policy

            request.upload_mb = policy().megabytes
            limit = request.upload_mb * MIB + 65536
            error = f"Слишком большой файл. Лимит — {request.upload_mb} МБ."
        if length < 0 or length > limit:
            return JsonResponse({"error": error}, status=413)
        response = self.get_response(request)
        captcha = request.path in {"/register/", "/login/"}
        domains = (
            " https://smartcaptcha.cloud.yandex.ru https://smartcaptcha.yandexcloud.net https://yastatic.net https://*.yandex.ru https://*.yandex.net"
            if captcha
            else ""
        )
        response["Content-Security-Policy"] = (
            f"default-src 'self'; base-uri 'none'; script-src 'self'{domains}; object-src 'none'; "
            f"img-src 'self' data:{domains}; style-src 'self' 'unsafe-inline'{domains}; "
            f"font-src 'self' data:{domains}; connect-src 'self'{domains}; "
            f"frame-src 'self'{domains}; frame-ancestors 'none'; form-action 'self'"
        )
        scanner = (
            getattr(getattr(request, "resolver_match", None), "url_name", "")
            in {"catalog_labels", "labels", "run", "indexing"}
            and getattr(request, "user", None)
            and request.user.is_authenticated
            and response.status_code == 200
        )
        camera = "(self)" if scanner else "()"
        response["Permissions-Policy"] = f"camera={camera}, microphone=(), geolocation=(), payment=()"
        if scanner:
            response["Content-Security-Policy"] += "; worker-src 'self'; media-src 'self' blob:"
        if not request.path.startswith("/assets/"):
            response["Cache-Control"] = "private, no-store"
        if hasattr(request, "user") and request.user.is_authenticated and request.path.startswith("/app/"):
            from .models import Account

            now = timezone.now()
            Account.objects.filter(
                user_id=request.user.pk, last_activity__lt=now - timedelta(minutes=5)
            ).update(last_activity=now)
        return response

    def process_exception(self, request, exception):
        if isinstance(exception, UserError):
            return error_response(request, exception.status, str(exception))
        from django.core.exceptions import PermissionDenied, SuspiciousOperation
        from django.http import Http404

        if not isinstance(exception, (Http404, PermissionDenied, SuspiciousOperation)):
            kind = exception.__class__.__name__
            view = getattr(getattr(request, "resolver_match", None), "url_name", "") or "view"
            logger.error("Request error %s %s", view, kind)
            try:
                audit("system.error", getattr(request, "user", None), f"{view} · {kind}", level="error")
            except Exception:
                logger.error("Audit storage unavailable")
        return None


def error_response(request, status, msg):
    if request.path.startswith(("/api/", "/webhook/")):
        return JsonResponse({"error": msg}, status=status)
    if status == 500:
        return HttpResponse(
            "<!doctype html><html lang='ru'><meta charset='utf-8'><title>Updater</title><h1>Сервис временно недоступен</h1><p>Обновите страницу через минуту.</p><a href='/'>Вернуться в Updater</a></html>",
            status=500,
        )
    return render(request, "error.html", {"msg": msg, "status": status}, status=status)


def csrf_error(request, reason=""):
    if request.path in ("/register/", "/login/"):
        return render(
            request,
            "error.html",
            {
                "msg": "Откройте форму заново",
                "hint": "Сайт не смог подтвердить отправку формы. Проверьте, что браузер разрешает cookie для Updater, и откройте форму в этой вкладке.",
                "status": 403,
                "retry": request.path,
            },
            status=403,
        )
    return error_response(request, 403, "Сеанс формы истёк. Обновите страницу и повторите действие.")


def not_found(request, exception):
    return error_response(request, 404, "Эта страница недоступна или её адрес изменился.")


def forbidden(request, exception):
    return error_response(request, 403, "Недостаточно прав для этого действия.")


def invalid(request, exception):
    return error_response(request, 400, "Запрос отклонён. Проверьте содержимое формы.")


def internal(request):
    return error_response(request, 500, "")
