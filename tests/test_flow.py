from datetime import timedelta
from io import BytesIO
from unittest.mock import patch

from django.test import Client
from django.utils import timezone
from openpyxl import load_workbook

from core import jobs
from core.models import Draft, Event, Run
from core.security import UserError, unseal
from core.yclients import YCError

from .helpers import ADMIN, EXTRA, ROWS, Flow, book, user


class Prices(Flow):
    def test_import_confirmation_and_report(self):
        r = self.review()
        self.assertEqual(self.api.writes, [])
        self.assertNotIn("Шампунь".encode(), r.draft.workbook)
        with self.assertRaises(UserError):
            unseal(r.draft.workbook, "another")
        data = self.status(r)
        self.assertFalse(data["needs_mapping"])
        self.assertEqual(data["selected"], 2)
        self.assertEqual(data["rows"][0]["method"], "barcode")
        self.launch(r, 400, confirm=False)
        self.launch(r, 409, count=1)
        self.assertFalse(self.api.writes)
        self.launch(r)
        self.assertEqual(r.state, "queued")
        self.assertFalse(Draft.objects.exists())
        self.launch(r, 409)
        leased = jobs.claim()
        self.assertIsNone(jobs.claim())
        self.assertEqual(self.status(r, light=1)["state"], "running")
        jobs.execute(leased)
        r.refresh_from_db()
        self.assertEqual((r.state, r.succeeded, r.progress), ("done", 2, 100))
        self.assertEqual(len(self.api.writes), 2)
        self.assertEqual(self.api.raw[1]["cost"], "1490")
        self.assertEqual(self.api.raw[1]["actual_cost"], "850.5")
        data = self.status(r, group="ok")
        self.assertEqual(data["found"], 2)
        self.assertEqual(data["rows"][0]["before"]["buy"], "810")
        self.assertEqual(data["rows"][0]["observed"]["buy"], "850.5")
        self.assertEqual(len(self.status(r, light=1)["recent"]), 2)
        export = self.client.get(f"/app/runs/{r.id}/export/")
        self.assertEqual(export.status_code, 200)
        report = load_workbook(BytesIO(export.content))
        self.assertEqual(report.active["H2"].value, "1490")
        self.assertEqual(report.active.max_row, 3)
        report.close()
        self.assertTrue(Event.objects.filter(code="run.done", user=self.owner).exists())
        self.assertContains(
            self.client.get("/app/history/", {"status": "done", "q": str(r.pk)[:8]}), r.filename
        )

    def test_owner_isolation_and_csrf(self):
        r = self.review()
        self.assertEqual(Client(enforce_csrf_checks=True).post("/api/upload/").status_code, 403)
        self.client.logout()
        self.assertEqual(self.client.get(f"/api/runs/{r.id}/").status_code, 401)
        self.client.force_login(user(ADMIN))
        for path in (
            f"/api/runs/{r.pk}/",
            f"/api/runs/{r.pk}/search/",
            f"/app/runs/{r.pk}/",
            f"/app/runs/{r.pk}/export/",
        ):
            self.assertEqual(self.client.get(path).status_code, 404)
        for action in ("cancel", "edit", "launch"):
            self.post(r, action, 404, confirm=True)
        self.assertNotContains(self.client.get("/app/history/"), r.filename)

    def test_not_eligible_ambiguous_and_duplicates(self):
        r = self.review(
            raw=book(
                [
                    *ROWS,
                    ROWS[0],
                    ["A-01", ROWS[1][1], "Конфликт", 300, 400],
                    ["", "", ROWS[0][2], 700, 1450],
                    EXTRA,
                    ["B-02", "", "", 0, "текст"],
                ]
            )
        )
        d = self.status(r)
        self.assertEqual(d["selected"], 0)
        self.assertEqual(d["stats"]["missing"]["count"], 1)
        self.assertEqual(d["stats"]["error"]["count"], 1)
        self.assertTrue(d["rows"][3]["candidates"])
        self.assertEqual(d["rows"][3]["method"], "conflict")
        self.assertEqual(d["rows"][4]["method"], "title")
        self.launch(r, 400)
        a, b = r.lines.all()[:2]
        self.edit(r, "select", 400, id=a.id)
        self.edit(r, "link", 400, id=a.id, good=999, retail="1400")
        self.edit(r, "link", id=a.id, good=1, retail="1400")
        self.edit(r, "link", 400, id=b.id, good=1, retail="1440")
        self.edit(r, "link", 400, id=b.id, good=2, retail="-1")
        self.edit(r, "link", id=b.id, good=2, retail="1 100 ₽")
        self.edit(r, "skip", id=b.id)
        self.launch(r)
        done = self.cycle()
        self.assertEqual(done.succeeded, 1)
        self.assertEqual(done.lines.filter(state="skipped").count(), 6)

    def test_stale_revision_filter_cancel_releases_draft(self):
        r = self.review()
        rev = r.revision
        self.edit(r, "bulk", mode="exclude", group="matched", q="A-01")
        self.assertEqual(self.status(r)["selected"], 1)
        self.edit(r, "bulk", 409, mode="include", revision=rev)
        self.edit(r, "bulk", mode="include", q="A-01")
        self.assertEqual(self.status(r)["selected"], 2)
        result = self.client.get(f"/api/runs/{r.pk}/search/", {"q": "Маска"})
        self.assertEqual(result.json()["rows"][0]["id"], 2)
        self.post(r, "cancel")
        self.assertFalse(Draft.objects.exists())
        self.assertFalse(r.lines.exists())
        self.assertEqual(r.state, "cancelled")
        self.launch(r, 409)

    def test_multi_sheet_explicit_and_unlabelled(self):
        r = self.review(raw=book(header=None))
        self.assertTrue(self.status(r)["needs_mapping"])
        self.launch(r, 400)
        self.edit(r, "mapping", 400, sheets={"0": {"header": 0, "mapping": {"sku": "1", "buy": "1"}}})
        self.edit(r, "mapping", sheets={"0": {"header": 0, "mapping": {"sku": "0", "buy": "3"}}})
        r = self.cycle()
        self.assertFalse(self.status(r)["needs_mapping"])
        self.assertEqual(r.lines.first().after, {"buy": "850.5"})
        second = self.review(raw=book([ROWS[0]], other=[ROWS[1]]))
        self.assertEqual(len(second.selection), 1)
        self.edit(
            second,
            "mapping",
            sheets={k: {"header": 1, "mapping": {"barcode": "1", "retail": "4"}} for k in ("0", "1")},
        )
        second = self.cycle()
        self.assertEqual(second.total, 2)
        self.assertEqual(second.lines.last().sheet, "Ещё")

    def test_partial_when_stale_then_repeat_is_noop(self):
        r = self.review()
        self.api.raw[2]["cost"] = 2000
        self.launch(r)
        result = self.cycle()
        self.assertEqual((result.state, result.succeeded, result.failed), ("partial", 1, 1))
        self.assertEqual(self.api.raw[2]["cost"], 2000)
        self.assertEqual(self.review().lines.first().group, "same")

    def test_expiry_and_crash_do_not_retry_writes(self):
        r = self.review()
        Run.objects.filter(pk=r.id).update(expires=timezone.now() - timedelta(seconds=5))
        jobs.clean()
        self.assertEqual(self.status(r)["state"], "expired")
        self.assertFalse(Draft.objects.exists())
        r = self.review()
        self.launch(r)
        r = jobs.claim()
        Run.objects.filter(pk=r.id).update(updated=timezone.now() - timedelta(minutes=10))
        r.lines.filter(seq=1).update(state="inflight")
        jobs.clean()
        self.assertEqual(self.status(r)["state"], "uncertain")
        self.assertIsNone(jobs.claim())
        self.assertFalse(self.api.writes)

    def test_timeout_remains_unknown_and_stops_next_product(self):
        r = self.review()
        self.launch(r)
        with patch.object(self.api, "update_prices", side_effect=YCError("unknown", unknown=True)) as put:
            result = self.cycle()
        self.assertEqual(put.call_count, 1)
        self.assertEqual(result.state, "uncertain")
        self.assertEqual(list(result.lines.values_list("state", flat=True)), ["unknown", "skipped"])

    def test_concurrent_queue_and_rights_revoked(self):
        r, other = self.review(), self.review()
        self.launch(r)
        self.launch(other, 409)
        self.assertTrue(Draft.objects.filter(run=other).exists())
        self.api.rights["storages_goods_update_access"] = False
        self.assertEqual(self.cycle().state, "failed")
        self.assertFalse(self.api.writes)
        self.conn.generation += 1
        self.conn.save()
        self.launch(other, 409)

    def test_corruption_filename_mismatch_size_and_injection(self):
        self.assertEqual(self.upload(raw=b"fake", name="test.xlsm").status_code, 400)
        self.assertEqual(self.upload(raw=b"not a workbook").status_code, 422)
        self.assertEqual(self.upload(raw=book(), name="fake.xls").status_code, 422)
        self.assertEqual(
            self.client.post(
                "/api/upload/",
                data=b"x",
                content_type="application/octet-stream",
                CONTENT_LENGTH="15000000",
            ).status_code,
            413,
        )
        self.assertFalse(Draft.objects.exists())
        self.api.raw[1]["title"] = "=SUM(10,20)"
        r = self.review(raw=book([[ROWS[0][0], "", "", 820, 1500]]))
        self.launch(r)
        done = self.cycle()
        self.assertEqual(done.state, "done")
        report = load_workbook(BytesIO(self.client.get(f"/app/runs/{r.id}/export/").content))
        self.assertEqual(report.active["C2"].data_type, "s")
        self.assertEqual(report.active["C2"].value, "=SUM(10,20)")
        report.close()


class Receipts(Flow):
    def receipt(self, invoice="УТ-005", rows=None):
        r = self.review("receipt", book(rows))
        self.edit(r, "warehouse", warehouse=11, invoice=invoice)
        return r

    def test_warehouse_new_and_linked_single_document(self):
        r = self.review("receipt", book([ROWS[0], EXTRA]))
        self.launch(r, 400)
        self.edit(r, "warehouse", 400, warehouse=99, invoice="xxx")
        self.edit(r, "warehouse", warehouse=10, invoice="УПД-2025/6")
        self.assertEqual(r.lines.first().before["qty"], "5")
        line = r.lines.last()
        self.assertEqual(line.group, "missing")
        data = {
            "category": 60,
            "unit": 7,
            "title": EXTRA[2],
            "sku": EXTRA[0],
            "barcode": EXTRA[1],
            "buy": "500",
            "retail": "990",
            "qty": "1,5",
        }
        self.edit(r, "new", 400, id=line.id, **{**data, "unit": 8})
        self.edit(r, "new", 400, id=line.id, **{**data, "sku": "A-01"})
        self.edit(r, "new", id=line.id, **data)
        self.assertEqual(self.status(r)["amount"], "3301.50")
        self.launch(r, 409, amount="999.00")
        self.launch(r, 409, warehouse=11)
        self.launch(r, 400, create=0)
        self.assertFalse(self.api.writes or self.api.receipts)
        self.launch(r)
        result = self.cycle()
        self.assertEqual(result.state, "done", result.message)
        self.assertEqual(result.succeeded, 2)
        self.assertEqual(result.document, "301")
        self.assertEqual(len(self.api.receipts), 1)
        self.assertEqual(len(self.api.writes), 1)
        self.assertEqual(len(self.api.receipts[0][2]), 2)
        self.assertEqual(result.lines.first().observed["balance"], "8")
        self.assertEqual(result.lines.last().observed["received"], "1.5")
        self.assertTrue(result.lines.last().created_good)

    def test_duplicate_invoices_and_ambiguous_response(self):
        r = self.receipt()
        self.launch(r)
        with (
            patch.object(self.api, "receive", return_value=("900", [])) as send,
            patch.object(self.api, "transactions", return_value=[]),
        ):
            done = self.cycle()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(done.state, "uncertain")
        self.assertEqual(done.document, "900")
        self.launch(self.receipt(rows=[ROWS[0]]), 409)
        self.assertFalse(self.api.receipts)

    def test_check_all_before_first_request(self):
        r = self.receipt()
        self.launch(r)
        self.api.raw[2]["article"] = "unknown"
        result = self.cycle()
        self.assertEqual(result.state, "failed")
        self.assertFalse(self.api.receipts or self.api.writes)

    def test_no_marked_products_or_cross_warehouse(self):
        self.api.raw[1]["is_goods_mark_enabled"] = True
        r = self.receipt()
        self.assertEqual(r.lines.first().group, "error")
        self.launch(r)
        self.api.rights.update(storages_limited_access=True, storages_ids=[10])
        self.assertEqual(self.cycle().state, "failed")
        self.assertFalse(self.api.receipts)
