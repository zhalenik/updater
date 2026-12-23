import uuid

from django.test import override_settings

from core import deepseek
from core.models import AIConfig, TokenEntry, TokenOrder

from .helpers import ADMIN, Flow, user


@override_settings(AI_ENABLED=True)
class Tokens(Flow):
    def setUp(self):
        super().setUp()
        self.admin = user(ADMIN, True)
        self.url = f"/system/users/{self.owner.id}/"
        self.order = {"amount": "50", "action": "tokens", "request_id": str(uuid.uuid4()), "agree": "1"}
        self.grant = {"amount": "250", "action": "grant", "request_id": str(uuid.uuid4())}

    def test_user_has_no_grant_and_order_never_charges(self):
        self.assertEqual(self.client.post(self.url, self.grant).status_code, 404)
        for _ in range(2):
            self.assertEqual(self.client.post("/app/billing/", self.order).status_code, 302)
        self.assertEqual(TokenOrder.objects.count(), 1)
        self.assertEqual(
            self.client.post("/app/billing/", {**self.order, "request_id": str(uuid.uuid4())}).status_code,
            409,
        )
        self.assertFalse(TokenEntry.objects.exists())
        self.owner.account.refresh_from_db()
        self.assertEqual(self.owner.account.tokens, 0)
        self.assertContains(self.client.get("/app/billing/"), "ожидает решения")

    def test_grant_and_approve_are_idempotent(self):
        self.client.post("/app/billing/", self.order)
        self.client.force_login(self.admin)
        users = self.client.get("/system/users/", {"status": "tokens"})
        self.assertContains(users, "Заявка на 50")
        self.assertContains(users, "Начислить 50")
        first = {"action": "issue", "request_id": str(uuid.uuid4()), "order": self.order["request_id"]}
        for payload in (first, first, self.grant, self.grant):
            self.assertEqual(self.client.post(self.url, payload).status_code, 302)
        self.assertEqual(
            self.client.post(self.url, {**first, "request_id": str(uuid.uuid4())}).status_code, 409
        )
        self.assertEqual(TokenEntry.objects.count(), 2)
        self.owner.account.refresh_from_db()
        self.assertEqual(self.owner.account.tokens, 300)
        self.assertEqual(TokenOrder.objects.get().state, "granted")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/app/billing/"), "Тестовая заявка")

    def test_order_may_be_withdrawn_before_approval(self):
        self.client.post("/app/billing/", self.order)
        ident = self.order["request_id"]
        self.assertEqual(
            self.client.post("/app/billing/", {"action": "withdraw", "order": ident}).status_code, 302
        )
        self.client.force_login(self.admin)
        self.assertEqual(
            self.client.post(
                self.url, {"action": "issue", "request_id": str(uuid.uuid4()), "order": ident}
            ).status_code,
            409,
        )
        self.assertFalse(TokenEntry.objects.exists())

    def test_owner_can_issue_test_credits_without_changing_role(self):
        self.client.force_login(self.admin)
        url = f"/system/users/{self.admin.id}/"
        self.assertEqual(self.client.post(url, self.grant).status_code, 302)
        self.assertEqual(self.client.post(url, {"action": "block"}).status_code, 403)
        self.admin.account.refresh_from_db()
        self.assertEqual(self.admin.account.available_tokens, 250)

    def test_owner_dashboard_controls_document_mode(self):
        self.client.force_login(self.admin)
        config = deepseek.config()
        self.assertFalse(config.documents)
        self.assertEqual(
            self.client.post(
                "/system/settings/save/",
                {"action": "ai", "documents": "1", "day_cents": "3", "month_cents": "9"},
            ).status_code,
            302,
        )
        self.assertTrue(AIConfig.objects.get(pk=1).documents)
        self.assertTrue(deepseek.enabled("extract"))
        self.assertFalse(deepseek.enabled("support"))

    def test_limits_and_permission(self):
        for amount in ("-1", "1.5", "100001", "100000000000", ""):
            self.assertEqual(
                self.client.post("/app/billing/", {**self.order, "amount": amount}).status_code, 400
            )
        self.assertEqual(self.client.post("/app/billing/", {**self.order, "agree": "0"}).status_code, 400)
        self.assertFalse(TokenOrder.objects.exists())
