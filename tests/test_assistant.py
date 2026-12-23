import json
from datetime import timedelta
from unittest.mock import Mock, patch

import requests
from django.test import override_settings
from django.utils import timezone

from core import assistant, deepseek
from core.models import AIRequest, Mail, Ticket

from .helpers import Flow, user


@override_settings(AI_ENABLED=True, DEEPSEEK_KEY="fake-worker-only")
class SupportAI(Flow):
    def start_chat(self, body="Как напечатать ценники?", channel="assistant"):
        res = self.client.post("/app/support/", {"body": body, "channel": channel})
        self.assertEqual(res.status_code, 302)
        self.ticket = Ticket.objects.get()
        self.path = f"/app/support/{self.ticket.pk}/"
        self.adminpath = f"/system/tickets/{self.ticket.pk}/"

    def test_explicit_chat_consent_redaction_answer_and_handoff(self):
        self.start_chat("Помогите с ценниками. test@example.org, +7 999 123-45-67")
        t = self.ticket
        self.assertIsNotNone(t.ai_consent)
        self.assertEqual(t.route, "pending")
        self.assertFalse(Mail.objects.exists())
        with patch.object(
            deepseek, "invoke", return_value={"answer": "Откройте «Ценники».", "handoff": False}
        ) as fake:
            self.assertTrue(assistant.work())
            question = fake.call_args.args[3][0]["text"]
            self.assertNotIn("test@example", question)
            self.assertNotIn("999", question)
            self.assertNotIn(self.owner.username, str(fake.call_args.args[3]))
        t.refresh_from_db()
        self.assertEqual(t.route, "answered")
        self.assertTrue(t.unread_user)
        self.assertFalse(t.unread_team)
        self.assertTrue(t.messages.last().assistant)
        first = t.messages.first().id
        data = self.client.get(self.path, {"refresh": "1", "since": first}).json()
        self.assertEqual(len(data["messages"]), 1)
        self.assertTrue(data["messages"][0]["assistant"])
        self.assertContains(self.client.get(self.path), "Бот ·")
        self.assertNotContains(self.client.get(self.path), "Позвать сотрудника")
        self.client.post(self.path, {"body": "Оператор, оператор, пожалуйста!"})
        t.refresh_from_db()
        self.assertEqual(t.route, "pending")
        self.assertFalse(Mail.objects.exists())
        self.client.post(self.path, {"body": "Соедините с живым человеком"})
        t.refresh_from_db()
        self.assertEqual(t.route, "escalated")
        self.assertEqual(Mail.objects.count(), 1)
        self.assertTrue(t.unread_team)
        self.client.post(self.path, {"body": "Ещё один вопрос"})
        self.assertFalse(assistant.work())
        self.assertEqual(Mail.objects.count(), 2)
        self.client.force_login(user("+70000000133"))
        self.assertEqual(self.client.get(self.path, {"refresh": "1"}).status_code, 404)
        self.assertEqual(self.client.post(self.adminpath, {"action": "handoff"}).status_code, 404)

    def test_direct_and_urgent_messages_go_to_person(self):
        for body, channel in [
            ("Как изменить размер?", "human"),
            ("Нужен возврат оплаты", "assistant"),
            ("Хочу сообщить об утечке паролей", "assistant"),
            ("Мой пароль 9876", "assistant"),
        ]:
            self.start_chat(body, channel)
            with patch.object(deepseek, "invoke") as model:
                self.assertFalse(assistant.work())
                model.assert_not_called()
            self.assertEqual(Mail.objects.count(), 1)
            self.assertFalse(self.ticket.bot)
            self.ticket.delete()

    def test_staff_reply_wins_while_model_thinks(self):
        self.start_chat()
        staff = user("+70000000155", True)

        def take_over(*a, **kw):
            self.client.force_login(staff)
            self.client.post(self.adminpath, {"body": "Здравствуйте, помогу."})
            return {"answer": "Ответ бота", "handoff": False}

        with patch.object(deepseek, "invoke", side_effect=take_over):
            assistant.work()
        self.assertEqual(self.ticket.messages.count(), 2)
        self.assertFalse(self.ticket.messages.last().assistant)
        self.assertEqual(self.ticket.messages.last().author, staff)
        self.assertFalse(assistant.work())

    def test_model_error_and_unsafe_replies_escalate(self):
        for side in [
            deepseek.AIError("network"),
            {"answer": "Введите https://invalid.example", "handoff": False},
            {"answer": "", "handoff": True},
            {"answer": "Пришлите ваш пароль", "handoff": False},
        ]:
            self.start_chat()
            with patch.object(deepseek, "invoke", side_effect=[side]):
                self.assertTrue(assistant.work())
            self.ticket.refresh_from_db()
            self.assertEqual(self.ticket.route, "escalated")
            self.assertEqual(Mail.objects.count(), 1)
            self.assertFalse(self.ticket.messages.filter(assistant=True).exists())
            self.ticket.delete()

    def test_stalled_chat_and_regular_followups(self):
        self.start_chat()
        t = self.ticket
        t.route = "responding"
        t.bot_started = timezone.now() - timedelta(minutes=4)
        t.save()
        assistant.work()
        t.refresh_from_db()
        self.assertEqual(t.route, "escalated")
        t.delete()
        self.start_chat()
        with patch.object(
            deepseek, "invoke", return_value=dict(handoff=False, answer="Откройте историю.")
        ) as reply:
            for _ in range(3):
                self.assertTrue(assistant.work())
                self.client.post(self.path, {"body": "А что дальше?"})
            self.assertTrue(assistant.work())
            self.assertEqual(reply.call_count, 4)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.route, "answered")
        self.assertFalse(Mail.objects.exists())

    def test_one_button_auto_route_and_second_request(self):
        page = self.client.get("/app/support/")
        self.assertContains(page, "Отправить")
        self.assertNotContains(page, "Спросить AI")
        self.assertNotContains(page, "Написать человеку")
        self.assertNotContains(page, "Позвать сотрудника")
        self.assertContains(page, "support-v2")
        self.client.post("/app/support/", {"body": "Позовите оператора", "notice": "support-v2"})
        t = Ticket.objects.get()
        path = f"/app/support/{t.pk}/"
        self.assertEqual(t.route, "pending")
        self.assertNotContains(self.client.get(path), "Позвать сотрудника")
        with patch.object(deepseek, "invoke", return_value={"handoff": True, "answer": ""}):
            self.assertTrue(assistant.work())
        self.assertTrue(t.messages.last().assistant)
        self.assertIn("помочь", t.messages.last().body)
        self.assertFalse(Mail.objects.exists())
        self.client.post(path, {"body": "Нужна помощь с прайсами"})
        self.client.post(path, {"body": "Мне всё-таки нужен человек, соедините!"})
        t.refresh_from_db()
        self.assertEqual(t.route, "escalated")
        self.assertEqual(Mail.objects.count(), 1)
        self.assertFalse(assistant.work())
        self.assertContains(self.client.get(path), "передано сотруднику")

    def test_person_requests_are_distinct_from_product_questions(self):
        for phrase in (
            "соедините с оператором",
            "оператора",
            "дайте человека",
            "хочу общаться с живым специалистом",
            "позови менеджера",
            "живую поддержку",
            "позовите человека, пожалуйста",
            "не хочу с ботом",
            "передайте сотруднику",
        ):
            self.assertTrue(assistant.wants_person(phrase), phrase)
        for phrase in (
            "сколько человек можно подключить?",
            "оператор связи",
            "не нужен сотрудник",
            "права администратора",
            "Не помогло",
        ):
            self.assertFalse(assistant.wants_person(phrase), phrase)

    def test_staff_wins_if_two_requests_arrive_during_answer(self):
        self.start_chat("Позовите человека")

        def insist(*args, **kwargs):
            self.client.post(self.path, {"body": "Повторяю, мне нужен оператор!"})
            return {"answer": "Неактуальный ответ", "handoff": False}

        with patch.object(deepseek, "invoke", side_effect=insist):
            self.assertTrue(assistant.work())
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.route, "escalated")
        self.assertFalse(self.ticket.messages.filter(assistant=True).exists())
        self.assertEqual(Mail.objects.count(), 1)

    def test_json_request_quota_and_failure_accounting(self):
        def call():
            return deepseek.invoke(self.owner, "support", "JSON", "test", max_tokens=10)

        response = Mock(status_code=200, content=b"{}")
        response.json.return_value = {
            "choices": [{"finish_reason": "stop", "message": {"content": json.dumps({"answer": "ok"})}}],
            "usage": {"prompt_tokens": 50, "completion_tokens": 9},
        }
        with patch("requests.post", return_value=response) as send:
            self.assertEqual(call(), {"answer": "ok"})
            self.assertEqual(send.call_args.args[0], "https://api.deepseek.com/chat/completions")
            self.assertFalse(send.call_args.kwargs["allow_redirects"])
            self.assertNotIn("fake-worker-only", str(send.call_args.kwargs["json"]))
            self.assertEqual(AIRequest.objects.get().units, 26)
            response.json.return_value["choices"][0]["finish_reason"] = "length"
            with self.assertRaises(deepseek.AIError):
                call()
            response.status_code = 429
            with self.assertRaises(deepseek.AIError):
                call()
            send.side_effect = requests.Timeout()
            with self.assertRaises(deepseek.AIError):
                call()
            self.assertEqual(deepseek.usage()["failed"], 3)
            conf = deepseek.config()
            conf.day_cents = 0
            conf.save()
            with self.assertRaisesRegex(deepseek.AIError, "budget"):
                call()
            self.assertEqual(send.call_count, 4)

    def test_staff_budget_only(self):
        body = {"action": "ai", "day_cents": "3", "month_cents": "13", "support": "1"}
        self.assertEqual(self.client.post("/system/settings/save/", body).status_code, 404)
        self.client.force_login(user("+70000000166", True))
        self.assertEqual(self.client.post("/system/settings/save/", body).status_code, 302)
        self.assertEqual(deepseek.config().day_cents, 3)
        self.assertNotContains(self.client.get("/system/settings/"), "fake-worker-only")
        self.assertEqual(
            self.client.post("/system/settings/save/", {**body, "day_cents": "15"}).status_code, 400
        )
