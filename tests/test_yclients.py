import base64
import hashlib
import hmac
import json
from types import SimpleNamespace
from unittest.mock import Mock, patch

import requests
from django.test import override_settings

from core import market
from core.connections import attach
from core.models import Connection, Event, Installation, MarketIntent
from core.security import UserError, unseal
from core.yclients import API, ORIGIN, YCError, allowed, item

from .helpers import ADMIN, COMPANY, PERMS, ROWS, USER, Offline, product, user


def success(value):
    return Mock(status_code=200, json=Mock(return_value={"success": True, "data": value}))


class APIContracts(Offline):
    def setUp(self):
        super().setUp()
        self.http = Mock()
        self.api = API("test-partner-only", "test-user-token", COMPANY, session=self.http)
        self.good = product(1, ROWS[0], 1000, 700)

    def test_auth_login_two_factor(self):
        self.http.request.side_effect = [
            success({"flow": "login", "uuid": "challenge-1"}),
            success({"user_token": "session-unit-test"}),
        ]
        auth = API("test-partner-only", session=self.http)
        self.assertEqual(auth.authorize("demo", "fake")["challenge"], "challenge-1")
        self.assertEqual(
            auth.authorize("demo", "fake", "654321", "challenge-1")["token"], "session-unit-test"
        )
        last = self.http.request.call_args
        self.assertEqual(last.kwargs["json"]["2fa"], {"secret": "654321", "uuid": "challenge-1"})
        self.assertFalse(last.kwargs["allow_redirects"])
        self.assertNotIn("User", last.kwargs["headers"]["Authorization"])

    @patch("core.yclients.time.sleep")
    def test_only_reads_are_retried(self, sleep):
        self.http.request.side_effect = [
            Mock(status_code=429, headers={"Retry-After": "60"}),
            requests.Timeout(),
            success([self.good]),
        ]
        self.assertEqual(len(self.api.page()), 1)
        self.assertEqual(self.http.request.call_count, 3)
        self.http.request.reset_mock()
        self.http.request.side_effect = requests.Timeout()
        with self.assertRaises(YCError) as err:
            self.api.update_prices(self.good, {"retail": "1999.90"})
        self.assertTrue(err.exception.unknown)
        self.assertEqual(self.http.request.call_count, 1)
        with self.assertRaises(ValueError):
            self.api.call("POST", "/api/v1/test")
        with self.assertRaises(ValueError):
            self.api.call("PUT", "/api/v1/test", write=True, after_write=True)
        self.assertEqual(self.http.request.call_count, 1)
        with self.assertRaises(ValueError):
            self.api.call("GET", "https://example.invalid/path")
        with self.assertRaises(YCError):
            item(self.good, COMPANY + 1)

    def test_rollback_allows_previous_empty_code_and_zero_without_opening_normal_edits(self):
        self.http.request.return_value = success({})
        with self.assertRaises(YCError):
            self.api.update_prices(self.good, {"sku": ""})
        self.assertFalse(self.http.request.called)
        self.api.restore_card(self.good, {"sku": "", "barcode": "", "comment": "", "retail": "0"})
        sent = self.http.request.call_args.kwargs["json"]
        self.assertEqual([sent[k] for k in ("article", "barcode", "comment", "cost")], ["", "", "", 0])
        with self.assertRaises(YCError):
            self.api.restore_card(self.good, {"title": ""})
        with self.assertRaises(YCError):
            self.api.restore_card(self.good, {"is_goods_mark_enabled": "1"})
        self.assertEqual(self.http.request.call_count, 1)

    def test_granular_permissions_are_respected(self):
        for name, scope in [
            ("sku", "title"),
            ("barcode", "title"),
            ("title", "title"),
            ("comment", "comment"),
            ("desired_amount", "critical_balance"),
            ("critical_amount", "critical_balance"),
        ]:
            self.assertTrue(allowed(PERMS, name))
            self.assertFalse(allowed({**PERMS, f"storages_goods_{scope}_edit_access": False}, name))

    def test_update_preserves_fields_and_skips_metadata(self):
        self.http.request.return_value = success({})
        self.good.update(
            comment="existing",
            print_title="Этикетка",
            unit_equals=250,
            service_unit_id=23,
            critical_amount=4,
        )
        self.api.update_prices(self.good, {"retail": "1400.75"})
        last = self.http.request.call_args
        self.assertEqual(last.args, ("PUT", f"{ORIGIN}/api/v1/goods/{COMPANY}/1"))
        body = last.kwargs["json"]
        self.assertEqual(body["cost"], 1400.75)
        self.assertEqual(body["sale_unit_id"], 7)
        for k in (
            "actual_cost",
            "comment",
            "print_title",
            "unit_equals",
            "service_unit_id",
            "category_id",
            "barcode",
            "article",
            "critical_amount",
        ):
            self.assertEqual(body[k], self.good[k])
        self.assertNotIn("actual_amounts", body)
        self.assertNotIn("last_change_date", body)

    def test_goods_creation_and_receipt(self):
        doc = {"id": 444, "type_id": 3, "company_id": COMPANY, "storage_id": 7}
        self.http.request.side_effect = [
            success([{"good_id": 135}]),
            success({"document": doc, "goods_transactions": [{}]}),
        ]
        pk = self.api.create({"title": "Новая", "unit_id": 9, "category_id": 3}, {"buy": "10"})
        self.assertEqual(pk, 135)
        line = SimpleNamespace(good=pk, after={"qty": "1.125", "buy": "10.12"})
        self.assertEqual(self.api.receive(7, "test", [line], "ref"), ("444", [{}]))
        body = self.http.request.call_args.kwargs["json"]
        self.assertEqual(body["type_id"], 3)
        self.assertEqual(
            body["goods_transactions"],
            [
                dict(
                    good_id=135,
                    operation_unit_type=1,
                    amount=1.125,
                    cost_per_unit=10.12,
                    discount=0,
                    cost=11.39,
                )
            ],
        )

    def test_untrusted_or_changed_provider_data(self):
        self.http.request.return_value = success({**self.good, "good_id": 4})
        with self.assertRaises(YCError):
            self.api.read(1)
        self.http.request.return_value = Mock(status_code=401)
        with self.assertRaises(YCError) as err:
            self.api.permissions()
        self.assertEqual(err.exception.code, 401)
        self.http.request.return_value = success([self.good, self.good])
        with self.assertRaises(YCError):
            self.api.catalog()
        self.assertFalse(allowed({**PERMS, "storages_goods_prime_cost_view_access": False}, "buy"))
        self.assertFalse(
            allowed({**PERMS, "storages_limited_access": True, "storages_ids": [1]}, "receipt", 2)
        )
        self.assertFalse(allowed({**PERMS, "storages_access": "true"}, "retail"))

    def test_encrypted_connection_via_ui(self):
        u = user()
        self.client.force_login(u)
        path = "/app/connections/"
        form = {"action": "login", "login": "local-test", "password": "synthetic-not-a-password"}
        credential = "fake-authorization-test"
        with (
            patch(
                "core.yclients.API.authorize",
                side_effect=[{"challenge": "test-0001"}, {"token": credential}],
            ),
            patch("core.yclients.API.companies", return_value={str(COMPANY): "Demo"}),
        ):
            self.assertRedirects(self.client.post(path, form), path)
            self.assertRedirects(self.client.post(path, {**form, "second": "123456"}), path)
        self.assertNotIn(credential, str(self.client.session.items()))
        self.assertNotIn(form["password"], str(self.client.session.items()))
        self.assertEqual(
            self.client.post(path, {"action": "choose", "company": COMPANY + 1}).status_code, 200
        )
        self.assertFalse(Connection.objects.exists())
        with (
            patch("core.yclients.API.permissions", return_value=PERMS),
            patch("core.yclients.API.page", return_value=[]),
        ):
            self.assertRedirects(self.client.post(path, {"action": "choose", "company": COMPANY}), "/app/")
        con = Connection.objects.get()
        self.assertEqual(unseal(con.credential, f"conn:{u.id}:{COMPANY}"), credential)
        self.assertNotIn(credential.encode(), con.credential)
        self.assertNotIn(form["password"], str(list(Event.objects.values())))
        self.assertNotContains(self.client.get(path), credential)
        self.client.post(path, {"action": "disable", "connection": con.id})
        con.refresh_from_db()
        self.assertFalse(con.credential)
        with self.assertRaises(UserError):
            API.for_connection(con)


KEY = "test-market-integration"
APP = 808
JWT = "test-payload" + "." + "unit-issuer" + "." + "x" * 36


def redirect_info(phone=USER):
    raw = json.dumps({"phone": phone, "user_id": 4, "salon_id": COMPANY}).encode()
    return dict(
        salon_id=COMPANY,
        user_data=base64.b64encode(raw).decode(),
        user_data_sign=hmac.new(KEY.encode(), raw, hashlib.sha256).hexdigest(),
    )


def mock_status(active):
    logs = [
        {
            "source": "marketplace",
            "user_id": 4,
            "status_from": "uninstalled",
            "status_to": "pending",
            "changed_at": "2026-03-01 10:00:00",
        }
    ]
    if active:
        logs.append(
            {
                "source": "partner_api",
                "user_id": 12,
                "status_from": "pending",
                "status_to": "active",
                "changed_at": "2026-03-01 10:00:05",
            }
        )
    return {
        "connection_status": {
            "salon_id": COMPANY,
            "marketplace_application_id": APP,
            "status": "active" if active else "pending",
        },
        "logs": logs,
    }


@override_settings(YC_PARTNER_JWT=JWT, YC_APP_JWT=JWT, YC_MARKET_SIGNATURE=KEY, YC_APP_ID=str(APP))
class Marketplace(Offline):
    start = "/yclients/marketplace/connect"
    confirm = "/yclients/marketplace/confirm/"
    hook = "/webhook/yclients/marketplace"

    def setUp(self):
        super().setUp()
        self.u = user()
        self.client.force_login(self.u)

    def test_bad_signature_or_context_and_forged_hooks(self):
        for fields in ({"salon_id": COMPANY + 1}, {"user_data_sign": "0" * 64}, {"user_data": ""}):
            self.assertEqual(self.client.get(self.start, {**redirect_info(), **fields}).status_code, 400)
        self.assertFalse(MarketIntent.objects.exists())
        self.client.get(self.start, redirect_info(ADMIN))
        self.assertEqual(self.client.get(self.confirm).status_code, 403)
        self.assertEqual(
            self.client.post(
                self.hook,
                {
                    "application_id": APP,
                    "partner_token": "incorrect",
                    "salon_id": COMPANY,
                    "event": "uninstall",
                },
                content_type="application/json",
            ).status_code,
            403,
        )
        self.assertFalse(Installation.objects.exists())

    def test_pending_manual_consent_one_time_callback_and_revocation(self):
        self.assertRedirects(self.client.get(self.start, redirect_info()), self.confirm)
        self.assertFalse(Connection.objects.exists())
        with (
            patch("core.market.status", side_effect=[mock_status(False), mock_status(True)]),
            patch.object(API, "permissions", return_value=PERMS),
            patch.object(API, "page", return_value=[]),
            patch.object(API, "company_title", return_value="Test"),
            patch.object(API, "call", return_value=({}, {})) as callback,
        ):
            self.assertRedirects(
                self.client.post(self.confirm, {"company": COMPANY, "confirm": "1"}), "/app/"
            )
        callback.assert_called_once_with(
            "POST",
            "/marketplace/partner/callback",
            body={"salon_id": COMPANY, "application_id": APP},
            write=True,
        )
        self.assertTrue(MarketIntent.objects.get().used)
        self.assertEqual(
            self.client.post(self.confirm, {"company": COMPANY, "confirm": "1"}).status_code, 400
        )
        c = Connection.objects.get()
        self.assertEqual(c.actor, "4")
        self.assertEqual(c.mode, "market")
        other = attach(user(ADMIN), COMPANY, "Demo", "login", "test-credential", PERMS)
        for event in ("freeze", "freeze", "uninstall"):
            req = {"application_id": APP, "salon_id": COMPANY, "partner_token": KEY, "event": event}
            self.assertEqual(
                self.client.post(self.hook, req, content_type="application/json").status_code, 200
            )
        c.refresh_from_db()
        other.refresh_from_db()
        self.assertEqual(c.state, "uninstalled")
        self.assertEqual(c.generation, 3)
        self.assertEqual(other.state, "active")

    def test_stale_installer_not_accepted(self):
        status = mock_status(True)
        status["logs"].append(
            {
                "changed_at": "2026-03-01 12:00:00",
                "status_from": "active",
                "status_to": "uninstalled",
                "source": "marketplace",
                "user_id": 4,
            }
        )
        self.assertIsNone(market.current_installer(status, COMPANY, APP))
