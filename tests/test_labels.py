import io
import json

from django.test import SimpleTestCase
from openpyxl import load_workbook
from pypdf import PdfReader

from core import labels
from core.models import Event

from .helpers import EXTRA, ROWS, Flow, book, user


class LabelFormats(SimpleTestCase):
    def test_only_price_and_physical_dimensions(self):
        values = [labels.caption(v) for v in ("1990.00", "1990", 999, "1499,5", "1", "999999999.99")]
        self.assertEqual(values[:4], ["1990р.", "1990р.", "999р.", "1499,50р."])
        doc = PdfReader(io.BytesIO(labels.pdf(values)))
        self.assertEqual(len(doc.pages), len(values))
        for page, label in zip(doc.pages, values, strict=True):
            self.assertAlmostEqual(float(page.mediabox.width) * 25.4 / 72, 30, places=4)
            self.assertAlmostEqual(float(page.mediabox.height) * 25.4 / 72, 10, places=4)
            self.assertEqual(page.extract_text().strip(), label)
        rows = list(load_workbook(io.BytesIO(labels.excel(values)), read_only=True).active.values)
        self.assertEqual(rows, [("Цена",)] + [(s,) for s in values])

    def test_only_integer_quantities(self):
        self.assertEqual(labels.copies("2.0"), 2)
        self.assertEqual(labels.copies("0"), 0)
        for q in ["2.125", "", None, "x", True, "-1", "NaN", "10000000000"]:
            self.assertIsNone(labels.copies(q))
        for price in ["=A1", "0", "-1", None, "не определена"]:
            self.assertFalse(labels.caption(price))


class LabelExport(Flow):
    def get_path(self, r):
        return f"/app/runs/{r.pk}/labels/"

    def test_post_rechecks_successful_rows_and_uses_verified_amounts_only(self):
        self.api.warehouses = lambda _: [{"id": 10, "title": "Основной"}, {"id": 11, "title": "Товары"}]
        r = self.review()
        path = self.get_path(r)
        self.assertEqual(self.client.get(path).status_code, 409)
        self.edit(r, "skip", id=r.lines.first().pk)
        self.launch(r)
        r = self.cycle()
        page = self.client.get(path)
        self.assertContains(page, "Excel для NIIMBOT")
        self.assertEqual(page.context["default"], 11)
        entries = page.context["entries"]
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["balances"]["11"], [4, "4"])
        good = r.lines.last().pk

        def post(data, ft="xlsx"):
            return self.client.post(path, {"format": ft, "counts": json.dumps(data), "price": "1"})

        response = post([[good, 4]])
        self.assertEqual(response.status_code, 200)
        rows = list(load_workbook(io.BytesIO(response.content), read_only=True).active.values)
        self.assertEqual(rows, [("Цена",)] + [("1990р.",)] * 4)
        self.assertTrue(post([[good, 2]], "pdf").content.startswith(b"%PDF-"))
        self.assertEqual(Event.objects.filter(code="labels.export").count(), 2)
        for data in (
            [[good, 1], [good, 1]],
            [[good, 5001]],
            [[good, False]],
            [[good, 2.1]],
            [[good, -1]],
            [[r.lines.first().pk, 1]],
            [],
            [[good, 1, "1р."]],
        ):
            self.assertEqual(post(data).status_code, 400)
        self.client.force_login(user("+70000000077"))
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(post([[good, 2]]).status_code, 404)

    def test_receipt_uses_accepted_quantity_and_actual_card_price(self):
        r = self.review("receipt", book([ROWS[0], EXTRA]))
        self.edit(r, "warehouse", warehouse=11, invoice="test-07")
        self.edit(
            r,
            "new",
            id=r.lines.last().pk,
            category=60,
            unit=7,
            qty=7,
            buy=500,
            retail=999,
            title=EXTRA[2],
            sku=EXTRA[0],
        )
        self.launch(r)
        r = self.cycle()
        self.assertEqual(r.state, "done", r.message)
        entries = self.client.get(self.get_path(r)).context["entries"]
        self.assertEqual([(x["count"], x["label"]) for x in entries], [(3, "1390р."), (7, "999р.")])
