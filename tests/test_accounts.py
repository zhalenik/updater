from datetime import datetime, timedelta
from unittest.mock import Mock, patch
from uuid import uuid4

from django.contrib.auth.models import User
from django.core import mail
from django.core.management import call_command
from django.test import Client, TransactionTestCase, override_settings
from django.utils import timezone

from core import identity, support
from core.models import Acceptance, Account, Challenge, Configuration, Event, Mail, Payment, Ticket
from core.security import UserError, unseal
from core.views import month_later

from .helpers import ADMIN, USER, Flow, Offline, attach, user


def success(value):
    return Mock(status_code=200, json=Mock(return_value=value))


class Registration(Offline):
    def begin(self, phone=USER, **extra):
        page = self.client.get("/register/")
        form = {
            "phone": phone,
            "terms": "1",
            "consent": "1",
            "versions": page.context["versions"],
            "smart-token": "ok",
        }
        return self.client.post("/register/", {**form, **extra})

    def test_https_native_forms_have_same_origin_and_strict_csrf(self):
        client = Client(enforce_csrf_checks=True)
        for endpoint in ("/register/", "/login/"):
            page = client.get(endpoint, secure=True)
            self.assertEqual(page.headers["Referrer-Policy"], "same-origin")
            payload = {"phone": "123", "csrfmiddlewaretoken": str(page.context["csrf_token"])}
            for kw in (
                dict(HTTP_ORIGIN="https://testserver"),
                dict(HTTP_REFERER="https://testserver" + endpoint),
            ):
                self.assertContains(client.post(endpoint, payload, secure=True, **kw), "Введите телефон")
            for origin in ("null", "https://foreign.test"):
                error = client.post(endpoint, payload, secure=True, HTTP_ORIGIN=origin)
                self.assertContains(error, 'href="' + endpoint + '"', status_code=403)
            self.assertEqual(
                client.post(endpoint, {}, secure=True, HTTP_ORIGIN="https://testserver").status_code, 403
            )
        self.assertFalse(Challenge.objects.exists())

    def test_requires_consents_smartcaptcha_and_gatebot(self):
        for inputs in (dict(terms="0"), dict(consent="0"), dict(versions="old")):
            self.assertContains(self.begin(**inputs), "согласия")
        with patch(
            "core.identity.requests.post", return_value=success({"status": "ok", "host": "foreign.test"})
        ):
            self.assertContains(self.begin(), "Пройдите проверку")
        with patch(
            "core.identity.requests.post",
            side_effect=[success({"status": "ok", "host": "updater.zhvakin.space"}), success("256678")],
        ) as call:
            response = self.begin()
        self.assertRedirects(response, "/register/")
        self.assertTrue(call.call_args_list[0].args[0].endswith("/validate"))
        self.assertTrue(call.call_args_list[1].args[0].endswith("/api/v1/codes/sms"))
        self.assertIn("{code}", call.call_args.kwargs["json"]["template"])
        self.assertFalse(User.objects.exists())
        pending = self.client.session["verification"].copy()
        self.assertNotEqual(Challenge.objects.get().proof, "256678")
        self.assertNotIn("256678", str(pending))
        self.assertContains(self.client.post("/register/", {"otp": "432100"}), "Код неверный")
        self.assertRedirects(self.client.post("/register/", {"otp": "256678"}), "/app/")
        self.assertIsNone(identity.confirm(pending, "256678"))
        self.assertEqual(Acceptance.objects.count(), 3)
        new = User.objects.get()
        self.assertFalse(new.has_usable_password())
        self.assertTrue(new.account.trial)
        self.assertFalse(new.is_superuser)
        self.assertTrue(Challenge.objects.get().used)
        self.assertEqual(Challenge.objects.get().proof, "")
        self.assertNotIn(USER, str(Challenge.objects.get().__dict__))
        self.assertNotIn("256678", str(list(Event.objects.values_list("details", flat=True))))
        self.assertEqual(self.client.get("/system/").status_code, 404)
        for doc in Acceptance.objects.all():
            self.assertEqual(
                self.client.get(f"/legal/{doc.document}/", {"version": doc.version}).status_code, 200
            )
        self.assertRedirects(self.client.post("/logout/"), "/")
        self.assertEqual(self.client.get("/logout/").status_code, 405)

    @patch("core.identity.captcha", return_value=True)
    @patch("core.identity.send_code", return_value="234567")
    def test_lockout_resend_limits_and_expiry(self, send, verify):
        self.begin()
        other = Client()
        self.assertContains(
            other.post(
                "/register/",
                {
                    "terms": "1",
                    "consent": "1",
                    "versions": self.client.get("/register/").context["versions"],
                    "phone": USER,
                },
            ),
            "Слишком много",
        )
        self.assertEqual(send.call_count, 1)
        for _ in range(5):
            self.client.post("/register/", {"otp": "111111"})
        self.assertContains(self.client.post("/register/", {"otp": "234567"}), "Код неверный")
        self.assertTrue(Challenge.objects.get().used)
        self.assertFalse(User.objects.exists())
        other = Client()
        user(ADMIN)
        self.assertEqual(other.post("/login/", {"phone": ADMIN}).status_code, 302)
        Challenge.objects.update(created=timezone.now() - timedelta(minutes=6))
        self.assertContains(other.post("/login/", {"otp": "234567"}), "Код неверный")

    def test_bootstrap_owner_requires_sms(self):
        with (
            patch("core.identity.captcha", return_value=True),
            patch("core.identity.send_code", return_value="333777"),
        ):
            self.begin(ADMIN)
        self.assertFalse(User.objects.exists())
        self.client.post("/register/", {"otp": "333777"})
        self.assertTrue(User.objects.get().is_superuser)
        self.assertEqual(self.client.get("/system/").status_code, 200)

    def test_phone_normalization(self):
        self.assertEqual(identity.phone("8(900) 000-00-01"), "+79000000001")
        self.assertEqual(identity.phone("900 000-00-01"), "+79000000001")
        for value in ("not a phone", "1234", "++9", "+7000000000000"):
            with self.assertRaises(UserError):
                identity.phone(value)


@override_settings(PARSER_URL="")
class Readiness(TransactionTestCase):
    # The worker closes old connections. Run with production autocommit semantics.
    def test_worker_and_parser(self):
        self.assertEqual(self.client.get("/health/").status_code, 200)
        self.assertEqual(self.client.get("/ready/").status_code, 503)
        call_command("process", once=True)
        call_command("process", once=True, mail=True)
        self.assertEqual(self.client.get("/ready/").status_code, 200)
        with (
            override_settings(PARSER_URL="http://parser.invalid:8081"),
            patch("requests.get", return_value=Mock(status_code=503)),
        ):
            self.assertEqual(self.client.get("/ready/").status_code, 503)


class Pages(Offline):
    def test_public_and_private(self):
        for path in ("/", "/register/", "/login/", "/legal/policy/", "/legal/terms/", "/legal/consent/"):
            page = self.client.get(path)
            self.assertEqual(page.status_code, 200)
            self.assertIn("frame-ancestors 'none'", page["Content-Security-Policy"])
            self.assertIn("no-store", page["Cache-Control"])
            self.assertNotContains(page, "challenge-test")

        self.assertEqual(self.client.get("/app/").status_code, 302)
        u = user()
        self.client.force_login(u)
        self.assertEqual(self.client.get("/app/").status_code, 200)
        attach(u)
        for page in ("", "connections/", "history/", "billing/", "profile/", "receipt/", "support/"):
            output = self.client.get("/app/" + page)
            self.assertEqual(output.status_code, 200)
            self.assertNotContains(output, "test-session-token")
            self.assertNotContains(output, "unit-test-issuer")
        self.assertEqual(self.client.get("/system/users/").status_code, 404)
        self.client.force_login(user(ADMIN, True))
        for page in ("", "users/", "logs/", "runs/", "tickets/", "settings/"):
            output = self.client.get("/system/" + page)
            self.assertEqual(output.status_code, 200)
            self.assertNotContains(output, "unit-test-issuer")
            self.assertNotContains(output, "test-sms-only")

    def test_permissions_secrets(self):
        u = user()
        self.client.force_login(u)
        path = "/system/settings/save/"
        new = "issuer-synthetic-secret-v1"
        self.assertEqual(self.client.post(path, {"YC_PARTNER": new}).status_code, 404)
        self.client.force_login(user(ADMIN, True))
        self.assertEqual(
            self.client.post(path, {"YC_MARKET_URL": "https://other.invalid/app"}).status_code, 400
        )
        self.assertRedirects(self.client.post(path, {"YC_PARTNER": new}), "/system/settings/")
        data = Configuration.objects.get().value
        self.assertNotIn(new.encode(), data)
        self.assertEqual(unseal(data, "yclients")["YC_PARTNER"], new)
        for page in ("settings", "logs"):
            self.assertNotContains(self.client.get("/system/" + page + "/"), new)
        self.client.post(f"/system/users/{u.pk}/", {"action": "block"})
        u.refresh_from_db()
        self.assertFalse(u.is_active)
        self.client.post(f"/system/users/{u.pk}/", {"action": "restore"})
        u.refresh_from_db()
        self.assertTrue(u.is_active)


class BillingAndSupport(Flow):
    def test_calendar_month_and_idempotency(self):
        when = timezone.make_aware(datetime(2024, 1, 31, 9))
        self.assertEqual(month_later(when).day, 29)
        Account.objects.filter(user=self.owner).update(until=timezone.now() - timedelta(hours=1))
        self.assertEqual(self.upload().status_code, 403)
        path = "/app/billing/"
        req = str(uuid4())
        self.assertEqual(self.client.post(path, {"request_id": req}).status_code, 400)
        for _ in range(2):
            self.assertEqual(self.client.post(path, {"request_id": req, "agree": "1"}).status_code, 302)
        self.assertEqual(Payment.objects.count(), 1)
        account = Account.objects.get(user=self.owner)
        self.assertTrue(account.allowed)
        self.assertFalse(account.trial)
        self.assertEqual(self.upload().status_code, 201)

    @override_settings(DEFAULT_FROM_EMAIL="noreply@example.invalid")
    def test_private_threads_and_delivery(self):
        r = self.review()
        body = "<script>invalid</script> & текст"
        self.client.post("/app/support/", {"subject": "Вопрос", "body": body, "run": str(r.pk)})
        t = Ticket.objects.get()
        self.assertTrue(t.unread_team)
        self.assertEqual(t.run, r)
        self.assertEqual(Mail.objects.get().state, "queued")
        self.assertTrue(support.deliver())
        self.assertFalse(support.deliver())
        self.assertEqual(mail.outbox[0].to, ["owner@example.invalid"])
        self.assertIn(str(t.pk), mail.outbox[0].body)
        self.assertNotIn(USER, mail.outbox[0].body)
        self.assertEqual(Mail.objects.get().state, "sent")
        staff = f"/system/tickets/{t.pk}/"
        inbox = f"/app/support/{t.pk}/"
        self.assertNotContains(self.client.get(inbox), body)
        self.assertEqual(self.client.get(staff).status_code, 404)
        self.client.force_login(user(ADMIN, True))
        self.assertEqual(self.client.get(inbox).status_code, 404)
        self.assertEqual(self.client.get(staff).status_code, 200)
        self.assertRedirects(self.client.post(staff, {"body": "Проверили"}), staff)
        self.client.post(staff, {"action": "close"})
        t.refresh_from_db()
        self.assertTrue(t.closed)
        self.assertTrue(t.unread_user)
        self.client.force_login(self.owner)
        self.assertContains(self.client.get(inbox), "Проверили")
        self.assertEqual(self.client.post(inbox, {"body": "hi"}).status_code, 400)
        self.assertEqual(Mail.objects.count(), 1)

    @override_settings(EMAIL_HOST="")
    def test_mail_failures_queued(self):
        self.client.post("/app/support/", {"body": "Не загружается таблица"})
        self.assertTrue(support.deliver())
        self.assertEqual(Mail.objects.get().state, "queued")
        self.assertEqual(Mail.objects.get().attempts, 1)
        self.assertTrue(Event.objects.filter(code="smtp.error").exists())
