import io
import json
import zipfile
from unittest.mock import patch

from django.test import SimpleTestCase
from openpyxl import load_workbook
from PIL import Image, ImageOps
from pypdf import PdfReader

from core import printcatalog
from core import printlayout as p
from core.models import LabelTemplate, PrintCatalog
from core.security import UserError

from .helpers import Flow, attach, user

EXAMPLE = {
    "name": "Крем для рук, 50 мл",
    "retail": "1990",
    "old": "1199.99",
    "sku": "01003",
    "barcode": "4600000000001",
    "category": "Уход",
    "unit": "шт.",
}


def groups(n=3):
    return [(p.values(EXAMPLE, p.DEFAULT, "Студия"), n)]


class Layout(SimpleTestCase):
    def test_bounds(self):
        for param in [
            {"columns": ["price", "price"]},
            {"columns": [{}]},
            {"dpi": True},
            {"offset": -1},
            {"gap": 100},
            {"sheetWidth": float("inf")},
            {"delimiter": "|"},
        ]:
            with self.assertRaises(UserError):
                p.options(param)
        for override in [
            {"width": 7},
            {"height": 500},
            {"fields": []},
            {"fields": [p.FIELDS] * 21},
            {"fields": [{**p.FIELDS, "font": "../abc"}]},
            {"fields": [{**p.FIELDS, "x": 1.5}]},
            {"currency": "$"},
        ]:
            with self.assertRaises(UserError):
                p.validate({**p.DEFAULT, **override})
        with self.assertRaises(UserError):
            p.arrangement(p.DEFAULT, p.options({"paper": "custom", "sheetWidth": 18}))
        with self.assertRaises(UserError):
            p.arrangement(p.DEFAULT, p.options({"paper": "a6", "offset": 5000}))
        with self.assertRaises(UserError):
            p.thermal(groups(), {**p.DEFAULT, "width": 210, "height": 297}, p.options({"dpi": 600}), "png")

    def test_roll_and_offset_first_sheet(self):
        raw = p.pdf(groups(), p.DEFAULT, p.options({}))
        roll = PdfReader(io.BytesIO(raw))
        self.assertEqual(len(roll.pages), 3)
        self.assertAlmostEqual(float(roll.pages[0].mediabox.width) * 25.4 / 72, 30, places=4)
        self.assertIn("1990", roll.pages[0].extract_text())
        opt = p.options({"paper": "a4", "landscape": True, "marginX": 3, "gapY": 3, "outline": True})
        sw, sh, nx, ny, *_ = p.arrangement(p.DEFAULT, opt)
        self.assertEqual((sw, sh), (297, 210))
        opt["offset"] = nx * ny - 1
        doc = PdfReader(io.BytesIO(p.pdf(groups(2), p.DEFAULT, opt)))
        self.assertEqual(len(doc.pages), 2)
        for pg in doc.pages:
            self.assertAlmostEqual(float(pg.mediabox.height) * 25.4 / 72, 210, places=4)
            self.assertIn("1990", pg.extract_text())

    def test_raster_dimensions_glyph_height_and_copies(self):
        row = groups()[0][0]
        im = p.raster(p.DEFAULT, row, 600)
        self.assertEqual(im.size, (709, 236))
        edges = (
            ImageOps.invert(im.convert("L"))
            .crop((0, 0, 490, 236))
            .point(lambda px: 255 if px > 127 else 0)
            .getbbox()
        )
        self.assertAlmostEqual((edges[3] - edges[1]) * 25.4 / 600, 7, delta=0.13)
        opt = p.options({})
        z = zipfile.ZipFile(io.BytesIO(p.thermal(groups(), p.DEFAULT, opt, "png")))
        self.assertEqual(z.namelist(), ["label-0001-x3.png"])
        self.assertEqual(Image.open(io.BytesIO(z.read(z.namelist()[0]))).size, (240, 80))
        zebra = p.thermal(groups(), p.DEFAULT, opt, "zpl")
        self.assertIn(b"^GFA,2400,2400,30,", zebra)
        self.assertIn(b"^PQ3^XZ", zebra)
        tsc = p.thermal(groups(), p.DEFAULT, opt, "tspl")
        self.assertIn(b"BITMAP 0,0,30,80,0,", tsc)
        self.assertEqual(len(tsc.split(b"0,30,80,0,")[1].split(b"\r\nPRINT 1,3")[0]), 2400)

    def test_cyrillic_fonts_and_codes(self):
        for k in (*p.FONTS, "qr", "bars", "text"):
            for bold in (True, False):
                kind = "name" if k in p.FONTS else k
                font = k if k in p.FONTS else "inter"
                field = {
                    **p.FIELDS,
                    "kind": kind,
                    "font": font,
                    "bold": bold,
                    "text": "Подарок" if k == "text" else "",
                }
                layout = p.validate({**p.DEFAULT, "fields": [field]})
                im = p.raster(layout, groups()[0][0], 203)
                self.assertIsNotNone(ImageOps.invert(im.convert("L")).getbbox())
        with self.assertRaises(UserError):
            p.pdf(
                [({"barcode": "Я"}, 1)],
                {**p.DEFAULT, "fields": [{**p.FIELDS, "kind": "bars"}]},
                p.options({}),
            )

    def test_table_preserves_identifiers_and_neutralizes_formulas(self):
        rows = groups()
        rows[0][0]["name"] = "=TEST(1)"
        opt = p.options(
            {"columns": ["price", "sku", "name"], "repeat": False, "numeric": True, "delimiter": "\t"}
        )
        book = load_workbook(io.BytesIO(p.table(rows, p.DEFAULT, opt, "xlsx")))
        self.assertEqual(book.active["C2"].data_type, "s")
        self.assertEqual(list(book.active.values)[1], (1990, "01003", "=TEST(1)", 3))
        self.assertIn('"01003"\t"\'=TEST(1)"', p.table(rows, p.DEFAULT, opt, "csv").decode("utf-8-sig"))


class CatalogLabels(Flow):
    def catalog(self):
        res = self.client.post("/api/labels/catalog/", {"branch": self.conn.id})
        self.assertEqual(res.json()["state"], "queued")
        with patch.object(printcatalog.API, "for_connection", return_value=self.api):
            self.assertTrue(printcatalog.work())
        ready = self.client.get("/api/labels/status/", {"branch": self.conn.id}).json()
        self.assertEqual(ready["state"], "ready", ready.get("message"))
        return ready

    def test_manual_snapshot_and_refresh(self):
        self.assertContains(self.client.get("/app/labels/"), "Настроить экспорт")
        self.api.rights.update(storages_limited_access=True, storages_ids=[11])
        snap = self.catalog()
        self.assertEqual(list(snap["items"][0]["balances"]), ["11"])
        self.assertNotIn(b"A-01", bytes(PrintCatalog.objects.get().snapshot))
        body = {
            "catalog": snap["token"],
            "counts": "[[2,2],[1,1]]",
            "format": "niimbot",
            "retail": "999999",
        }

        def post(**kw):
            return self.client.post("/app/labels/", {**body, **kw})

        self.assertEqual(
            list(load_workbook(io.BytesIO(post().content)).active.values),
            [("Цена",), ("1850р.",), ("1850р.",), ("1390р.",)],
        )
        self.assertEqual(post(counts="[[3,1]]").status_code, 400)
        see = post(format="print")
        self.assertIn("inline", see["Content-Disposition"])
        self.assertEqual(see.content[:5], b"%PDF-")
        self.assertEqual(post(format="nonsense").status_code, 400)
        self.assertFalse(self.api.writes)
        self.client.post("/api/labels/catalog/", {"branch": self.conn.id, "force": "1"})
        self.assertEqual(post().status_code, 409)
        other = user("+70000000321")
        attach(other)
        self.client.force_login(other)
        self.assertEqual(post().status_code, 409)
        self.assertEqual(self.client.get("/api/labels/status/", {"branch": self.conn.id}).status_code, 409)

    def test_owner_only_templates_and_preview(self):
        path = "/api/labels/templates/"
        defaults = {
            "name": "Полка",
            "layout": json.dumps(p.DEFAULT),
            "params": '{"paper":"a4"}',
            "format": "pdf",
        }

        def submit(**kw):
            return self.client.post(path, {**defaults, **kw})

        response = submit()
        pk = response.json()["selected"]
        self.assertEqual(submit().status_code, 400)
        self.assertEqual(submit(id=pk, name="Новый").json()["selected"], pk)
        self.assertEqual(submit(id=pk, layout="{}").status_code, 400)
        self.assertEqual(LabelTemplate.objects.count(), 1)
        preview = self.client.post("/api/labels/preview/", {**defaults, "example": json.dumps(EXAMPLE)})
        self.assertEqual(preview["Content-Type"], "image/png")
        self.assertEqual(Image.open(io.BytesIO(preview.content)).size, (709, 236))
        self.client.force_login(user("+70000000322"))
        self.assertEqual(submit(id=pk, action="delete").status_code, 404)
        self.assertEqual(submit(id=pk).status_code, 404)
        self.assertEqual(self.client.get("/app/labels/").context["presets"], [])
        self.client.force_login(self.owner)
        self.assertEqual(submit(id=pk, action="delete").status_code, 200)
        self.assertFalse(LabelTemplate.objects.exists())
