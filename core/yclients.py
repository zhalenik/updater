"""Small, fixed-origin YCLIENTS adapter. No request on import, no write retries."""

import re
import time
from datetime import timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

import requests
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from catalog.limits import MAX_GOODS
from catalog.matching import EDITABLE, EXTRA_FIELDS, IDENTITY

from .models import ApiSlot, Configuration
from .security import UserError, positive, unseal

ORIGIN = "https://partner-api.yclients.ru"
V1 = "/api/v1/"
ACCEPT = "application/vnd.yclients.v2+json"
AUTH_ERROR = "Проверьте логин, пароль и права пользователя в YCLIENTS."
CONNECTION_ERROR = "Не удалось связаться с YCLIENTS. Повторите позже."
BAD_DATA = "YCLIENTS вернул неполные данные. Проверьте подключение и права."
UNKNOWN = "Ответ YCLIENTS не подтверждён. Сверьте результат в YCLIENTS перед новой попыткой."
CODES = {
    400: "Проверьте данные для YCLIENTS.",
    401: "Токен отклонён. Подключите YCLIENTS заново.",
    403: "YCLIENTS отказал в доступе. Проверьте права на товары и склад.",
    404: "Объект не найден в YCLIENTS.",
    409: "Данные изменились в YCLIENTS. Сверьте карточку.",
    422: "YCLIENTS отклонил данные. Проверьте поля и единицы измерения.",
    429: "Достигнут лимит запросов YCLIENTS. Повторите через минуту.",
}


class YCError(UserError):
    def __init__(self, msg, code=0, unknown=False):
        super().__init__(msg, 409 if code == 409 or unknown else 422 if code == 422 else 502)
        self.code = code
        self.unknown = unknown


def configuration():
    names = (
        "YC_PARTNER",
        "YC_PARTNER_JWT",
        "YC_APP_JWT",
        "YC_APP_ID",
        "YC_MARKET_SIGNATURE",
        "YC_MARKET_URL",
    )
    result = {k: getattr(settings, k, "") for k in names}
    row = Configuration.objects.filter(key="yclients").first()
    if row:
        result.update(unseal(row.value, "yclients"))
    return result


def throttle():
    delay = settings.YC_MIN_INTERVAL
    if delay <= 0 and settings.LOCAL:
        return
    delay = max(0.33, delay)
    with transaction.atomic():
        slot, _ = ApiSlot.objects.select_for_update().get_or_create(name="partner")
        now = timezone.now()
        wait = max(0, (slot.available - now).total_seconds())
        if wait > 8:
            raise YCError(CODES[429], 429)
        slot.available = now + timedelta(seconds=wait + delay)
        slot.save()
    if wait > 0:
        time.sleep(wait)


def token(value):
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9._~+/=-]{12,4096}", value):
        raise YCError("Проверьте формат токена YCLIENTS.")
    return value


def valid_jwt(value):
    return (
        isinstance(value, str)
        and bool(re.fullmatch(r"[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+", value))
        and 40 < len(value) <= 4096
    )


def sanitized(s, n=180):
    return re.sub(r"[\x00-\x1f\u202a-\u202e\u2066-\u2069]", " ", str(s or ""))[:n].strip()


def amount(value, qty=False):
    if value is None or value == "":
        return ""
    try:
        n = Decimal(str(value))
        if not n.is_finite() or abs(n.adjusted()) > 20:
            raise ValueError()
        step = Decimal("0.001" if qty else "0.01")
        return format(n.quantize(step, rounding=ROUND_HALF_UP).normalize(), "f")
    except (ValueError, TypeError, InvalidOperation) as exc:
        raise YCError(BAD_DATA) from exc


def transaction_cost(values):
    return (Decimal(values["qty"]) * Decimal(values["buy"])).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )


def optional_id(v):
    if type(v) in (str, int) and re.fullmatch(r"[1-9]\d{0,14}", str(v)):
        return int(v)
    return 0


def item(raw, company):
    if not isinstance(raw, dict):
        raise YCError(BAD_DATA)
    belongs = raw.get("salon_id") or raw.get("company_id")
    if belongs is not None and str(belongs) != str(company):
        raise YCError("В ответе YCLIENTS указан другой филиал.")
    pk = optional_id(raw.get("good_id") or raw.get("id"))
    if not pk or not sanitized(raw.get("title")):
        raise YCError(BAD_DATA)
    stock = {}
    for s in raw.get("actual_amounts") or []:
        if isinstance(s, dict) and (warehouse := optional_id(s.get("storage_id"))):
            stock[str(warehouse)] = amount(s.get("amount"), True)
    reason = ""
    if raw.get("loyalty_abonement_type_id") or raw.get("loyalty_certificate_type_id"):
        reason = "Для сертификатов и абонементов используйте YCLIENTS."
    elif raw.get("is_chain"):
        reason = "Сетевая карточка. Измените её в YCLIENTS."
    return {
        "id": pk,
        "title": sanitized(raw["title"], 250),
        "sku": sanitized(raw.get("article"), 120),
        "barcode": sanitized(raw.get("barcode"), 128),
        "retail": amount(raw.get("cost")),
        "comment": sanitized(raw.get("comment"), 500),
        "critical_amount": amount(raw.get("critical_amount"), True),
        "desired_amount": amount(raw.get("desired_amount"), True),
        "buy": amount(raw.get("actual_cost")),
        "unit": sanitized(raw.get("unit_short_title"), 32),
        "unit_id": optional_id(raw.get("unit_id") or raw.get("sale_unit_id")),
        "service_unit": sanitized(raw.get("service_unit_short_title"), 32),
        "service_unit_id": optional_id(raw.get("service_unit_id")),
        "category_id": optional_id(raw.get("category_id")),
        "category": sanitized(raw.get("category")),
        "ratio": str(raw.get("unit_equals") or 1)[:32],
        "modified": sanitized(raw.get("last_change_date"), 48),
        "stock": stock,
        "blocked": reason,
        "marked": bool(raw.get("is_goods_mark_enabled")),
    }


def blocked(g, kind):
    if g.get("blocked"):
        return g["blocked"]
    if kind == "receipt" and g.get("marked"):
        return "Маркированный товар требует приёмки с кодами в YCLIENTS."
    if not g.get("unit_id") or not g.get("service_unit_id") or not g.get("category_id"):
        return "В карточке нет категории или единиц измерения."
    return ""


def allowed(permissions, action, warehouse=None):
    if permissions.get("storages_access") is not True:
        return False
    if action == "read":
        return (
            not warehouse
            or not permissions.get("storages_limited_access")
            or str(warehouse) in {str(i) for i in permissions.get("storages_ids", [])}
        )
    if action in (*IDENTITY, *EXTRA_FIELDS):
        field = "title" if action in IDENTITY else "comment" if action == "comment" else "critical_balance"
        return (
            permissions.get("storages_goods_update_access") is True
            and permissions.get(f"storages_goods_{field}_edit_access") is True
        )
    if action == "undo_receipt":
        return (
            bool(warehouse)
            and allowed(permissions, "read", warehouse)
            and permissions.get("storages_transactions_access") is True
            and permissions.get("storages_delete_transactions_access") is True
        )
    if action == "undo_creation":
        return (
            not permissions.get("storages_limited_access")
            and permissions.get("storages_goods_delete_access") is True
        )
    if action in ("retail", "buy"):
        prop = "selling" if action == "retail" else "cost"
        return bool(
            permissions.get("storages_goods_update_access") is True
            and permissions.get(f"storages_goods_{prop}_price_edit_access") is True
            and (action != "buy" or permissions.get("storages_goods_prime_cost_view_access") is True)
        )
    if action == "create":
        return permissions.get("storages_goods_create_access") is True
    if action == "receipt":
        if (
            permissions.get("storages_limited_access")
            and warehouse
            and str(warehouse) not in {str(i) for i in permissions.get("storages_ids", [])}
        ):
            return False
        return (
            permissions.get("storages_create_transactions_access") is True
            and permissions.get("storages_create_transactions_buy_access") is True
        )
    return False


class API:
    def __init__(self, key, user_token="", company=None, *, session=None, guard=None):
        self.headers = {"Accept": ACCEPT, "Authorization": "Bearer " + token(key)}
        if user_token:
            self.headers["Authorization"] += ", User " + token(user_token)
        self.company = positive(company) if company else None
        self.http = session or requests.Session()
        self.guard = guard

    @classmethod
    def for_connection(cls, conn, guard=None):
        if conn.state != "active":
            raise YCError("Подключение отключено. Подключите филиал снова.")
        if conn.mode == "market":
            conf = configuration()
            if str(conf["YC_APP_ID"]) != str(conn.application) or not valid_jwt(conf["YC_APP_JWT"]):
                raise YCError("Проверьте настройки приложения в маркетплейсе.")
            return cls(conf["YC_APP_JWT"], company=conn.company, guard=guard)
        val = unseal(conn.credential, f"conn:{conn.user_id}:{conn.company}")
        if conn.mode == "jwt":
            return cls(val, company=conn.company, guard=guard)
        if conn.mode != "login":
            raise YCError("Неизвестный тип подключения.")
        return cls(configuration()["YC_PARTNER"], val, conn.company, guard=guard)

    def call(self, method, path, *, params=None, body=None, write=False, auth=False, after_write=False):
        if after_write and method != "GET":
            raise ValueError("Only a verification read may finish after a stop request")
        if method != "GET" and not auth and not write:
            raise ValueError("Explicit write required")
        if not re.fullmatch(r"/[A-Za-z0-9_/]+", path):
            raise ValueError("Unexpected path")
        for attempt in range(3 if method == "GET" else 1):
            throttle()
            if self.guard:
                self.guard(after_write=after_write)
            try:
                resp = self.http.request(
                    method,
                    ORIGIN + path,
                    params=params,
                    json=body,
                    headers=self.headers,
                    timeout=(4, 22),
                    allow_redirects=False,
                )
            except requests.RequestException as exc:
                if method == "GET" and attempt < 2:
                    time.sleep(attempt + 1)
                    continue
                raise YCError(UNKNOWN if write else CONNECTION_ERROR, unknown=write) from exc
            code = resp.status_code
            if (code == 429 or 500 <= code < 600) and method == "GET" and attempt < 2:
                retry = resp.headers.get("Retry-After", "")
                time.sleep(min(10, int(retry)) if re.fullmatch(r"\d{1,4}", retry) else 2**attempt)
                continue
            if method == "DELETE" and write and code in (202, 204):
                # This is only an acknowledgement. The worker must independently verify removal.
                return None, {}
            if code not in (200, 201):
                unknown = write and code not in (400, 401, 403, 404, 409, 422, 429)
                msg = (
                    AUTH_ERROR
                    if auth and code in (400, 401, 403, 422)
                    else CODES.get(code, CONNECTION_ERROR)
                )
                if auth and code in (404, 405, 410):
                    msg = "Вход по паролю недоступен. Подключите JWT приложения или откройте интеграцию в YCLIENTS."
                raise YCError(UNKNOWN if unknown else f"{msg} (HTTP {code})", code, unknown)
            try:
                data = resp.json()
                if (
                    auth
                    and code == 201
                    and isinstance(data, dict)
                    and data.get("user_token")
                    and data.get("success") is not False
                ):
                    return {"user_token": data["user_token"]}, {}
                if not isinstance(data, dict) or data.get("success") is not True:
                    raise ValueError()
                if "data" not in data and not path.startswith("/marketplace/"):
                    raise ValueError()
                return data.get("data"), data.get("meta") or {}
            except (TypeError, ValueError) as exc:
                raise YCError(UNKNOWN if write else BAD_DATA, code, write) from exc
        raise YCError(CONNECTION_ERROR)

    def authorize(self, login, password, secret="", uuid=""):
        if not login.strip() or len(login) > 254 or not 1 <= len(password) <= 1024:
            raise UserError("Введите логин и пароль от YCLIENTS.")
        data = {"login": login.strip(), "password": password}
        if secret or uuid:
            if not re.fullmatch("[a-zA-Z0-9_-]{8,128}", uuid) or not re.fullmatch("[0-9]{4,10}", secret):
                raise UserError("Введите код подтверждения YCLIENTS.")
            data["2fa"] = {"uuid": uuid, "secret": secret}
        result, _ = self.call("POST", V1 + "auth", body=data, auth=True)
        if isinstance(result, dict):
            if result.get("user_token"):
                return {"token": token(result["user_token"])}
            if result.get("flow") == "login" and re.fullmatch(
                "[a-zA-Z0-9_-]{8,128}", str(result.get("uuid", ""))
            ):
                return {"challenge": result["uuid"]}
        raise YCError(AUTH_ERROR)

    def companies(self):
        rows, _ = self.call("GET", V1 + "companies", params={"my": 1, "count": 100})
        if not isinstance(rows, list):
            raise YCError(BAD_DATA)
        result = {
            str(positive(r.get("id"))): sanitized(r.get("title") or r.get("public_title"))
            for r in rows
            if isinstance(r, dict)
        }
        if not result:
            raise YCError("У пользователя нет доступных филиалов.")
        return result

    def company_title(self):
        company, _ = self.call("GET", V1 + f"company/{self.company}/")
        if not isinstance(company, dict) or str(company.get("id")) != str(self.company):
            raise YCError(BAD_DATA)
        return sanitized(company.get("title") or company.get("public_title")) or f"Филиал {self.company}"

    def permissions(self):
        data, _ = self.call("GET", V1 + f"user/permissions/{self.company}")
        perms = data.get("storages") if isinstance(data, dict) else None
        if not isinstance(perms, dict) or not allowed(perms, "read"):
            raise YCError("В YCLIENTS нужен доступ к разделу «Склад».")
        return {
            k: v
            for k, v in perms.items()
            if k.startswith("storages_") and (type(v) is bool or k == "storages_ids")
        }

    def page(self, n=1, size=100):
        goods, _ = self.call("GET", V1 + f"goods/{self.company}", params={"count": size, "page": n})
        if not isinstance(goods, list):
            raise YCError(BAD_DATA)
        return [item(r, self.company) for r in goods]

    def catalog(self, progress=None):
        out = {}
        n = 1
        while True:
            batch = self.page(n)
            for good in batch:
                if good["id"] in out:
                    raise YCError("Состав каталога изменился во время загрузки. Повторите сверку.")
                out[good["id"]] = good
            if len(out) > MAX_GOODS:
                raise YCError("Больше 50 000 товаров в каталоге. Обратитесь в поддержку.")
            if progress:
                progress(len(out))
            if len(batch) < 100:
                return list(out.values())
            n += 1

    def warehouses(self, perms):
        res, _ = self.call("GET", V1 + f"storages/{self.company}")
        if not isinstance(res, list):
            raise YCError(BAD_DATA)
        return [
            {"id": positive(s["id"]), "title": sanitized(s.get("title"))}
            for s in res
            if isinstance(s, dict) and s.get("id") and allowed(perms, "read", s["id"])
        ]

    def categories(self):
        rows, _ = self.call("GET", V1 + f"goods_categories/{self.company}/0")
        if not isinstance(rows, list):
            raise YCError(BAD_DATA)
        return [
            {"id": positive(c.get("id")), "title": sanitized(c.get("title"))}
            for c in rows
            if isinstance(c, dict) and c.get("id") and not c.get("is_chain")
        ]

    def read(self, pk, *, after_write=False):
        raw, _ = self.call("GET", V1 + f"goods/{self.company}/{positive(pk)}", after_write=after_write)
        if isinstance(raw, list) and len(raw) == 1:
            raw = raw[0]
        if item(raw, self.company)["id"] != pk:
            raise YCError(BAD_DATA)
        return raw

    def update_prices(self, raw, changes):
        self._save_card(raw, changes, restoring=False)

    def restore_card(self, raw, changes):
        # Only a verified server-side protocol may restore a previously empty text field.
        self._save_card(raw, changes, restoring=True)

    def _save_card(self, raw, changes, *, restoring):
        g = item(raw, self.company)
        if not changes or not set(changes) <= set(EDITABLE):
            raise YCError("Нет полей для изменения.")
        # Do not send nulls or blindly echo provider metadata. Unit IDs are unchanged.
        body = {
            k: raw[k]
            for k in (
                "title",
                "print_title",
                "article",
                "barcode",
                "category_id",
                "cost",
                "actual_cost",
                "service_unit_id",
                "unit_equals",
                "critical_amount",
                "desired_amount",
                "netto",
                "brutto",
                "comment",
                "tax_variant",
                "vat_id",
                "correction_rules",
            )
            if raw.get(k) is not None
        }
        body["sale_unit_id"] = g["unit_id"]
        for field, v in changes.items():
            target = {"retail": "cost", "buy": "actual_cost", "sku": "article"}.get(field, field)
            if field in ("retail", "buy", "critical_amount", "desired_amount"):
                body[target] = float(Decimal(v))
            elif isinstance(v, str) and (
                v.strip() or (restoring and field in ("sku", "barcode", "comment") and v == "")
            ):
                body[target] = v
            else:
                raise YCError("Пустое значение поля карточки.")
        self.call("PUT", V1 + f"goods/{self.company}/{g['id']}", body=body, write=True)

    def create(self, fields, price):
        body = {
            "category_id": positive(fields["category_id"]),
            "title": fields["title"],
            "sale_unit_id": positive(fields["unit_id"]),
            "service_unit_id": positive(fields["unit_id"]),
            "unit_equals": 1,
            "actual_cost": float(price["buy"]),
        }
        if fields.get("sku"):
            body["article"] = fields["sku"]
        if fields.get("barcode"):
            body["barcode"] = fields["barcode"]
        if price.get("retail"):
            body["cost"] = float(price["retail"])
        data, _ = self.call("POST", V1 + f"goods/{self.company}", body=body, write=True)
        if isinstance(data, list) and len(data) == 1:
            data = data[0]
        if not isinstance(data, dict) or not (pk := optional_id(data.get("good_id") or data.get("id"))):
            raise YCError(UNKNOWN, unknown=True)
        return pk

    def storage_document(self, document):
        doc, _ = self.call("GET", V1 + f"storage_operations/documents/{self.company}/{positive(document)}")
        if not isinstance(doc, dict):
            raise YCError(BAD_DATA)
        return doc

    def finances(self, document):
        rows, meta = self.call(
            "GET", V1 + f"storage_operations/documents/finance_transactions/{positive(document)}"
        )
        if (
            not isinstance(rows, list)
            or not isinstance(meta, dict)
            or str(meta.get("count", len(rows))) != str(len(rows))
        ):
            raise YCError(BAD_DATA)
        return rows

    def movements(self, since, page):
        rows, _ = self.call(
            "GET",
            V1 + f"storages/transactions/{self.company}",
            params={
                "count": 100,
                "page": positive(page),
                "changed_after": since.isoformat(timespec="seconds"),
            },
        )
        if not isinstance(rows, list) or any(not isinstance(row, dict) for row in rows):
            raise YCError(BAD_DATA)
        return rows

    def remove_receipt(self, document):
        self.call(
            "DELETE", V1 + f"storage_operations/documents/{self.company}/{positive(document)}", write=True
        )

    def remove_created_good(self, good):
        self.call("DELETE", V1 + f"goods/{self.company}/{positive(good)}", write=True)

    def transactions(self, document):
        rows, meta = self.call(
            "GET", V1 + f"storage_operations/documents/goods_transactions/{positive(document)}"
        )
        if (
            not isinstance(rows, list)
            or not isinstance(meta, dict)
            or str(meta.get("count", len(rows))) != str(len(rows))
        ):
            raise YCError(BAD_DATA)
        return rows

    def receive(self, warehouse, invoice, lines, reference):
        transactions = []
        for line in lines:
            q = Decimal(line.after["qty"])
            buy = Decimal(line.after["buy"])
            transactions.append(
                {
                    "good_id": positive(line.good),
                    "operation_unit_type": 1,
                    "amount": float(q),
                    "cost_per_unit": float(buy),
                    "discount": 0,
                    "cost": float(transaction_cost(line.after)),
                }
            )
        # The schema names the collection goods_transactions. Send one document, never a request per line.
        body = {
            "type_id": 3,
            "storage_id": positive(warehouse),
            "create_date": int(timezone.now().timestamp()),
            "comment": f"Приёмка {invoice} · Updater {reference}",
            "goods_transactions": transactions,
        }
        data, _ = self.call(
            "POST", V1 + f"storage_operations/operation/{self.company}", body=body, write=True
        )
        if not isinstance(data, dict):
            raise YCError(UNKNOWN, unknown=True)
        doc = data.get("document")
        if (
            not isinstance(doc, dict)
            or not optional_id(doc.get("id"))
            or str(doc.get("type_id")) != "3"
            or str(doc.get("storage_id")) != str(warehouse)
            or str(doc.get("company_id")) != str(self.company)
        ):
            raise YCError(UNKNOWN, unknown=True)
        return str(doc["id"]), data.get("goods_transactions") or data.get("transactions") or []
