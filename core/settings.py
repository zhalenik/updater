import json
import os
import secrets
import sys
from pathlib import Path

from cryptography.fernet import Fernet
from django.core.exceptions import ImproperlyConfigured

BASE_DIR = Path(__file__).resolve().parent.parent
VERSION = (BASE_DIR / "VERSION").read_text().strip()
REVISION = os.getenv("REVISION", "local")[:12]
TESTING = len(sys.argv) > 1 and sys.argv[1] == "test"
LOCAL = TESTING or os.getenv("UPDATER_LOCAL") == "1"
DEBUG = False
env = os.environ.get
secretfile = env("UPDATER_CONFIG")
private = json.loads(Path(secretfile).read_text(encoding="utf-8")) if secretfile else {}


def cfg(name, default=""):
    return private.get(name, env(name, default))


PUBLIC_HOST = cfg("PUBLIC_HOST", "updater.zhvakin.space")
ALLOWED_HOSTS = [PUBLIC_HOST] + (["localhost", "127.0.0.1", "testserver"] if LOCAL else [])
SECRET_KEY = cfg("SECRET_KEY")
VAULT_KEY = cfg("VAULT_KEY")
if LOCAL:
    SECRET_KEY = SECRET_KEY or secrets.token_urlsafe(64)
    VAULT_KEY = VAULT_KEY or Fernet.generate_key().decode()
if len(SECRET_KEY) < 48 or not VAULT_KEY or VAULT_KEY == SECRET_KEY:
    raise ImproperlyConfigured("Set a unique SECRET_KEY and VAULT_KEY")
Fernet(VAULT_KEY)
PG = cfg("POSTGRES_HOST")
if PG:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": cfg("POSTGRES_DB", "updater"),
            "USER": cfg("POSTGRES_USER", "updater"),
            "PASSWORD": cfg("POSTGRES_PASSWORD"),
            "HOST": PG,
            "PORT": cfg("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
            "OPTIONS": {
                "connect_timeout": 5,
                "options": "-c statement_timeout=45000 -c lock_timeout=15000",
            },
        }
    }
elif LOCAL:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": cfg("DB_PATH", str(BASE_DIR / "local.sqlite3")),
            "OPTIONS": {"timeout": 20, "transaction_mode": "IMMEDIATE"},
        }
    }
else:
    raise ImproperlyConfigured("Production requires PostgreSQL")

ROOT_URLCONF = "core.urls"
WSGI_APPLICATION = "core.wsgi.application"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
INSTALLED_APPS = [
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "core",
]
MIDDLEWARE = [
    "core.security.Headers",
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]
TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "core.context.shared",
            ]
        },
    }
]
LANGUAGE_CODE = "ru"
TIME_ZONE = "Europe/Moscow"
USE_TZ = True
STATIC_URL = "/assets/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
WHITENOISE_USE_FINDERS = LOCAL
WHITENOISE_AUTOREFRESH = LOCAL
WHITENOISE_MAX_AGE = 0 if LOCAL else 3600
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {
        "BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"
        if LOCAL
        else "whitenoise.storage.CompressedManifestStaticFilesStorage"
    },
}
LOGIN_URL = "/login/"
LOGOUT_REDIRECT_URL = "/"
LOGIN_REDIRECT_URL = "/app/"
SESSION_COOKIE_NAME = "updater_session" if LOCAL else "__Host-updater"
SESSION_COOKIE_SECURE = not LOCAL
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_AGE = 60 * 60 * 24 * 14
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_NAME = "updater_csrf" if LOCAL else "__Host-updater_csrf"
CSRF_COOKIE_SECURE = not LOCAL
CSRF_COOKIE_HTTPONLY = True
CSRF_COOKIE_SAMESITE = "Lax"
CSRF_FAILURE_VIEW = "core.security.csrf_error"
SECURE_CONTENT_TYPE_NOSNIFF = True
# Native POST forms must supply Origin or a same-site Referer for Django CSRF.
SECURE_REFERRER_POLICY = "same-origin"
SECURE_CROSS_ORIGIN_OPENER_POLICY = "same-origin"
SECURE_SSL_REDIRECT = not LOCAL
SECURE_HSTS_SECONDS = 31536000 if not LOCAL else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
X_FRAME_OPTIONS = "DENY"
# Only the internal HTTP gateway can reach gunicorn. It sets the scheme unconditionally.
if not LOCAL:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")

FILE_UPLOAD_HANDLERS = ["core.security.WorkbookUpload"]
DATA_UPLOAD_MAX_NUMBER_FILES = 1
DATA_UPLOAD_MAX_NUMBER_FIELDS = 100
DATA_UPLOAD_MAX_MEMORY_SIZE = 1024 * 1024
FILE_UPLOAD_MAX_MEMORY_SIZE = 51 * 1024 * 1024
PARSER_URL = cfg("PARSER_URL", "")
if not LOCAL and not PARSER_URL:
    raise ImproperlyConfigured("Set the isolated parser URL")

GATEBOT_URL = cfg("GATEBOT_URL", "").rstrip("/")
GATEBOT_TOKEN = cfg("GATEBOT_TOKEN")
CAPTCHA_KEY = cfg("SMARTCAPTCHA_SITE_KEY")
CAPTCHA_SECRET = cfg("SMARTCAPTCHA_SECRET_KEY")
ADMIN_PHONE = cfg("ADMIN_PHONE")
ADMIN_EMAIL = cfg("ADMIN_EMAIL")
SUPPORT_EMAIL = cfg("SUPPORT_EMAIL", ADMIN_EMAIL)
OPERATOR = cfg("OPERATOR", "Оператор сервиса Updater")
EMAIL_HOST = cfg("SMTP_HOST")
SMTP_READY = cfg("SMTP_READY", False) is True
EMAIL_HOST_USER = cfg("SMTP_USER")
EMAIL_HOST_PASSWORD = cfg("SMTP_PASSWORD")
EMAIL_PORT = int(cfg("SMTP_PORT", 465))
EMAIL_USE_SSL = EMAIL_PORT == 465
EMAIL_USE_TLS = not EMAIL_USE_SSL
EMAIL_TIMEOUT = 12
DEFAULT_FROM_EMAIL = cfg("SMTP_FROM", EMAIL_HOST_USER)
EMAIL_BACKEND = (
    "django.core.mail.backends.locmem.EmailBackend"
    if TESTING
    else "django.core.mail.backends.smtp.EmailBackend"
)
TRIAL_DAYS = int(cfg("TRIAL_DAYS", 14))
MONTHLY_PRICE = int(cfg("MONTHLY_PRICE", 990))
YC_PARTNER = cfg("YC_PARTNER")
YC_PARTNER_JWT = cfg("YC_PARTNER_JWT")
YC_APP_JWT = cfg("YC_APP_JWT")
YC_APP_ID = cfg("YC_APP_ID")
YC_MARKET_SIGNATURE = cfg("YC_MARKET_SIGNATURE")
YC_MARKET_URL = cfg("YC_MARKET_URL")
YC_MIN_INTERVAL = float(cfg("YC_MIN_INTERVAL", 0.38))
DRAFT_HOURS = 2
HISTORY_DAYS = int(cfg("HISTORY_DAYS", 365))

# Never include query strings, tokens, POST bodies, third-party responses or usernames in console logs.
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"null": {"class": "logging.NullHandler"}, "console": {"class": "logging.StreamHandler"}},
    "loggers": {
        "django": {"handlers": ["null"], "propagate": False},
        "updater": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}

# The worker alone receives the key. Web only needs the availability flag.
DEEPSEEK_KEY = cfg("AI_API_KEY") or cfg("DEEPSEEK_KEY")
AI_ENABLED = cfg("AI_ENABLED", "0") in ("1", "true", True)
