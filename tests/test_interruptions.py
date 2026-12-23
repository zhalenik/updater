"""Interruptions at the last guard, during a PUT and after an acknowledged write."""

from copy import deepcopy
from unittest.mock import Mock, patch

from core import jobs
from core.jobs import connector as guarded_connector
from core.yclients import API

from .helpers import COMPANY, Flow


class Interruptions(Flow):
    def interrupted(self, run, *, when="during"):
        # Real adapter and run guard, synthetic response bodies, no network.
        methods = []

        def request(method, url, **kwargs):
            methods.append(method)
            pk = int(url.split("/")[-1])
            if method == "PUT":
                body = kwargs["json"]
                self.api.raw[pk].update(cost=body["cost"], actual_cost=body["actual_cost"])
                if when == "revoked":
                    self.conn.generation += 1
                    self.conn.save(update_fields=["generation"])
                else:
                    self.post(run, "cancel")
            return Mock(
                status_code=200,
                json=Mock(return_value={"success": True, "data": deepcopy(self.api.raw[pk])}),
            )

        def connect(conn, guard):
            session = Mock()
            session.request.side_effect = request
            api = API("test-partner-only", company=COMPANY, session=session, guard=guard)
            api.permissions = self.api.permissions
            api.catalog = self.api.catalog
            return api

        def throttle():
            if when == "before" and methods == ["GET"]:
                self.post(run, "cancel")

        with (
            patch("core.jobs.connector", guarded_connector),
            patch.object(API, "for_connection", side_effect=connect),
            patch("core.yclients.throttle", side_effect=throttle),
        ):
            result = self.cycle()
        return result, methods

    def test_stop_after_send_records_the_last_verified_card_for_rollback(self):
        r = self.review()
        self.launch(r)
        parent, actions = self.interrupted(r)
        self.assertEqual(actions, ["GET", "PUT", "GET"])
        self.assertEqual((parent.state, parent.succeeded, parent.failed), ("partial", 1, 0), parent.message)
        self.assertEqual(parent.lines.get(good=1).observed["retail"], "1490")
        self.assertEqual(parent.lines.get(good=2).state, "skipped")
        self.post(parent, "rollback", 201)
        child = self.cycle()
        self.assertEqual((child.state, child.total), ("review", 1), child.message)
        self.launch(child, rollback_of=str(parent.pk))
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual(self.api.raw[1]["cost"], "1390")
        self.assertEqual(self.api.raw[2]["cost"], 1850)

    def test_stop_during_rollback_then_resume_entire_original_list(self):
        r = self.review()
        self.launch(r)
        parent = self.cycle()
        self.post(parent, "rollback", 201)
        child = self.cycle()
        self.launch(child, rollback_of=str(parent.pk))
        partial, actions = self.interrupted(child)
        self.assertEqual(actions, ["GET", "PUT", "GET"])
        self.assertEqual((partial.state, partial.succeeded, partial.failed), ("partial", 1, 0))
        self.assertEqual(partial.lines.get(good=1).observed["retail"], "1390")
        self.post(parent, "rollback", 201)
        retry = self.cycle()
        self.assertEqual(retry.total, 2)
        self.assertEqual(retry.lines.get(good=1).group, "same")
        self.launch(retry, rollback_of=str(parent.pk))
        self.assertEqual(self.cycle().state, "done")
        self.assertEqual([w[1] for w in self.api.writes], [1, 2, 2])

    def test_stop_before_send_leaves_no_unknown_changes(self):
        r = self.review()
        self.launch(r)
        result, actions = self.interrupted(r, when="before")
        self.assertEqual(actions, ["GET"])
        self.assertEqual((result.state, result.failed), ("cancelled", 0), result.message)
        self.assertEqual(result.lines.filter(state="skipped").count(), 2)
        self.assertFalse(result.can_reverse)

    def test_revocation_blocks_the_verification_request(self):
        r = self.review()
        self.launch(r)
        result, actions = self.interrupted(r, when="revoked")
        self.assertEqual(actions, ["GET", "PUT"])
        self.assertEqual(result.state, "uncertain", result.message)
        self.assertEqual(result.lines.first().state, "unknown")

    def test_stop_between_last_validation_and_receipt_submission(self):
        r = self.review("receipt")
        self.edit(r, "warehouse", warehouse=10, invoice="A1")
        self.launch(r)
        touch = jobs.touch

        def cancel_on_submit(job, message):
            touch(job, message)
            if message.startswith("Отправляем один документ"):
                self.post(r, "cancel")

        with patch("core.jobs.touch", side_effect=cancel_on_submit):
            result = self.cycle()
        self.assertEqual(result.state, "cancelled", result.message)
        self.assertFalse(self.api.receipts)
        self.assertFalse(result.lines.filter(state="unknown").exists())

    def test_receipt_submission_cannot_be_cancelled_mid_request(self):
        r = self.review("receipt")
        self.edit(r, "warehouse", warehouse=10, invoice="A2")
        self.launch(r)
        receive = self.api.receive

        def cancel_on_send(*args):
            self.post(r, "cancel", 409)
            return receive(*args)

        with patch.object(self.api, "receive", side_effect=cancel_on_send):
            result = self.cycle()
        self.assertEqual(result.state, "done", result.message)
        self.assertEqual(len(self.api.receipts), 1)
