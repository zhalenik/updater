"""Fixed-host, bounded JSON calls. No tools, URLs from inputs, file storage or prompt logs."""

import json
import re
import time
from datetime import timedelta

import requests
from django.conf import settings
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone

from .models import AIConfig, AIRequest

MODEL = "deepseek-flash"
URL = "https://api.deepseek.com/chat/completions"
EMAIL = re.compile(r"(?i)[^@\s]{1,70}@[^@\s]{1,190}\.[a-zа-я]{2,20}")
SECRET = re.compile(r"(?i)\b(?:bearer\s+\S+|sk-[a-z0-9_-]{10,}|eyJ[a-z0-9._-]{30,}|[a-z0-9_-]{36,})")
CONTACT = re.compile(r"(?<!\d)(?:\+?[78][\s()-]*)?\d{3}[\s()-]*\d{3}[\s-]*\d{2}[\s-]*\d{2}(?!\d)")
SENSITIVE = re.compile(
    r"(?i)(?:\b(?:password|access_token|auth_token|secret|ключ\s+api|пароль|код\s+из\s+смс|код\s+подтверждения|реквизиты|паспорт|снилс|номер\s+карты|cvc|cvv)\b[\s:=—-]{1,5}\S{3,}|\b(?:\d[ -]?){15,19}\b)"
)
LINK = re.compile(r"(?i)(?:https?://|www\.)[^\s]+")
BAD_TEXT = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\u202a-\u202e\u2066-\u2069\ud800-\udfff]")


class AIError(Exception):
    """Stable internal codes only, never raw errors from remote services."""


def config():
    return AIConfig.objects.get_or_create(pk=1)[0]


def enabled(channel):
    if not settings.AI_ENABLED:
        return False
    cfg = config()
    return bool(
        (cfg.support if channel == "support" else cfg.documents) and cfg.day_cents and cfg.month_cents
    )


def scrub(value, *, sheet=False):
    value = BAD_TEXT.sub(" ", str(value))
    for pattern in (EMAIL, LINK, SECRET, SENSITIVE):
        value = pattern.sub("[скрыто]", value)
    # Product codes may be 10 or 11 digits. Redact phone-like contacts in free text.
    if not sheet or not value.isdecimal():
        value = CONTACT.sub("[контакт]", value)
    return value


def estimate(prompt, completion):
    # Peak uncached input 0.30 USD, output 1.20 USD per million tokens.
    return (3 * prompt + 12 * completion + 9) // 10


def usage():
    now = timezone.localtime()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month = today.replace(day=1)
    qs = AIRequest.objects.filter(created__gte=month)
    day = qs.filter(created__gte=today)
    return {
        "day": day.aggregate(n=Sum("units"))["n"] or 0,
        "month": qs.aggregate(n=Sum("units"))["n"] or 0,
        "requests": day.count(),
        "failed": day.filter(state__in=("error", "unknown", "invalid")).count(),
        "support": day.filter(kind="support").count(),
        "reserved": day.filter(state="reserved").count(),
    }


@transaction.atomic
def reserve(user, run, kind, units):
    if not settings.AI_ENABLED or not settings.DEEPSEEK_KEY:
        raise AIError("disabled")
    conf = AIConfig.objects.select_for_update().get_or_create(pk=1)[0]
    if not (conf.support if kind == "support" else conf.documents):
        raise AIError("disabled")
    now = timezone.now()
    # Protect the shared balance from excessive free questions and cancelled imports.
    recent = AIRequest.objects.filter(user=user, created__gte=now - timedelta(hours=24))
    if kind == "support":
        if recent.filter(kind=kind).count() >= 16:
            raise AIError("rate")
    elif recent.exclude(kind="support").count() >= 120:
        raise AIError("rate")
    spent = usage()
    if spent["day"] + units > conf.day_cents * 10000 or spent["month"] + units > conf.month_cents * 10000:
        raise AIError("budget")
    return AIRequest.objects.create(user=user, run=run, kind=kind, units=units)


def invoke(user, kind, system, content, *, run=None, max_tokens=900, image=None):
    if kind not in {"support", "extract", "match", "pdf"} or not 1 <= max_tokens <= 12000:
        raise AIError("bounds")
    prompt = json.dumps(content, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    prompt_limit = len(prompt.encode()) + len(system.encode()) + 128
    if prompt_limit > 120000:
        raise AIError("bounds")
    message = prompt
    if image is not None:
        if (
            kind != "pdf"
            or not isinstance(image, str)
            or len(image) > 3600000
            or not re.fullmatch(r"/9j/[A-Za-z0-9+/=]+", image)
        ):
            raise AIError("bounds")
        prompt_limit += 12000
        message = [
            {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + image}},
            {"type": "text", "text": prompt},
        ]
    request = reserve(user, run, kind, estimate(prompt_limit, max_tokens))
    started = time.monotonic()
    request.state = "unknown"
    try:
        try:
            resp = requests.post(
                URL,
                json={
                    "model": MODEL,
                    "thinking": {"type": "disabled"},
                    "messages": [
                        {"role": "system", "content": system},
                        {"role": "user", "content": message},
                    ],
                    "response_format": {"type": "json_object"},
                    "temperature": 0,
                    "max_tokens": max_tokens,
                    "stream": False,
                },
                headers={"Authorization": "Bearer " + settings.DEEPSEEK_KEY, "Accept": "application/json"},
                allow_redirects=False,
                timeout=(6, 35 if kind == "support" else 85),
            )
        except requests.RequestException:
            raise AIError("network") from None
        if resp.status_code != 200:
            request.state = "error"
            if 400 <= resp.status_code < 500:
                request.units = 0
            raise AIError("http_" + str(resp.status_code))
        if len(resp.content) > 512000:
            raise AIError("oversize")
        request.state = "invalid"
        data = resp.json()
        used = data["usage"]
        inp, out = used["prompt_tokens"], used["completion_tokens"]
        if type(inp) is not int or type(out) is not int or not (0 < inp <= 1200000 and 0 <= out <= 400000):
            raise AIError("usage")
        request.input_tokens, request.output_tokens = inp, out
        request.units = estimate(inp, out)
        first = data["choices"][0]
        if first.get("finish_reason") != "stop":
            raise AIError("incomplete")
        obj = json.loads(first["message"]["content"])
        if not isinstance(obj, dict):
            raise AIError("json")
        json.dumps(obj, ensure_ascii=False, allow_nan=False).encode("utf-8")
        request.state = "ok"
        return obj
    except (AttributeError, TypeError, KeyError, IndexError, ValueError, RecursionError):
        raise AIError("json") from None
    finally:
        request.duration_ms = min(2000000000, round(1000 * (time.monotonic() - started)))
        request.save(update_fields=["state", "units", "input_tokens", "output_tokens", "duration_ms"])
