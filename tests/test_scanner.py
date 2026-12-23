import json
import shutil
import struct
import subprocess
from pathlib import Path
from unittest import skipUnless

import pypdfium2 as pdf
from django.test import SimpleTestCase
from reportlab.graphics.barcode import createBarcodeDrawing
from reportlab.graphics.shapes import Drawing

from .helpers import Flow


def pixels(kind, value, rotation=0):
    options = dict(value=value, barHeight=60, barWidth=1.6, humanReadable=False, quiet=True)
    if kind == "Standard39":
        options["checksum"] = False
    drawing = createBarcodeDrawing(kind, **options)
    # Ensure unprinted quiet zones on both sides, including the UPC-A bars.
    padded = Drawing(drawing.width + 72, drawing.height + 16)
    drawing.translate(28, 8)
    padded.add(drawing)
    with pdf.PdfDocument(padded.asString("pdf")) as doc:
        page = doc[0]
        bmp = page.render(scale=3, rotation=rotation)
        try:
            return bmp.to_pil().convert("RGBA")
        finally:
            bmp.close()
            page.close()


@skipUnless(shutil.which("node"), "Node required for front end tests")
class Worker(SimpleTestCase):
    def decode(self, kind, value, rotation=0):
        image = pixels(kind, value, rotation)
        data = struct.pack("<II", *image.size) + image.tobytes()
        return json.loads(
            subprocess.run(
                ["node", str(Path(__file__).with_name("decode.cjs"))],
                input=data,
                capture_output=True,
                check=True,
                timeout=5,
            ).stdout
        )

    def test_linear_codes_including_leading_zero_and_reverse(self):
        for kind, src, expected in [
            ("EAN13", "460123456789", "4601234567893"),
            ("EAN8", "1234567", "12345670"),
            ("UPCA", "01234567890", "012345678905"),
            ("Code128", "A-01", "A-01"),
            ("Standard39", "AB-137", "AB-137"),
        ]:
            with self.subTest(kind=kind):
                result = self.decode(kind, src)
                self.assertIsNotNone(result)
                self.assertEqual(result["rawValue"], expected)
        self.assertEqual(self.decode("Code128", "X-52", 180)["rawValue"], "X-52")


class ScannerPages(Flow):
    def test_scanner_on_product_pages_only(self):
        r = self.review()
        for path, fields in [(f"/app/runs/{r.pk}/", 2), ("/app/indexing/", 1), ("/app/labels/", 1)]:
            with self.subTest(path=path):
                res = self.client.get(path)
                self.assertContains(res, 'id="scanner"', count=1)
                self.assertContains(res, "data-scan>", count=fields)
                self.assertContains(res, "scanner.js", count=1)
                self.assertContains(res, "vendor/barcode-reader", count=1)
                self.assertIn("camera=(self)", res.headers["Permissions-Policy"])
                self.assertIn("microphone=()", res.headers["Permissions-Policy"])
                self.assertIn("worker-src 'self'", res.headers["Content-Security-Policy"])
        self.launch(r)
        r = self.cycle()
        self.assertContains(self.client.get(f"/app/runs/{r.pk}/labels/"), "data-scan>")
        for path in ("/app/", "/app/support/", "/app/history/", "/app/profile/"):
            res = self.client.get(path)
            self.assertIn("camera=()", res.headers["Permissions-Policy"])
            self.assertNotContains(res, "scanner.js")
        self.client.logout()
        self.assertIn("camera=()", self.client.get("/app/labels/").headers["Permissions-Policy"])

    def test_scanning_also_finds_catalog_codes_omitted_from_file(self):
        from .helpers import ROWS, book

        r = self.review(raw=book([["A-01", 1450], ["B-02", 1870]], header=["Артикул", "РРЦ"]))
        code = ROWS[1][1]
        rows = self.status(r, q=code)
        self.assertEqual(rows["found"], 1)
        self.assertEqual(rows["rows"][0]["good"], 2)
        self.assertEqual(
            self.client.get(f"/api/runs/{r.pk}/search/", {"q": code}).json()["rows"][0]["id"], 2
        )
        self.assertEqual(self.status(r, q="7777777777777")["found"], 0)
        self.assertFalse(self.api.writes)
