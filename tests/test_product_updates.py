import io
from unittest.mock import Mock, patch

from openpyxl import load_workbook

from catalog import pricing
from core import printcatalog
from core.models import Run
from core.yclients import API

from .helpers import COMPANY, ROWS, Flow, book
from .test_yclients import success


class ProductChanges(Flow):
    def recalc(self, r, data):
        self.edit(r, "pricing", pricing=data)
        if r.state == "preparing":
            r = self.cycle()
        self.assertEqual(r.state, "review", r.message)
        return r

    def test_strictly_greater_final_price_after_rounding(self):
        r = self.review(raw=book([[*ROWS[0][:4], 1391, 3], [*ROWS[1][:4], 1905, 2]]))
        r = self.recalc(r, {"only_up": True, "adjust": "round", "step": 10, "direction": "near"})
        first = r.lines.first()
        self.assertEqual(first.group, "filtered")
        self.assertFalse(first.selected)
        self.assertEqual(self.status(r)["found"], 1)
        self.assertEqual(self.status(r, group="filtered")["found"], 1)
        self.edit(r, "select", 400, id=first.pk)
        self.edit(r, "link", 400, id=first.pk, good=1, buy=900, retail=1300)
        self.edit(r, "bulk", mode="include")
        self.assertEqual(r.lines.filter(selected=True).count(), 1)
        self.launch(r)
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(self.api.writes, [("update", 2, {"retail": "1910", "buy": "1400"})])

    def test_manually_lowered_row_filtered_even_if_force_selected(self):
        r = self.review()
        self.edit(r, "link", id=r.lines.first().pk, good=1, retail=980)
        r = self.recalc(r, {"only_up": True})
        self.assertEqual(r.lines.first().group, "filtered")
        r.lines.filter(good=1).update(group="matched", selected=True)
        self.launch(r, 400)
        self.assertFalse(self.api.writes)

    def test_rename_recode_and_thresholds_without_prices(self):
        header = [
            "Артикул",
            "Новый артикул",
            "Новый штрихкод",
            "Новое название",
            "Комментарий",
            "Критичный остаток",
            "Желаемый остаток",
        ]
        raw = book([["A-01", "B000", "001001001", "Крем 120 мл", "Переупаковка", 0, 15]], header)
        r = self.review(raw=raw)
        self.assertEqual(r.selection["0"]["mapping"].get("new_sku"), "1", r.selection)
        self.assertFalse(r.lines.first().selected)
        self.edit(
            r, "fields", fields=["title", "barcode", "sku", "comment", "critical_amount", "desired_amount"]
        )
        r = self.cycle()
        line = r.lines.first()
        self.assertEqual(line.group, "matched", line.note)
        self.assertEqual(
            line.after,
            {
                "sku": "B000",
                "barcode": "001001001",
                "title": "Крем 120 мл",
                "comment": "Переупаковка",
                "critical_amount": "0",
                "desired_amount": "15",
            },
        )
        self.edit(r, "link", 400, id=line.id, good=1, retail="100")
        self.launch(r)
        r = self.cycle()
        self.assertEqual(r.state, "done", r.message)
        self.assertEqual(r.lines.first().observed["sku"], "B000")
        self.assertEqual(r.lines.first().observed["retail"], "1390")
        data = self.client.get(f"/app/runs/{r.pk}/export/")
        results = list(load_workbook(io.BytesIO(data.content)).active.values)
        self.assertEqual(results[1][results[0].index("Артикул до")], "A-01")
        self.assertEqual(results[1][results[0].index("Артикул после")], "B000")

    def test_new_identifier_optional_prevents_erasing(self):
        raw = book(
            [["A-01", "", "Марка 1"], ["B-02", "A-01", "Другое"]],
            ["Артикул", "Новый артикул", "Новое название"],
        )
        r = self.review(raw=raw)
        self.edit(r, "fields", fields=["title", "sku"])
        r = self.cycle()
        self.assertEqual(r.lines.first().after, {"title": "Марка 1"})
        self.assertEqual(r.lines.last().group, "error")
        self.edit(r, "link", 400, id=r.lines.last().id, good=2, sku="A-01")
        self.edit(r, "link", 400, id=r.lines.last().id, good=2, sku="=TEST")
        self.edit(r, "link", 400, id=r.lines.last().id, good=2, sku="1.123e13")
        self.assertFalse(self.api.writes)

    def test_exact_identity_changed_during_review(self):
        r = self.review(raw=book([["A-01", "New"]], ["Артикул", "Новое название"]))
        self.edit(r, "fields", fields=["title"])
        r = self.cycle()
        self.api.raw[2]["title"] = "New"
        self.launch(r)
        self.assertEqual(self.cycle().state, "failed")
        self.assertFalse(self.api.writes)

    def test_branch_rights_or_duplicate_output_codes(self):
        r = self.review(raw=book([["A-01", "New"], ["B-02", "New"]], ["Артикул", "Новый артикул"]))
        self.edit(r, "fields", fields=["sku"])
        r = self.cycle()
        self.assertEqual(r.lines.filter(group="check").count(), 2)
        self.assertFalse(r.lines.filter(selected=True).exists())
        self.edit(r, "link", id=r.lines.first().id, sku="New", good=1)
        self.api.rights["storages_goods_update_access"] = False
        self.launch(r)
        self.assertEqual(self.cycle().state, "failed")
        self.assertFalse(self.api.writes)

    def test_attribute_only_ignores_invalid_unchecked_price(self):
        r = self.review(raw=book([["A-01", "Цвет", "текст"]], ["Артикул", "Название", "Цена продажи"]))
        self.edit(r, "fields", fields=["title"])
        r = self.cycle()
        self.assertEqual(r.lines.first().after, {"title": "Цвет"})
        self.assertTrue(r.lines.first().selected)
        self.edit(r, "fields", 400, fields=["title", "comment"])
        self.edit(r, "fields", 400, fields=["category_id"])
        self.edit(r, "fields", 400, fields=[])
        self.edit(r, "fields", 400, fields=["retail", "retail"])

    def test_adapter_allowlist_and_code_strings(self):
        mock = Mock()
        mock.request.return_value = success({})
        api = API("demo-partner-test", "demo-user-test", COMPANY, session=mock)
        api.update_prices(
            self.api.raw[1],
            {
                "sku": "001",
                "barcode": "00123",
                "title": "Новое",
                "critical_amount": "2.2",
                "comment": "Акция",
            },
        )
        payload = mock.request.call_args.kwargs["json"]
        self.assertEqual(payload["article"], "001")
        self.assertEqual(payload["barcode"], "00123")
        self.assertEqual(payload["critical_amount"], 2.2)
        self.assertEqual(payload["title"], "Новое")
        self.assertEqual(payload["cost"], 1390)
        self.assertNotIn("amount", payload)


class PriceIndex(Flow):
    def setup_snapshot(self):
        self.client.post("/api/labels/catalog/", {"branch": self.conn.id})
        with patch.object(printcatalog.API, "for_connection", return_value=self.api):
            printcatalog.work()
        self.snap = self.client.get("/api/labels/status/", {"branch": self.conn.id}).json()
        self.assertEqual(self.snap["state"], "ready")

    def submit(self, **kw):
        data = {
            "catalog": self.snap["token"],
            "branch": self.conn.id,
            "ids": [1, 2],
            "pricing": {"source": "index", "percent": "10"},
        }
        return self.client.post("/app/indexing/", {**data, **kw}, content_type="application/json")

    def test_index_only_sale_from_verified_current_catalog(self):
        self.assertContains(self.client.get("/app/indexing/"), "Индексация цен")
        self.setup_snapshot()
        for bad in ([], [1, 3], [1, 1], [True], ["2"]):
            self.assertGreaterEqual(self.submit(ids=bad).status_code, 400)
        self.assertFalse(Run.objects.exists())
        self.assertEqual(self.submit(catalog="bad").status_code, 409)
        self.assertEqual(self.submit(branch=999).status_code, 409)
        self.assertEqual(self.submit(pricing={"source": "index", "percent": "-100"}).status_code, 400)
        self.assertEqual(self.submit(retail=500).status_code, 201)
        run = self.cycle()
        self.assertEqual(run.state, "review", run.message)
        self.assertTrue(run.indexed)
        self.assertEqual(run.lines.first().after, {"retail": "1529"})
        self.assertEqual(run.lines.last().after, {"retail": "2035"})
        self.edit(run, "fields", 400, fields=["title"])
        self.edit(run, "mapping", 400, sheets={})
        self.edit(run, "link", 400, id=run.lines.first().pk, good=2, retail=2000)
        self.edit(
            run,
            "pricing",
            pricing={
                "source": "index",
                "percent": "-10",
                "adjust": "pretty",
                "step": 99,
                "direction": "near",
                "update_buy": True,
            },
        )
        run = self.cycle()
        self.assertEqual(run.lines.first().after, {"retail": "1299"})
        self.assertFalse(run.pricing["update_buy"])
        self.launch(run)
        run = self.cycle()
        self.assertEqual(run.state, "done")
        self.assertEqual(len(self.api.writes), 2)
        self.assertEqual(self.api.raw[1]["actual_cost"], 810)

    def test_reverse_whole_index_without_recalculating_the_percentage(self):
        self.setup_snapshot()
        self.assertEqual(self.submit().status_code, 201)
        run = self.cycle()
        self.launch(run)
        original = self.cycle()
        self.assertEqual(original.state, "done")
        self.post(original, "rollback", 201)
        check = self.cycle()
        self.assertEqual(self.status(check)["selected"], 2)
        self.launch(check, rollback_of=str(original.pk))
        undone = self.cycle()
        self.assertEqual(undone.state, "done", undone.message)
        self.assertEqual([self.api.raw[k]["cost"] for k in (1, 2)], ["1390", "1850"])
        self.assertEqual([self.api.raw[k]["actual_cost"] for k in (1, 2)], [810, 1200])

    def test_index_by_cost_and_stale_price(self):
        self.setup_snapshot()
        self.assertEqual(
            self.submit(ids=[1], pricing={"source": "margin", "percent": "40"}).status_code, 201
        )
        run = self.cycle()
        self.assertEqual(run.lines.first().after, {"retail": "1350"})
        self.api.raw[1]["cost"] = 1300
        self.launch(run)
        self.assertEqual(self.cycle().state, "failed")
        self.assertFalse(self.api.writes)
        self.assertEqual(pricing.sale("700", pricing.rule({"source": "index", "percent": -5})), "665")
