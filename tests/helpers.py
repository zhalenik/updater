from copy import deepcopy
from decimal import Decimal
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook

from core import jobs
from core.models import Account, Connection, Run
from core.security import seal
from core.yclients import YCError, item, transaction_cost

PERMS = {
    k: True
    for k in (
        "storages_access",
        "storages_goods_update_access",
        "storages_goods_title_edit_access",
        "storages_goods_critical_balance_edit_access",
        "storages_goods_comment_edit_access",
        "storages_transactions_access",
        "storages_delete_transactions_access",
        "storages_goods_delete_access",
        "storages_goods_selling_price_edit_access",
        "storages_goods_cost_price_edit_access",
        "storages_goods_prime_cost_view_access",
        "storages_goods_create_access",
        "storages_create_transactions_access",
        "storages_create_transactions_buy_access",
    )
}
HEADER = ["Артикул", "Штрихкод", "Наименование", "Цена закупки", "Цена продажи", "Кол-во"]
ROWS = [
    ["A-01", "4600000000001", "Шампунь увлажняющий, 250 мл", "850,50 ₽", "1 490 руб.", 3],
    ["B-02", "4600000000002", "Маска питательная, 150 мл", 1400, 1990, 2],
]
EXTRA = ["C-03", "4600000000003", "Сыворотка для волос, 30 мл", 500, 990, 1]
COMPANY = 1001
USER = "+70000000001"
ADMIN = "+70000000002"


def book(rows=None, header=HEADER, other=None):
    wb = Workbook()
    sheet = wb.active
    sheet.title = "Прайс"
    if header:
        sheet.append(header)
    for row in ROWS if rows is None else rows:
        sheet.append(row)
    if other:
        second = wb.create_sheet("Ещё")
        second.append(HEADER)
        for row in other:
            second.append(row)
    return save(wb)


def save(wb):
    stream = BytesIO()
    wb.save(stream)
    wb.close()
    return stream.getvalue()


def product(pk, row, retail, buy):
    return {
        "good_id": pk,
        "title": row[2],
        "article": row[0],
        "barcode": row[1],
        "cost": retail,
        "actual_cost": buy,
        "category": "Уход за волосами",
        "category_id": 60,
        "unit_id": 7,
        "unit_short_title": "шт",
        "service_unit_id": 7,
        "service_unit_short_title": "шт",
        "unit_equals": 1,
        "salon_id": COMPANY,
        "actual_amounts": [{"storage_id": 10, "amount": 5}, {"storage_id": 11, "amount": 4}],
        "last_change_date": "2025-03-01 11:10:00",
    }


class DemoCatalog:
    def __init__(self):
        self.rights = deepcopy(PERMS)
        self.raw = {1: product(1, ROWS[0], 1390, 810), 2: product(2, ROWS[1], 1850, 1200)}
        self.writes = []
        self.receipts = []

    def permissions(self):
        return self.rights.copy()

    def read(self, pk, *, after_write=False):
        return deepcopy(self.raw[pk])

    def catalog(self, progress=None):
        if progress:
            progress(len(self.raw))
        return [item(r, COMPANY) for r in self.raw.values()]

    def warehouses(self, perms):
        return [{"id": 10, "title": "Основной склад"}, {"id": 11, "title": "Витрина"}]

    def categories(self):
        return [{"id": 60, "title": "Уход за волосами"}]

    def update_prices(self, raw, changes):
        pk = raw["good_id"]
        self.writes.append(("update", pk, changes))
        for field, val in changes.items():
            self.raw[pk][{"retail": "cost", "buy": "actual_cost", "sku": "article"}.get(field, field)] = val

    def restore_card(self, raw, changes):
        self.update_prices(raw, changes)

    def create(self, fields, price):
        pk = max(self.raw, default=0) + 1
        self.raw[pk] = product(
            pk,
            [fields.get(f, "") for f in ("sku", "barcode", "title")],
            price.get("retail", 0),
            price["buy"],
        )
        self.writes.append(("create", pk, fields))
        return pk

    def receive(self, warehouse, invoice, lines, reference):
        doc = str(301 + len(self.receipts))
        txs = [
            dict(
                document_id=doc,
                company_id=COMPANY,
                storage_id=warehouse,
                good_id=line.good,
                amount=line.after["qty"],
                cost_per_unit=line.after["buy"],
                type_id=3,
            )
            for line in lines
        ]
        self.receipts.append((warehouse, invoice, txs, reference))
        return (doc, txs)

    def transactions(self, document):
        return self.receipts[-1][2]


class ReceiptCatalog(DemoCatalog):
    """Stateful, isolated storage API used only by the test suite."""

    def __init__(self):
        super().__init__()
        self.doc = None
        self.payments = []
        self.activity = []
        self.deletions = []
        self.deleted = set()

    def create(self, fields, price):
        pk = super().create(fields, price)
        self.raw[pk]["actual_amounts"] = [{"storage_id": 10, "amount": 0}, {"storage_id": 11, "amount": 0}]
        return pk

    def read(self, pk, *, after_write=False):
        if pk in self.deleted:
            raise YCError("Не найден", 404)
        return super().read(pk, after_write=after_write)

    def receive(self, warehouse, invoice, lines, reference):
        doc, txs = super().receive(warehouse, invoice, lines, reference)
        self.doc = {
            "id": doc,
            "company_id": COMPANY,
            "type_id": 3,
            "storage_id": warehouse,
            "comment": f"Приёмка {invoice} · Updater {reference}",
        }
        self.activity = []
        for i, (tx, line) in enumerate(zip(txs, lines, strict=True)):
            tx.update(id=i + 21, discount=0, cost=str(transaction_cost(line.after)), operation_unit_type=1)
            position = next(
                w for w in self.raw[line.good]["actual_amounts"] if w["storage_id"] == warehouse
            )
            position["amount"] = str(Decimal(str(position["amount"])) + Decimal(line.after["qty"]))
            self.activity.append(
                {
                    "id": i + 21,
                    "good": {"id": line.good},
                    "document_id": doc,
                    "create_date": timezone.now().isoformat(),
                    "last_change_date": timezone.now().isoformat(),
                }
            )
        return doc, txs

    def storage_document(self, document):
        if not self.doc or str(self.doc["id"]) != document:
            raise YCError("Не найден", 404)
        return deepcopy(self.doc)

    def transactions(self, document):
        return super().transactions(document) if self.doc else []

    def finances(self, document):
        return deepcopy(self.payments)

    def movements(self, since, page):
        return deepcopy(self.activity[(page - 1) * 100 : page * 100])

    def remove_receipt(self, document):
        assert self.doc and self.doc["id"] == document
        self.deletions.append(("doc", document))
        for t in self.transactions(document):
            position = next(
                w for w in self.raw[t["good_id"]]["actual_amounts"] if w["storage_id"] == t["storage_id"]
            )
            position["amount"] = str(Decimal(position["amount"]) - Decimal(t["amount"]))
        self.doc = None
        self.activity = []

    def remove_created_good(self, good):
        assert good > 2 and all(Decimal(str(w["amount"])) == 0 for w in self.raw[good]["actual_amounts"])
        self.deletions.append(("good", good))
        self.deleted.add(good)
        self.raw.pop(good)


def user(phone=USER, admin=False):
    u = User.objects.create_user(username=phone, is_staff=admin, is_superuser=admin)
    Account.objects.create(user=u)
    return u


def attach(u):
    branch = Connection.objects.create(
        user=u,
        company=COMPANY,
        title="Студия на Садовой",
        mode="login",
        permissions=PERMS,
        credential=seal("test-session-token", f"conn:{u.id}:{COMPANY}"),
    )
    u.account.active_connection = branch
    u.account.save()
    return branch


@override_settings(
    YC_MIN_INTERVAL=0,
    PARSER_URL="",
    YC_PARTNER="unit-test-issuer",
    ADMIN_PHONE=ADMIN,
    GATEBOT_TOKEN="test-sms-only",
    GATEBOT_URL="https://sms.example.invalid",
    CAPTCHA_KEY="site-test",
    CAPTCHA_SECRET="challenge-test",
    ADMIN_EMAIL="owner@example.invalid",
    EMAIL_HOST="smtp.example.invalid",
)
class Offline(TestCase):
    def setUp(self):
        super().setUp()
        self.network = patch(
            "requests.sessions.Session.request", side_effect=AssertionError("Unmocked network call")
        )
        self.network.start()
        self.addCleanup(self.network.stop)


class Flow(Offline):
    def setUp(self):
        super().setUp()
        self.owner = user()
        self.conn = attach(self.owner)
        self.client.force_login(self.owner)
        self.api = DemoCatalog()
        self.connector = patch("core.jobs.connector", return_value=self.api)
        self.connector.start()
        self.addCleanup(self.connector.stop)

    def cycle(self):
        r = jobs.claim()
        self.assertIsNotNone(r)
        jobs.execute(r)
        r.refresh_from_db()
        return r

    def upload(self, kind="price", raw=None, name="поставка.xlsx", **kwargs):
        return self.client.post(
            "/api/upload/",
            {
                "kind": kind,
                "branch": self.conn.id,
                "file": SimpleUploadedFile(name, book() if raw is None else raw),
                **kwargs,
            },
        )

    def review(self, kind="price", raw=None):
        response = self.upload(kind, raw=raw)
        self.assertEqual(response.status_code, 201, response.content)
        r = self.cycle()
        self.assertEqual(r.state, "review", r.message)
        return r

    def status(self, r, **query):
        response = self.client.get(f"/api/runs/{r.id}/", query)
        self.assertEqual(response.status_code, 200)
        return response.json()

    def post(self, r, path, status=200, **body):
        response = self.client.post(
            f"/api/runs/{r.id}/{path}/", {"revision": r.revision, **body}, content_type="application/json"
        )
        self.assertEqual(response.status_code, status, response.content[:300])
        r.refresh_from_db()
        return response.json()

    def edit(self, r, action, status=200, **data):
        return self.post(r, "edit", status, action=action, **data)

    def launch(self, r, status=202, **overrides):
        body = dict(confirm=True, count=r.lines.filter(selected=True).count())
        if r.kind == Run.Kind.RECEIPT:
            body.update(
                amount=self.status(r)["amount"],
                warehouse=r.warehouse,
                invoice=r.invoice,
                create=r.lines.filter(selected=True, group="new").count(),
            )
        return self.post(r, "launch", status, **{**body, **overrides})
