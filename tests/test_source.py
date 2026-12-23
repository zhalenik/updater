from datetime import datetime

from django.utils import timezone
from openpyxl import Workbook

from .helpers import HEADER, ROWS, Flow, book, save, user


class SourcePreview(Flow):
    def source(self, r, **params):
        return self.client.get(f"/api/runs/{r.pk}/source/", params)

    def test_paginated_source_independent_of_edits(self):
        r = self.review(
            raw=book(
                rows=[*ROWS] + [[f"ID{i}", None, f"Товар {i}", 101, 300] for i in range(120)],
                other=[ROWS[0]],
            )
        )
        first = r.lines.first()
        self.edit(r, "link", id=first.pk, good=1, retail="1599")
        page = self.source(r).json()
        self.assertEqual(page["sheets"], ["Прайс", "Ещё"])
        self.assertEqual(page["pages"], 2)
        self.assertEqual(page["rows"][1][1]["4"], ROWS[0][4])
        self.assertEqual(page["columns"], list("ABCDEF"))
        self.assertEqual(self.source(r, at=102).json()["page"], 2)
        self.assertEqual(self.source(r, q="товар 119").json()["found"], 1)
        self.assertEqual(self.source(r, sheet=1).json()["count"], 2)
        self.assertEqual(self.source(r, sheet=3).status_code, 400)
        self.assertEqual(self.source(r, at=-1).status_code, 400)
        self.edit(r, "pricing", pricing=dict(source="markup", percent="100"))
        r = self.cycle()
        self.assertEqual(self.source(r).json()["rows"], page["rows"])
        self.launch(r)
        self.assertEqual(self.source(r).status_code, 409)

    def test_merge_and_formula_inspection_with_ownership_and_expiry(self):
        wb = Workbook()
        sh = wb.active
        sh.append(["Документ", None, None, datetime(2025, 2, 10)])
        sh.merge_cells("A1:C1")
        sh.append(HEADER)
        sh.append(ROWS[0])
        sh.append(ROWS[1])
        sh["E4"] = "=D4*2"
        r = self.review(raw=save(wb))
        out = self.source(r).json()
        self.assertIn([1, 0, 1, 2], out["merges"])
        self.assertEqual(out["rows"][0][1]["3"], "10.02.2025")
        self.assertEqual(out["formulas"]["4"]["4"], "=D4*2")
        self.assertIn("⚠", out["rows"][-1][1]["4"])
        self.client.force_login(user("+70000000006"))
        self.assertEqual(self.source(r).status_code, 404)
        self.client.force_login(self.owner)
        r.expires = timezone.now()
        r.save()
        self.assertEqual(self.source(r).status_code, 409)

    def test_numeric_sort_keeps_headers_and_finds_original_rows(self):
        rows = [[str(k), "", f"Группа {k}", str(k), k + 90] for k in range(1, 111)]
        rows[0][3] = "1 234,50 ₽"
        rows[1][3] = ""
        rows[2][3] = "17,25"
        r = self.review(raw=book(rows=rows))
        data = self.source(r, sort="3", header="1", direction="desc").json()
        self.assertEqual([x[0] for x in data["rows"][:3]], [1, 2, 111])
        data = self.source(r, sort="3", header="1", direction="asc").json()
        self.assertEqual(data["rows"][1][0], 5)
        data = self.source(r, sort="3", header="1", at=2).json()
        self.assertEqual(data["page"], 2)
        self.assertEqual(data["rows"][-1][0], 3)
        data = self.source(r, sample=1, sort="2", direction="desc", header=1).json()
        self.assertEqual(len(data["rows"]), 8)
        self.assertEqual(data["rows"][1][0], 111)
        self.assertEqual(self.source(r, sort="-1").status_code, 400)
        self.assertEqual(self.source(r).json()["rows"][1][0], 2)
        self.assertEqual(r.lines.first().row, 2)
