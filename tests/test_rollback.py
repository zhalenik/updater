from copy import deepcopy
from io import BytesIO
from unittest.mock import Mock, patch

from django.db import IntegrityError, transaction
from openpyxl import load_workbook

from core import jobs
from core.models import Draft, TokenEntry
from core.yclients import API, YCError

from .helpers import COMPANY, EXTRA, ROWS, Flow, ReceiptCatalog, attach, book, user


class RollbackFlow(Flow):
    def done(self, r=None):
        r = r or self.review()
        self.launch(r)
        r = self.cycle()
        self.assertEqual(r.state, "done", r.message)
        return r

    def preview(self, r):
        res = self.post(r, "rollback", 201)
        child = self.cycle()
        self.assertEqual(res["url"], f"/app/runs/{child.pk}/")
        self.assertEqual(child.state, "review", child.message)
        self.assertEqual(child.rollback_of, r)
        return child

    def confirm(self, r, status=202, **overrides):
        args = {"rollback_of": str(r.rollback_of_id)}
        if r.document:
            args.update(document=r.document, remove_cards=r.rollback_meta["created_cards"])
        return self.launch(r, status, **{**args, **overrides})


class WholeOperation(RollbackFlow):
    def test_preview_confirmation_history_no_repeat_no_ai(self):
        r = self.done()
        self.assertEqual(self.status(r)["rollback"], {"available": True})
        self.assertEqual(len(self.api.writes), 2)
        r.ai_mode = True
        r.ai_charged = 2
        r.save()
        child = self.preview(r)
        self.assertFalse(Draft.objects.filter(run=child).exists())
        self.assertEqual(len(self.api.writes), 2)
        self.assertEqual(self.status(child)["selected"], 2)
        self.assertEqual(self.status(child, q="A-01")["found"], 1)
        self.assertEqual(self.status(child)["rows"][0]["after"], {"retail": "1390", "buy": "810"})
        self.assertEqual(self.post(r, "rollback")["url"], f"/app/runs/{child.pk}/")
        self.edit(child, "skip", 409, id=child.lines.first().pk)
        self.edit(child, "bulk", 409, mode="exclude")
        self.edit(child, "pricing", 409, pricing={"only_up": True})
        self.post(child, "rollback", 409)
        self.launch(child, 400)
        self.confirm(child, 400, ids=[1])
        self.confirm(child, 409, count=1)
        self.confirm(child)
        self.confirm(child, 409)
        child = self.cycle()
        self.assertEqual((child.state, child.succeeded), ("done", 2), child.message)
        self.assertEqual(self.api.raw[1]["cost"], "1390")
        self.assertEqual(self.api.raw[2]["cost"], "1850")
        self.assertEqual(self.api.raw[2]["actual_cost"], "1200")
        self.assertEqual(len(self.api.writes), 4)
        self.assertFalse(TokenEntry.objects.exists())
        self.assertEqual(child.ai_charged, 0)
        self.assertEqual(self.status(r)["rollback"]["state"], "done")
        self.assertEqual(self.status(r)["rows"][0]["observed"]["retail"], "1490")
        self.assertEqual(self.status(child)["rows"][0]["observed"]["retail"], "1390")
        self.assertEqual(self.post(r, "rollback")["url"], f"/app/runs/{child.pk}/")
        self.assertEqual(r.rollbacks.count(), 1)
        self.assertFalse(jobs.claim())
        self.assertEqual(self.client.get("/app/history/?kind=rollback").status_code, 200)
        report = self.client.get(f"/app/runs/{child.pk}/export/")
        rows = list(load_workbook(BytesIO(report.content)).active.values)
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[1][rows[0].index("Продажа после")], "1390")
        self.assertEqual(rows[1][rows[0].index("Исходный запуск")], str(r.pk))
        self.assertEqual(self.client.get(f"/app/runs/{child.pk}/labels/").status_code, 200)

    def test_prior_price_zero_unrelated_change_preserved(self):
        self.api.raw[1]["cost"] = 0
        r = self.review()
        self.edit(r, "link", id=r.lines.get(good=1).pk, good=1, retail=1490, buy=850)
        r = self.done(r)
        self.assertEqual(self.api.raw[1]["cost"], "1490")
        self.api.raw[2]["comment"] = "Новая полка"
        child = self.preview(r)
        self.confirm(child)
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(self.api.raw[1]["cost"], "0")
        self.assertEqual(self.api.raw[2]["comment"], "Новая полка")

    def test_restore_empty_codes_comments_and_exact_text(self):
        self.api.raw[1].update(barcode="", comment="  строка\nвторая", critical_amount=0, desired_amount=3)
        header = [
            "Артикул",
            "Новый артикул",
            "Новый штрихкод",
            "Новое название",
            "Комментарий",
            "Критичный остаток",
            "Желаемый остаток",
        ]
        r = self.review(
            raw=book([["A-01", "B000", "001001001", "Крем 120 мл", "Переупаковка", 1, 15]], header)
        )
        self.edit(
            r, "fields", fields=["title", "barcode", "sku", "comment", "critical_amount", "desired_amount"]
        )
        r = self.done(self.cycle())
        child = self.preview(r)
        self.confirm(child)
        restored = self.cycle()
        self.assertEqual(restored.state, "done", restored.message)
        self.assertEqual(self.api.raw[1]["article"], "A-01")
        self.assertEqual(self.api.raw[1]["barcode"], "")
        self.assertEqual(self.api.raw[1]["comment"], "  строка\nвторая")
        self.assertEqual(self.api.raw[1]["critical_amount"], "0")
        self.assertEqual(self.api.raw[1]["desired_amount"], "3")

    def test_conflict_blocks_every_row_recheck_only(self):
        source = self.done()
        self.api.raw[2]["cost"] = 2001
        child = self.preview(source)
        data = self.status(child)
        self.assertEqual(data["stats"]["error"]["count"], 1)
        self.assertIn("изменилось", data["rows"][1]["note"])
        self.assertEqual(data["rows"][1]["source"]["expected"], {"retail": "1990"})
        self.assertNotIn("expected", data["rows"][0]["source"])
        self.assertEqual(data["rows"][1]["before"]["retail"], "2001")
        self.assertEqual(data["rows"][1]["after"]["retail"], "1850")
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)
        self.api.raw[2]["cost"] = 1990
        self.edit(child, "recheck", 202)
        self.assertEqual(child.total, 2)
        child = self.cycle()
        self.assertNotIn("expected", self.status(child)["rows"][1]["source"])
        self.confirm(child)
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(len(self.api.writes), 4)

    def test_second_check_catches_last_changed_row_before_first_write(self):
        child = self.preview(self.done())
        self.confirm(child)
        self.api.raw[2]["actual_cost"] = 1401
        failure = self.cycle()
        self.assertEqual(failure.state, "failed")
        self.assertEqual(failure.failed, 1)
        self.assertEqual(failure.lines.get(good=1).state, "skipped")
        self.assertEqual(failure.lines.get(good=2).state, "failed")
        self.assertEqual(len(self.api.writes), 2)

    def test_partial_retry_does_not_write_twice(self):
        parent = self.done()
        child = self.preview(parent)
        self.confirm(child)
        original = self.api.restore_card

        def fail_second(raw, changes):
            if raw["good_id"] == 2:
                raise YCError("Отклонено", 422)
            original(raw, changes)

        with patch.object(self.api, "restore_card", side_effect=fail_second):
            failure = self.cycle()
        self.assertEqual((failure.state, failure.succeeded), ("partial", 1))
        resume = self.preview(parent)
        self.assertEqual(resume.lines.get(good=1).group, "same")
        self.confirm(resume)
        result = self.cycle()
        self.assertEqual((result.state, result.succeeded), ("done", 2))
        self.assertEqual([row[1] for row in self.api.writes], [1, 2, 1, 2])

    def test_lost_reply_is_not_replayed(self):
        parent = self.done()
        child = self.preview(parent)
        self.confirm(child)
        original = self.api.restore_card

        def unknown(raw, changes):
            original(raw, changes)
            raise YCError("Неизвестно", unknown=True)

        with patch.object(self.api, "restore_card", side_effect=unknown) as send:
            failed = self.cycle()
        self.assertEqual(send.call_count, 1)
        self.assertEqual(failed.state, "uncertain")
        self.assertFalse(jobs.claim())
        self.assertEqual(self.preview(parent).lines.get(good=1).group, "same")

    def test_recover_only_original_verified_subset(self):
        r = self.review()
        self.launch(r)
        self.api.raw[2]["cost"] = 2050
        parent = self.cycle()
        self.assertEqual(parent.state, "partial")
        child = self.preview(parent)
        self.assertEqual(child.total, 1)
        self.assertEqual(self.status(child)["rollback"]["original_total"], 2)
        self.confirm(child)
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(self.api.raw[2]["cost"], 2050)
        self.assertEqual([w[1] for w in self.api.writes], [1, 1])

    def test_revoked_scope_wrong_branch_and_access(self):
        parent = self.done()
        other = user("+70000000051")
        attach(other)
        self.client.force_login(other)
        self.post(parent, "rollback", 404)
        self.client.force_login(self.owner)
        self.owner.account.active_connection = None
        self.owner.account.save()
        self.post(parent, "rollback", 409)
        self.owner.account.active_connection = self.conn
        self.owner.account.save()
        self.api.rights["storages_goods_cost_price_edit_access"] = False
        child = self.preview(parent)
        self.assertEqual(child.lines.filter(group="error").count(), 2)
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)
        self.post(child, "cancel")
        self.assertEqual(child.state, "cancelled")

    def test_cost_permission_is_checked_before_disclosing_the_comparison(self):
        parent = self.done()
        self.api.rights["storages_goods_prime_cost_view_access"] = False
        self.api.raw[1]["actual_cost"] = 790
        child = self.preview(parent)
        for row in self.status(child)["rows"]:
            self.assertEqual(row["group"], "error")
            self.assertFalse(row["before"].get("buy"))
            self.assertNotIn("buy", row["after"])
            self.assertNotIn("expected", row["source"])
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)

    def test_multiple_conflicts_show_all_protocol_values(self):
        parent = self.done()
        self.api.raw[2].update(cost=1970, actual_cost=1300)
        child = self.preview(parent)
        self.assertEqual(
            self.status(child, group="error")["rows"][0]["source"]["expected"],
            {"retail": "1990", "buy": "1400"},
        )
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)

    def test_no_changing_columns_or_row_ids(self):
        child = self.preview(self.done())
        line = child.lines.first()
        line.after = {"retail": "123456"}
        line.save()
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)

    def test_unavailable_when_not_final_or_no_verified_changes(self):
        r = self.review()
        self.post(r, "rollback", 409)
        self.post(r, "cancel")
        self.post(r, "rollback", 409)
        self.assertFalse(self.api.writes)

    def test_old_sku_now_taken_rejects_all_lines(self):
        raw = book([["A-01", "NEW-A"], ["B-02", "NEW-B"]], ["Артикул", "Новый артикул"])
        r = self.review(raw=raw)
        self.edit(r, "fields", fields=["sku"])
        parent = self.done(self.cycle())
        self.api.raw[3] = {**self.api.raw[2], "good_id": 3, "article": "B-02"}
        child = self.preview(parent)
        self.assertIn("используется", child.lines.get(good=2).note)
        self.confirm(child, 409)
        self.assertEqual(len(self.api.writes), 2)

    def test_cleanup_keeps_source_while_rollback_open(self):
        from datetime import timedelta

        from django.test import override_settings
        from django.utils import timezone

        from core.models import Original, Run

        parent = self.done()
        Original.objects.filter(run=parent).delete()
        child = self.preview(parent)
        Run.objects.filter(pk=parent.pk).update(finished=timezone.now() - timedelta(days=400))
        with override_settings(HISTORY_DAYS=365):
            jobs.clean()
            self.assertTrue(Run.objects.filter(pk=parent.pk).exists())
            self.post(child, "cancel")
            jobs.clean()
        self.assertFalse(Run.objects.filter(pk=parent.pk).exists())

    def test_expired_preview_reopens_from_the_source_without_a_file(self):
        from datetime import timedelta

        from django.utils import timezone

        from core.models import Original

        parent = self.done()
        Original.objects.filter(run=parent).delete()
        child = self.preview(parent)
        child.expires = timezone.now() - timedelta(seconds=1)
        child.save()
        data = self.status(child)
        self.assertEqual(data["state"], "expired")
        self.assertIn("исходную операцию", data["message"])
        self.assertNotIn("Загрузите", data["message"])
        self.assertFalse(child.lines.exists())
        self.assertEqual(self.preview(parent).total, 2)
        self.assertEqual(len(self.api.writes), 2)

    def test_archive_cannot_resurrect_a_reversed_operation(self):
        from datetime import timedelta

        from django.test import override_settings
        from django.utils import timezone

        from core import archive
        from core.models import Run

        archive.apply_policy("730", "12")
        parent = self.done()
        child = self.preview(parent)
        self.confirm(child)
        child = self.cycle()
        self.assertEqual(child.state, "done")
        old = timezone.now() - timedelta(days=380)
        Run.objects.filter(pk__in=[parent.pk, child.pk]).update(created=old, finished=old)
        with override_settings(HISTORY_DAYS=365):
            jobs.clean()
            self.assertEqual(self.status(parent)["rollback"]["state"], "done")
            self.assertEqual(self.post(parent, "rollback")["url"], f"/app/runs/{child.pk}/")
            archive.apply_policy("365", "12")
            jobs.clean()
            self.assertFalse(Run.objects.filter(pk=parent.pk).exists())
            jobs.clean()
            self.assertFalse(Run.objects.filter(pk=child.pk).exists())

    def test_export_retains_parent_reference_after_the_original_expires(self):
        from datetime import timedelta

        from django.utils import timezone

        from core.models import Original, Run

        parent = self.done()
        child = self.preview(parent)
        self.confirm(child)
        child = self.cycle()
        Original.objects.filter(run=parent).delete()
        Run.objects.filter(pk=parent.pk).update(finished=timezone.now() - timedelta(days=400))
        jobs.clean()
        child.refresh_from_db()
        self.assertIsNone(child.rollback_of_id)
        self.assertContains(self.client.get(f"/app/runs/{child.pk}/"), "срок хранения истёк")
        report = self.client.get(f"/app/runs/{child.pk}/export/")
        rows = list(load_workbook(BytesIO(report.content)).active.values)
        self.assertEqual(rows[1][rows[0].index("Исходный запуск")], str(parent.pk))

    def test_concurrent_previews_unique(self):
        child = self.preview(self.done())
        child.pk = None
        with self.assertRaises(IntegrityError), transaction.atomic():
            child.save(force_insert=True)


class ReceiptReversal(RollbackFlow):
    def setUp(self):
        super().setUp()
        self.api = ReceiptCatalog()
        ctx = patch("core.jobs.connector", return_value=self.api)
        ctx.start()
        self.addCleanup(ctx.stop)

    def draft(self, create=False):
        r = self.review("receipt", book([ROWS[0], EXTRA] if create else ROWS))
        self.edit(r, "warehouse", warehouse=10, invoice="42")
        if create:
            self.edit(
                r,
                "new",
                id=r.lines.last().id,
                category=60,
                unit=7,
                title=EXTRA[2],
                sku=EXTRA[0],
                barcode=EXTRA[1],
                buy="500",
                retail="990",
                qty="1,5",
            )
        return r

    def test_one_document_no_deletion_of_preexisting_goods(self):
        parent = self.done(self.draft())
        child = self.preview(parent)
        self.assertEqual(self.status(child)["selected"], 2)
        self.assertFalse(self.api.deletions)
        self.assertEqual(child.lines.first().before["qty"], "8")
        self.assertEqual(child.lines.first().after["qty"], "5")
        self.confirm(child, 400, document="999")
        self.confirm(child)
        result = self.cycle()
        self.assertEqual((result.state, result.succeeded), ("done", 2), result.message)
        self.assertEqual(self.api.deletions, [("doc", parent.document)])
        self.assertTrue(result.receipt_removed)
        self.assertFalse(self.status(result)["labels"])
        self.assertEqual(self.api.raw[1]["actual_amounts"][0]["amount"], "5")
        self.assertEqual(self.api.raw[2]["actual_amounts"][0]["amount"], "5")
        self.assertEqual(result.lines.get(good=1).observed["qty"], "5")
        self.assertEqual(parent.lines.get(good=1).observed["balance"], "8")
        self.assertEqual(self.done(self.draft()).state, "done")

    def test_remove_created_only_after_cancel_and_count_confirmation(self):
        parent = self.done(self.draft(True))
        child = self.preview(parent)
        self.assertEqual(
            child.lines.filter(group="matched").count(), 2, list(child.lines.values_list("note", flat=True))
        )
        self.confirm(child, 400, remove_cards=0)
        self.confirm(child)
        result = self.cycle()
        self.assertEqual(result.state, "done", result.message)
        self.assertEqual(self.api.deletions, [("doc", parent.document), ("good", 3)])
        self.assertEqual(set(self.api.raw), {1, 2})
        self.assertTrue(result.lines.get(good=3).observed["removed"])

    def test_wrong_document_and_foreign_receipt(self):
        parent = self.done(self.draft())
        self.api.doc["comment"] = "Другая накладная"
        child = self.preview(parent)
        self.assertEqual(child.lines.filter(group="error").count(), 2)
        self.confirm(child, 409)
        self.assertFalse(self.api.deletions)

    def test_refuse_later_activity_even_if_stock_same(self):
        parent = self.done(self.draft())
        self.api.activity.append({**self.api.activity[0], "id": 999, "document_id": "999"})
        child = self.preview(parent)
        self.assertIn("последующие", child.lines.first().note)
        self.confirm(child, 409)
        self.assertFalse(self.api.deletions)

    def test_finance_link_appeared_after_preview(self):
        child = self.preview(self.done(self.draft()))
        self.api.payments.append({"id": 123})
        self.confirm(child)
        failed = self.cycle()
        self.assertEqual(failed.state, "failed")
        self.assertIn("оплата", failed.lines.first().note)
        self.assertFalse(self.api.deletions)

    def test_deny_quantity_discount_or_account_mismatch(self):
        parent = self.done(self.draft())
        original = deepcopy(self.api.receipts[0][2][0])
        for key, bad in [
            ("amount", 8),
            ("discount", 1),
            ("company_id", 55),
            ("operation_unit_type", 2),
            ("storage_id", 21),
            ("is_consignment_good", True),
            ("cost", 0),
            ("deleted", True),
        ]:
            with self.subTest(field=key):
                self.api.receipts[0][2][0] = {**original, key: bad}
                child = self.preview(parent)
                self.assertEqual(child.lines.filter(group="error").count(), 2)
                self.post(child, "cancel")
        self.assertFalse(self.api.deletions)

    def test_stock_conflict_in_one_row_blocks_receipt(self):
        parent = self.done(self.draft())
        self.api.raw[2]["actual_amounts"][0]["amount"] = 9
        child = self.preview(parent)
        self.assertEqual(
            child.lines.get(good=2).source["expected"],
            {"qty": parent.lines.get(good=2).observed["balance"]},
        )
        self.assertEqual(child.lines.filter(group="error").count(), 1)
        self.confirm(child, 409)
        self.assertFalse(self.api.deletions)

    def test_do_not_remove_edited_new_card(self):
        parent = self.done(self.draft(True))
        self.api.raw[3]["title"] = "Исправлено вручную"
        child = self.preview(parent)
        self.assertIn("Удаление заблокировано", child.lines.last().note)
        self.confirm(child, 409)
        self.assertFalse(self.api.deletions)

    def test_async_receipt_deletion_is_observed_without_resending(self):
        parent = self.done(self.draft())
        child = self.preview(parent)
        self.confirm(child)
        with patch("core.reverse_receipt.gone", side_effect=[False, False, True]) as verify:
            result = self.cycle()
        self.assertEqual(result.state, "done")
        self.assertEqual(verify.call_count, 3)
        self.assertEqual(self.api.deletions, [("doc", parent.document)])

    def test_reject_incomplete_created_goods_proof(self):
        parent = self.done(self.draft(True))
        new = parent.lines.last()
        new.observed.pop("card")
        new.save()
        check = self.preview(parent)
        self.confirm(check, 409)
        self.assertFalse(self.api.deletions)

    def test_lost_reply_never_cancels_again(self):
        parent = self.done(self.draft())
        child = self.preview(parent)
        self.confirm(child)
        with patch.object(self.api, "remove_receipt", side_effect=YCError("Таймаут", unknown=True)) as send:
            r = self.cycle()
        self.assertEqual(r.state, "uncertain")
        self.assertEqual(send.call_count, 1)
        self.post(parent, "rollback", 409)
        self.assertFalse(jobs.claim())

    def test_acknowledgement_without_stock_change_is_not_success(self):
        child = self.preview(self.done(self.draft()))
        self.confirm(child)
        with patch.object(self.api, "remove_receipt") as send:
            r = self.cycle()
        self.assertEqual(r.state, "uncertain")
        self.assertFalse(r.receipt_removed)
        self.assertEqual(send.call_count, 1)

    def test_declined_new_card_deletion_never_cancels_document_twice(self):
        parent = self.done(self.draft(True))
        child = self.preview(parent)
        self.confirm(child)
        with patch.object(self.api, "remove_created_good", side_effect=YCError("Нет прав", 403)):
            partial = self.cycle()
        self.assertEqual(partial.state, "partial", partial.message)
        self.assertTrue(partial.receipt_removed)
        second = self.preview(parent)
        self.assertTrue(second.receipt_removed)
        self.confirm(second)
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(self.api.deletions, [("doc", parent.document), ("good", 3)])

    def test_no_warehouse_permission(self):
        parent = self.done(self.draft())
        self.api.rights["storages_delete_transactions_access"] = False
        child = self.preview(parent)
        self.confirm(child, 409)
        self.assertFalse(self.api.deletions)

    def test_adapter_accepts_pending_delete_but_never_retries(self):
        session = Mock()
        api = API("test-partner-only", "test-user-token", COMPANY, session=session)
        session.request.return_value = Mock(status_code=202)
        api.remove_receipt("123")
        self.assertEqual(session.request.call_args.args[0], "DELETE")
        self.assertTrue(
            session.request.call_args.args[1].endswith("/storage_operations/documents/1001/123")
        )
        session.request.return_value = Mock(status_code=204)
        api.remove_created_good(7)
        self.assertTrue(session.request.call_args.args[1].endswith("/goods/1001/7"))
        session.request.return_value = Mock(status_code=503)
        with self.assertRaises(YCError) as failure:
            api.remove_receipt(123)
        self.assertTrue(failure.exception.unknown)
        self.assertEqual(session.request.call_count, 3)
