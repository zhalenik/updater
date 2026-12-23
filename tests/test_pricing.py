from django.test import SimpleTestCase

from catalog import pricing

from .helpers import ROWS, Flow, book


class Rules(SimpleTestCase):
    def test_rounding_and_endings(self):
        for step in (1, 10, 100, 1000):
            for direction in ("near", "up"):
                p = pricing.rule(dict(adjust="round", step=step, direction=direction))
                self.assertEqual(pricing.sale(str(step * 2), p), str(step * 2))
                self.assertEqual(pricing.sale(str(step * 2.5), p), str(step * 3))
                self.assertEqual(
                    pricing.sale(str(step * 2.1), p), str(step * (2 if direction == "near" else 3))
                )
                self.assertEqual(pricing.sale("0.01", p), str(step))
        for end in (99, 999):
            step = end + 1
            near = pricing.rule(dict(adjust="pretty", step=end, direction="near"))
            up = {**near, "direction": "up"}
            self.assertEqual(pricing.sale(str(end), up), str(end))
            self.assertEqual(pricing.sale(str(end + 1), up), str(end + step))
            self.assertEqual(pricing.sale(str(end + 1), near), str(end))
            self.assertEqual(pricing.sale(str(end + step // 2), near), str(end + step))
            self.assertEqual(pricing.sale("0.01", near), str(end))

    def test_percentages_and_one_round(self):
        def calculate(source, percent, base="1000", **kw):
            return pricing.sale(base, pricing.rule(dict(source=source, percent=percent, **kw)))

        self.assertEqual(calculate("margin", "20"), "1250")
        self.assertEqual(calculate("markup", "20"), "1200")
        self.assertEqual(calculate("markup", "12,50"), "1125")
        self.assertEqual(
            calculate("markup", "70", "2180", adjust="round", step=10, direction="near"), "3710"
        )
        self.assertEqual(
            calculate("margin", "30", "850.5", adjust="pretty", step=99, direction="up"), "1299"
        )
        self.assertEqual(
            calculate("markup", "0.1", "10.49", adjust="round", step=1, direction="near"), "11"
        )
        self.assertEqual(
            calculate("markup", "0.05", "10.49", adjust="round", step=1, direction="near"), "10"
        )
        for raw in (True, "1e2", "-10", "100", "1000", "Infinity", "", {}, "NaN"):
            with self.assertRaises(ValueError):
                calculate("margin", raw)
        with self.assertRaises(ValueError):
            calculate("markup", "10000", "999999999.99")
        for data in (
            None,
            {"adjust": "fake"},
            {"source": "other"},
            {"update_buy": "false"},
            {"step": 100, "adjust": "pretty", "direction": "up"},
            {"adjust": "round", "step": True, "direction": "near"},
        ):
            with self.assertRaises(ValueError):
                pricing.rule(data)


class PriceReview(Flow):
    def test_plan_and_verified_update(self):
        r = self.review()
        rule = dict(
            source="markup", percent="70", adjust="round", step=10, direction="near", update_buy=False
        )
        example = self.edit(r, "sample", pricing=rule)
        self.assertEqual((example["from"], example["to"]), ("850.5", "1450"))
        self.assertFalse(r.pricing)
        self.edit(r, "pricing", pricing=rule)
        r = self.cycle()
        self.assertEqual(r.state, "review", r.message)
        self.assertEqual(r.lines.first().after, {"retail": "1450"})
        self.assertEqual(self.api.writes, [])
        self.edit(r, "pricing", pricing=dict(source="margin", percent=30, update_buy=False))
        r = self.cycle()
        self.assertEqual(r.lines.first().after, {"retail": "1215"})
        self.launch(r)
        r = self.cycle()
        self.assertEqual(r.state, "done", r.message)
        self.assertEqual(r.lines.first().observed["buy"], "810")
        self.assertEqual(r.lines.first().observed["stock"]["10"], "5")
        self.assertEqual(r.lines.first().observed["retail"], "1215")
        self.assertEqual(r.pricing["source"], "margin")
        self.assertTrue(self.status(r)["labels"])

    def test_keep_manual_changes_and_ignored_rows(self):
        r = self.review()
        self.edit(r, "skip", id=r.lines.first().pk)
        self.edit(r, "link", id=r.lines.last().pk, good=2, retail="1849")
        self.edit(r, "pricing", pricing=dict(adjust="pretty", step=99, direction="near"))
        r = self.cycle()
        self.assertFalse(r.lines.first().selected)
        self.assertEqual(r.lines.first().after["retail"], "1499")
        self.assertTrue(r.lines.last().selected)
        self.assertEqual(r.lines.last().after, {"retail": "1849"})
        self.assertEqual(r.lines.last().method, "manual")
        self.edit(r, "bulk", mode="exclude")
        self.edit(r, "pricing", pricing={})
        r = self.cycle()
        self.assertFalse(r.lines.filter(selected=True).exists())
        self.assertEqual(r.lines.first().after["retail"], "1490")

    def test_invalid_missing_prices_and_bounds(self):
        r = self.review(raw=book([[*ROWS[0][:3], 1000, "битое"], [*ROWS[1][:3], "", 1000]]))
        self.edit(r, "pricing", 400, pricing={"source": "margin", "percent": "100"})
        self.edit(r, "pricing", pricing=dict(source="margin", percent="25"))
        r = self.cycle()
        self.assertEqual(r.lines.first().after["retail"], "1333.33")
        self.assertEqual(r.lines.last().group, "error")
        self.assertFalse(r.lines.last().selected)
        self.edit(r, "mapping", 400, sheets={"0": {"header": 1, "mapping": {"sku": "0", "retail": "4"}}})
        self.assertEqual(r.state, "review")
        self.assertEqual(self.api.writes, [])
