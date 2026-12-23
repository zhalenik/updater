from copy import deepcopy
from io import BytesIO
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from openpyxl import Workbook

from core import jobs
from core.models import Account, Connection, Run
from core.security import seal
from core.yclients import item

PERMS = {
    k: True
    for k in (
        "storages_access",
        "storages_goods_update_access",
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

    def read(self, pk):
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
