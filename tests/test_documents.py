from io import BytesIO
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from pypdf import PdfReader, PdfWriter
from reportlab.pdfgen.canvas import Canvas

from catalog.books import parse
from catalog.limits import InvalidWorkbook
from core import ai_extract, deepseek, jobs
from core.models import AIConfig, Draft, TokenEntry
from core.yclients import YCError

from .helpers import ADMIN, ROWS, Flow, book, user


def sample_pdf(count=1):
    stream = BytesIO()
    doc = Canvas(stream, pagesize=(345, 510))
    for page in range(count):
        doc.drawString(10, 490, f"Invoice {page + 1}")
        doc.drawString(10, 470, "A-01 Hair 250 ml 3 850.50 2551.50")
        doc.drawString(10, 454, "B-02 Mask 150 ml 2 1400.00 2800.00")
        doc.showPage()
    doc.save()
    return stream.getvalue()


def answer(who, kind, system, data, **kwargs):
    if kind == "extract":
        return {"groups": [[2, 3, 0, 1, 2, 3, 4, 5 if data["mode"] == "receipt" else -1]], "uncertain": []}
    if kind == "pdf":
        return {
            "rows": [
                ["A-01", "", "Hair 250 ml", "850.50", "", "3", "2551.50"],
                ["B-02", "", "Mask 150 ml", "1400", "", "2", "2800"],
            ]
        }
    if kind == "match":
        return {"links": [[v[0], 1] for v in data]}
    raise AssertionError("Unexpected call")


class PDFTest(SimpleTestCase):
    def test_isolated_pages_as_jpeg(self):
        data = parse(sample_pdf(2), "pdf")
        self.assertEqual(len(data["pages"]), 2)
        self.assertTrue(data["pages"][0].startswith("/9j/"))
        self.assertIn("A-01", data["texts"][1])

    def test_wrong_type_overflow_and_damaged(self):
        for raw in [book(), b"not pdf", sample_pdf() + b"zip", sample_pdf(11), sample_pdf()[:-100]]:
            with self.assertRaises(InvalidWorkbook):
                parse(raw, "pdf")

    def test_actions_attachments_and_protection(self):
        for mode in ("encrypt", "add_attachment", "add_js"):
            target = BytesIO()
            reader = PdfReader(BytesIO(sample_pdf()))
            w = PdfWriter(clone_from=reader)
            if mode == "add_attachment":
                w.add_attachment("example.txt", b"example")
            elif mode == "add_js":
                from pypdf.actions import JavaScript

                w.add_open_action(JavaScript("void(0)"))
            else:
                w.encrypt("test")
            w.write(target)
            with self.assertRaises(InvalidWorkbook):
                parse(target.getvalue(), "pdf")


@override_settings(AI_ENABLED=True)
class Documents(Flow):
    def setUp(self):
        super().setUp()
        self.owner.account.tokens = 10
        self.owner.account.save()
        self.cfg = AIConfig.objects.create(pk=1, documents=True)
        p = patch("core.deepseek.invoke", side_effect=answer)
        self.invoke = p.start()
        self.addCleanup(p.stop)

    def ai(self, kind="price", raw=None, name="doc.xlsx"):
        response = self.upload(kind, raw=raw, name=name, ai_mode="1", ai_consent="1")
        self.assertEqual(response.status_code, 201, response.content)
        r = self.cycle()
        self.assertEqual(r.state, "review", r.message)
        return r

    def balance(self, available, held=0):
        self.owner.account.refresh_from_db()
        self.assertEqual(
            (self.owner.account.available_tokens, self.owner.account.held_tokens), (available, held)
        )

    def test_requires_opt_in_and_balance(self):
        self.assertEqual(self.upload(ai_mode="1").status_code, 400)
        self.assertEqual(self.upload(raw=sample_pdf(), name="scan.pdf").status_code, 400)
        self.cfg.documents = False
        self.cfg.save()
        self.assertEqual(self.upload(ai_mode="1", ai_consent="1").status_code, 400)
        self.cfg.documents = True
        self.cfg.save()
        self.owner.account.tokens = 0
        self.owner.account.save()
        self.assertEqual(self.upload(ai_mode="1", ai_consent="1").status_code, 400)
        self.review()
        self.invoke.assert_not_called()

    def test_only_real_cells_and_shortlisted_ids(self):
        r = self.ai()
        self.assertEqual(r.ai_status, "ready")
        self.assertEqual(self.invoke.call_count, 2)
        row = r.lines.first()
        self.assertEqual(row.row, 2)
        self.assertEqual(row.source["retail"], ROWS[0][4])
        self.assertEqual(row.after["buy"], "850.5")
        self.assertTrue(row.ai_used and row.selected)
        self.assertEqual(row.good, 1)
        match = self.invoke.call_args_list[1].args[3]
        self.assertEqual(len(match[0][2][0]), 3)
        self.assertNotIn(self.conn.title, str(match))
        self.assertNotIn(self.owner.username, str(match))
        self.assertNotIn("1390", str(match))
        self.assertEqual(self.status(r)["charge"], 2)
        self.assertEqual(self.status(r)["available"], 10)
        self.balance(10)
        self.edit(r, "pricing", pricing={"source": "markup", "percent": "25", "update_buy": False})
        r = self.cycle()
        self.assertEqual(self.invoke.call_count, 2)
        self.assertEqual(r.lines.first().after, {"retail": "1063.13"})
        self.balance(10)

    def test_mixed_sections_and_original_not_replaced(self):
        raw = book(
            [
                ROWS[0],
                ["Ещё раздел"],
                ["Наименование", "РРЦ", "Опт", "Артикул"],
                [ROWS[1][2], 1990, 1400, "B-02"],
            ]
        )
        self.invoke.side_effect = [
            {"groups": [[2, 2, 0, 1, 2, 3, 4, -1], [5, 5, 3, -1, 0, 2, 1, -1]]},
            {"links": [[1, 1], [2, 1]]},
        ]
        r = self.ai(raw=raw)
        self.assertEqual([x.row for x in r.lines.all()], [2, 5])
        self.assertEqual(r.lines.last().after, {"buy": "1400", "retail": "1990"})
        original = self.client.get(f"/api/runs/{r.pk}/source/").json()
        cleaned = self.client.get(
            f"/api/runs/{r.pk}/source/", {"clean": "1", "sort": "3", "direction": "desc"}
        ).json()
        self.assertEqual(original["rows"][-1][1]["3"], "B-02")
        self.assertEqual(cleaned["rows"][0][1]["0"], "B-02")
        self.assertEqual(cleaned["headings"][0], "Артикул")
        self.assertEqual(cleaned["links"]["5"]["0"], 3)
        self.assertEqual(original["links"]["5"]["3"], 0)
        self.assertEqual(cleaned["links"]["5"]["3"], 2)
        self.assertEqual(original["links"]["5"]["2"], 3)
        self.assertEqual(cleaned["links"]["2"]["3"], 3)
        self.assertEqual(r.lines.filter(selected=True).count(), 2)
        download = self.client.get(f"/app/runs/{r.pk}/clean/")
        self.assertContains(download, "Маска")
        self.assertNotContains(download, "Ещё раздел")
        self.edit(r, "regular")
        r = self.cycle()
        self.assertEqual(r.ai_status, "regular")
        self.assertFalse(r.lines.filter(ai_used=True).exists())
        self.assertEqual(self.invoke.call_count, 2)

    def test_header_conflict_requires_row_check_even_with_plausible_prices(self):
        # Both numbers are in range and the new price is above cost so ordinary range checks cannot catch it.
        raw = book([["A-01", ROWS[0][1], ROWS[0][2], 1200, 1150, 3], ROWS[1]])
        self.invoke.side_effect = [
            {"groups": [[2, 2, 0, 1, 2, 4, 3, -1], [3, 3, 0, 1, 2, 3, 4, -1]]},
            {"links": [[1, 1], [2, 1]]},
        ]
        r = self.ai(raw=raw)
        first = r.lines.first()
        self.assertEqual(first.group, "check", first.note)
        self.assertIn("заголовку", first.note)
        self.assertIn("E2", first.note)
        self.assertIn("D2", first.note)
        self.assertFalse(first.selected)
        self.assertTrue(r.lines.last().selected)
        self.assertEqual(self.status(r)["charge"], 1)

    def test_no_ai_link_on_remapped_identity(self):
        self.invoke.side_effect = [{"groups": [[2, 3, 0, 1, 2, 3, 4, -1]]}, {"links": [[1, 0], [2, 1]]}]
        r = self.ai()
        self.assertEqual(r.lines.first().group, "check")
        self.edit(
            r, "mapping", sheets={"0": {"header": 0, "mapping": {"sku": "0", "buy": "3", "retail": "4"}}}
        )
        r = self.cycle()
        self.assertEqual(r.lines.first().group, "matched")
        self.assertEqual(self.invoke.call_count, 2)

    def test_omissions_not_hidden_or_billed(self):
        self.invoke.side_effect = [{"groups": [[2, 2, 0, 1, 2, 3, 4, -1]]}, {"links": [[1, 1]]}]
        r = self.ai()
        self.assertEqual(r.lines.count(), 2)
        self.assertFalse(r.lines.last().ai_used)
        self.assertEqual(r.lines.last().group, "check")
        self.edit(r, "link", id=r.lines.last().id, good=2, retail="1990", buy="1400")
        self.assertEqual(self.status(r)["charge"], 1)
        self.launch(r, verified=True, charge=1)
        r = self.cycle()
        self.assertEqual((r.ai_charged, r.succeeded), (1, 2))
        self.balance(9)

    def test_invalid_layout_falls_back_without_spending(self):
        for groups in (
            [[2, 3, 0, 1, 2, 9, 4, -1]],
            [[2, 4, 0, 1, 2, 3, 4, -1]],
            [[2, 3, 0, 1, 2, 3, 3, -1]],
        ):
            self.invoke.side_effect = [{"groups": groups}]
            r = self.ai()
            self.assertEqual(r.ai_status, "fallback")
            self.assertFalse(r.lines.filter(ai_used=True).exists())
            self.balance(10)
            self.post(r, "cancel")

    def test_invalid_target_keeps_local_match_free(self):
        self.invoke.side_effect = [{"groups": [[2, 3, 0, 1, 2, 3, 4, -1]]}, {"links": [[1, 1], [2, 9000]]}]
        r = self.ai()
        self.assertEqual(r.ai_status, "local")
        self.assertEqual(self.status(r)["charge"], 0)
        self.assertEqual(r.lines.last().good, 2)
        self.assertFalse(r.lines.filter(ai_used=True).exists())

    def test_long_sheet_is_local(self):
        small = [["A-01", 1]] * (ai_extract.MAX_ROWS + 1)
        r = self.ai(raw=book(small, ["Артикул", "РРЦ"]))
        self.assertEqual(r.ai_status, "fallback")
        self.invoke.assert_not_called()

    def test_scrubbing(self):
        row = {
            "0": "user@example.com",
            "1": "https://example.com",
            "2": "+7 (900) 444-55-66",
            "3": "4600000000001",
        }
        clean = ai_extract.sanitized(row)
        for k in ("0", "1", "2"):
            self.assertNotIn(row[k], clean[k])
        self.assertEqual(clean["3"], row["3"])
        self.assertEqual(ai_extract.sanitized({"0": "ИНН 1112223334"}), {})

    def test_ai_cannot_auto_accept_a_fuzzy_match(self):
        raw = book([["", None, "Шампунь увлажняющий 250 мл", 810, 1540], ROWS[1]])
        r = self.ai(raw=raw)
        first = r.lines.first()
        self.assertEqual(first.method, "ai")
        self.assertEqual(first.group, "check")
        self.assertFalse(first.selected)
        self.assertEqual(first.good, 1)

    def test_ai_does_not_clear_conflicts(self):
        r = self.ai(raw=book([["B-02", ROWS[0][1], ROWS[0][2], 810, 1540], ROWS[1]]))
        self.assertEqual(r.lines.first().method, "conflict")
        self.assertEqual(r.lines.first().group, "check")
        self.assertFalse(r.lines.first().selected)
        self.assertIsNone(r.lines.first().good)

    def test_pdf_receipt_and_source_after_completion(self):
        r = self.ai("receipt", sample_pdf(), "счёт.pdf")
        self.assertEqual(r.ai_status, "ready")
        self.assertEqual(r.lines.first().after, {"qty": "3", "buy": "850.5"})
        self.assertEqual(self.invoke.call_args_list[0].args[1], "pdf")
        self.assertTrue(self.invoke.call_args_list[0].kwargs["image"].startswith("/9j/"))
        url = f"/api/runs/{r.pk}/source/"
        self.assertTrue(self.client.get(url).json()["pdf"])
        self.assertTrue(self.client.get(url, {"image": "1"}).content.startswith(b"\xff\xd8"))
        self.assertEqual(len(self.client.get(url, {"sample": "1"}).json()["rows"]), 2)
        self.edit(r, "warehouse", warehouse=10, invoice="42")
        self.launch(r, verified=True, charge=2)
        self.balance(8, 2)
        r = self.cycle()
        self.assertEqual(r.state, "done", r.message)
        self.balance(8)
        self.assertEqual(r.ai_charged, 2)
        self.assertTrue(self.client.get(url).json()["pdf"])
        self.assertEqual(self.client.get(f"/app/runs/{r.pk}/clean/").status_code, 404)
        self.assertFalse(Draft.objects.filter(run=r).exists())

    def test_pdf_neighbor_price_cannot_be_confirmed_elsewhere_on_page(self):
        # Exact SKU match, but amount and prices all come from another product.
        self.invoke.side_effect = [
            {"rows": [["A-01", "", "Hair 250 ml", "1400", "", "2", "2800"]]},
            {"links": [[1, 1]]},
        ]
        r = self.ai("receipt", sample_pdf(), "mixed.pdf")
        line = r.lines.get()
        self.assertEqual(line.group, "check", line.note)
        self.assertIn("строке этого товара", line.note)
        self.assertFalse(line.selected)
        self.assertEqual(self.status(r)["charge"], 0)

    def test_pdf_guess_not_in_document_needs_check(self):
        self.invoke.side_effect = [
            {"rows": [["A-01", "", "Hair", "851", "", "3", "2551.50"]]},
            {"links": [[1, 1]]},
        ]
        r = self.ai("receipt", sample_pdf(), "check.pdf")
        line = r.lines.get()
        self.assertEqual(line.group, "check")
        self.assertFalse(line.selected)
        self.assertIn("сумм", line.note)

    def test_ai_timeout_fallback_only_for_excel(self):
        self.invoke.side_effect = deepseek.AIError("network")
        r = self.ai()
        self.assertEqual(r.ai_status, "fallback")
        self.assertEqual(r.lines.count(), 2)
        self.assertEqual(
            self.upload("receipt", sample_pdf(), "scan.pdf", ai_mode="1", ai_consent="1").status_code, 201
        )
        failed = self.cycle()
        self.assertEqual(failed.state, "failed")
        self.assertIn("Токены не списаны", failed.message)
        self.balance(10)

    def test_tokens_held_for_selection_then_cancelled(self):
        r = self.ai()
        self.launch(r, status=400, charge=2)
        self.launch(r, status=409, verified=True, charge=1)
        self.balance(10)
        self.edit(r, "skip", id=r.lines.first().id)
        self.launch(r, verified=True, charge=1)
        self.balance(9, 1)
        self.post(r, "cancel")
        self.balance(10)
        self.assertFalse(TokenEntry.objects.exists())

    def test_tokens_atomic_debit_once_on_partial_success(self):
        r = self.ai()
        self.launch(r, verified=True, charge=2)
        self.balance(8, 2)
        previous = self.api.update_prices

        def second(raw, changes):
            if raw["good_id"] == 2:
                raise YCError("Не удалось проверить результат", unknown=True)
            return previous(raw, changes)

        self.api.update_prices = second
        r = self.cycle()
        self.assertEqual((r.state, r.ai_charged, r.ai_reserved), ("uncertain", 1, 0))
        self.balance(9)
        jobs.finish(r, "done", "second attempt")
        self.balance(9)
        self.assertEqual(TokenEntry.objects.get().delta, -1)

    def test_low_balance_rejected_before_launch(self):
        self.owner.account.tokens = 1
        self.owner.account.save()
        r = self.ai()
        self.launch(r, 409, verified=True, charge=2)
        self.assertEqual(r.state, "review")
        self.balance(1)
        self.assertFalse(self.api.writes)

    def test_tenant_isolation(self):
        r = self.ai()
        self.client.force_login(user(ADMIN, True))
        self.assertEqual(self.client.get(f"/app/runs/{r.pk}/clean/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/runs/{r.pk}/source/?clean=1").status_code, 404)

    def test_ai_queue_is_distinct(self):
        self.upload(ai_mode="1", ai_consent="1")
        self.assertIsNone(jobs.claim(ai_lane=False))
        r = jobs.claim(ai_lane=True)
        self.assertEqual(r.ai_status, "pending")
        self.assertFalse(self.api.writes)

    def test_stale_read_cannot_overwrite_cancellation(self):
        self.upload(ai_mode="1", ai_consent="1")
        r = jobs.claim(ai_lane=True)

        def interrupt(*args, **kwargs):
            self.post(r, "cancel")
            return answer(*args, **kwargs)

        self.invoke.side_effect = interrupt
        jobs.execute(r)
        r.refresh_from_db()
        self.assertEqual(r.state, "cancelled")
        self.assertFalse(Draft.objects.filter(run=r).exists())
        self.assertEqual(self.invoke.call_count, 1)
        self.balance(10)


class IndependentChecks(SimpleTestCase):
    def test_nearest_heading_guides_later_blocks_even_if_model_includes_a_header(self):
        from catalog.evidence import header_warnings

        first = {"0": "Артикул", "1": "Закупка", "2": "РРЦ"}
        later = {"0": "Артикул", "1": "РРЦ", "2": "Закупка"}
        rows = [(1, first), (2, {"0": "X-1", "1": "990", "2": "1250"}), (3, later)]
        rows += [(n, {"0": f"X-{n}", "1": "1250", "2": "990"}) for n in range(4, 10)]
        tab = {"rows": rows}
        with patch.object(ai_extract, "BLOCK", 4):
            blocks = ai_extract.worksheet_input({"sheets": [tab]})
        self.assertEqual(blocks[0][2], [])
        self.assertEqual(blocks[1][2], [(3, later)])
        self.assertEqual(blocks[2][2], [(3, later)])
        mapping = ({"sku": "0", "buy": "1", "retail": "2"}, "")
        flags = header_warnings(tab, {2: mapping, 3: mapping, 4: mapping}, "price")
        self.assertEqual(set(flags), {3, 4})
        self.assertIn("заголовок", flags[3])
        self.assertIn("B4", flags[4])

    def evidence(self, line, qty, buy, total="", title="Hair 250 ml"):
        from catalog.evidence import line_evidence
        from catalog.numbers import norm

        return line_evidence({"sku": "A-01", "title": title, "buy": buy, "qty": qty}, total, [norm(line)])

    def test_distinct_numbers_and_identity(self):
        self.assertTrue(self.evidence("A-01 Hair 250 ml 1 800", "1", "250"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 800", "1", "800"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 3", "3", "3"))
        self.assertTrue(self.evidence("A-011 Hair 250 ml 3 800", "3", "800"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 3 800", "3", "800", "2400"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 3 800.15", "3", "800"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 2 1 400,50", "2", "400.50"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 2 1’400", "2", "400"))
        self.assertTrue(self.evidence("A-01 Hair 250 ml 2 20% 1804", "2", "20"))
        self.assertFalse(self.evidence("A-01 Hair 250 ml 3 800.00 2 400,00", "3", "800", "2400"))
        self.assertFalse(self.evidence("A-01 Hair 250 ml 2 1 400,50 2 801,00", "2", "1400.50", "2801"))

    def test_duplicated_identifier_on_page_is_ambiguous(self):
        from catalog.evidence import line_evidence

        self.assertTrue(
            line_evidence({"sku": "A-01", "qty": "3", "buy": "800"}, "", ["a-01 3 800", "a-01 4 800"])
        )
