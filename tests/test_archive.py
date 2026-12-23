from datetime import timedelta

from django.utils import timezone

from core import archive, jobs
from core.models import Original
from core.security import UserError

from .helpers import ADMIN, Flow, book, user


class Archive(Flow):
    def test_roundtrip_and_owner(self):
        raw = book()
        r = self.review(raw=raw)
        self.assertEqual(archive.policy().days, 365)
        self.assertEqual(archive.policy().megabytes, 12)
        record = Original.objects.get()
        self.assertNotIn(raw[:80], bytes(record.ciphertext))
        self.launch(r)
        r = self.cycle()
        self.assertTrue(self.status(r)["archive"])
        download = f"/app/runs/{r.id}/original/"
        path = f"/api/runs/{r.id}/source/"
        self.assertEqual(self.client.get(path).status_code, 200)
        result = self.client.get(download)
        self.assertIn("attachment", result.headers["Content-Disposition"])
        self.assertEqual(result.content, raw)
        self.client.force_login(user(ADMIN, True))
        self.assertEqual(self.client.get(download).status_code, 404)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.post(download, {"action": "erase"}).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.post(download, {"action": "erase"}).status_code, 302)
        self.assertEqual(self.client.get(download).status_code, 409)
        self.assertFalse(Original.objects.exists())
        self.assertTrue(r.lines.exists())

    def test_denies_invalid_and_opt_out(self):
        self.assertEqual(self.upload(raw=b"bad").status_code, 422)
        self.assertEqual(self.upload(no_archive="1").status_code, 201)
        self.assertFalse(Original.objects.exists())
        self.cycle()
        original = self.review()
        Original.objects.update(ciphertext=b"damaged")
        with self.assertRaises(UserError):
            archive.read(original)

    def test_lifetime_and_size_settings(self):
        r = self.review()
        self.assertEqual(
            self.client.post(
                "/system/settings/save/", {"action": "files", "megabytes": "1", "days": "0"}
            ).status_code,
            404,
        )
        self.client.force_login(user(ADMIN, True))
        for size, days in (
            ("100", "1"),
            ("1", "-1"),
            ("1.2", "30"),
            ("12", "1e2"),
            ("0", "2"),
            ("12", "3651"),
        ):
            self.assertEqual(
                self.client.post(
                    "/system/settings/save/", {"action": "files", "megabytes": size, "days": days}
                ).status_code,
                400,
            )
        self.assertEqual(
            self.client.post(
                "/system/settings/save/", {"action": "files", "megabytes": "1", "days": "0"}
            ).status_code,
            302,
        )
        self.assertContains(self.client.get("/system/settings/"), "Файлы и хранение")
        self.client.force_login(self.owner)
        self.assertContains(self.client.get("/app/"), 'data-limit="1"')
        self.assertIsNone(archive.until(r))
        jobs.clean()
        self.assertFalse(Original.objects.exists())
        self.assertEqual(self.upload(raw=b"x" * (1024 * 1024 + 100000)).status_code, 413)
        self.assertEqual(self.upload().status_code, 201)
        self.assertFalse(Original.objects.exists())

    def test_shorter_retention_and_history(self):
        r = self.review()
        self.edit(r, "skip", id=r.lines.first().pk)
        self.post(r, "cancel")
        self.assertTrue(archive.until(r))
        r.created = timezone.now() - timedelta(days=4)
        r.save()
        archive.apply_policy("2", "20")
        self.assertIsNone(archive.until(r))
        jobs.clean()
        self.assertFalse(Original.objects.exists())
