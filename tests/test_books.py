from datetime import date
from io import BytesIO
from unittest.mock import patch
from zipfile import ZIP_DEFLATED, ZipFile

import xlwt
from django.test import SimpleTestCase
from openpyxl import Workbook

from catalog.books import parse
from catalog.limits import MAX_BYTES, InvalidWorkbook
from catalog.matching import Index, extract, guess, parse_values, validate_mapping
from catalog.numbers import key, number

from .helpers import HEADER, ROWS, DemoCatalog, book, save


def replace_parts(data, **extra):
    result = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(result, "w", compression=ZIP_DEFLATED) as out:
        for name in original.namelist():
            if name not in extra:
                out.writestr(name, original.read(name))
        for name, value in extra.items():
            out.writestr(name, value)
    return result.getvalue()


class Tables(SimpleTestCase):
    def test_total_in_product_names_and_summary_rows(self):
        names = [
            "Total repair shampoo",
            "Total care 200",
            "Total",
            "Total amount",
            "Total: 3300",
            "Subtotal",
            "Итого к оплате",
        ]
        rows = [[n, {"0": str(n), "1": name, "2": "500"}] for n, name in enumerate(names, 1)]
        spec = {"header": 0, "mapping": {"sku": "0", "title": "1", "buy": "2"}}
        self.assertEqual(list(dict(extract({"rows": rows}, spec, "price"))), [1, 2])

    def test_decimals_and_codes(self):
        for v in (
            "1 234,50 руб.",
            "1 234.50",
            "₽ 1’234,50",
            "1.234,50 ₽",
            "1,234.50",
            "1 234,50 р.",
            "'1234,5",
            "RUB 1234.50",
        ):
            self.assertEqual(number(v), "1234.5", v)
        for v in (
            "-10",
            "1 2",
            "12 руб. 30",
            "0",
            False,
            "3.14159",
            "0,001",
            "1,000",
            "1e10",
            "NaN",
            "-Infinity",
            "12%",
            "1234567890",
            "1,000.4.0",
            "9 / 3",
            "⚠ Ошибка Excel",
            "100-200",
        ):
            self.assertIsNone(number(v), v)
        self.assertEqual(number("0,125 кг", True), "0.125")
        self.assertEqual(number("1,000", True), "1")
        self.assertEqual(key("  000042.0", "sku"), "000042")
        self.assertEqual(key("4,600000000001e+12", "barcode"), "4600000000001")
        self.assertEqual(key("4600-000 000001", "barcode"), "4600000000001")
        self.assertNotEqual(key("00042", "sku"), key("42", "sku"))
        self.assertEqual(key("ШЁЛК   250 мл", "title"), "шелк 250 мл")
        self.assertNotEqual(key("1.5 л", "title"), key("15 л", "title"))

    def test_merged_headers_numbers_and_junk(self):
        wb = Workbook()
        s = wb.active
        s["B1"] = "Прайс-лист с 1 января"
        s.merge_cells("B1:H1")
        s.append(["Артикул", "Наименование", "Цены"])
        s.append([None, None, "Оптовая", "Розничная"])
        for region in ("A2:A3", "B2:B3", "C2:D2"):
            s.merge_cells(region)
        s.append([42, "Товар 1", "1 250,00", 1750])
        s["A4"].number_format = "000000"
        s.append(["Итого", None, None, 10000])
        s["IV65535"].number_format = "0"
        wb.create_sheet("Расчёты").sheet_state = "hidden"
        result = parse(save(wb), "xlsx")
        self.assertEqual(len(result["sheets"]), 1)
        self.assertIn("Скрытые листы", " ".join(result["notes"]))
        tab = result["sheets"][0]
        self.assertEqual(tab["width"], 4)
        spec = guess(tab, Index([]), "price")
        self.assertEqual(spec["header"], 3)
        self.assertEqual(spec["mapping"], dict(sku="0", title="1", buy="2", retail="3"))
        self.assertFalse(spec["uncertain"])
        rows = list(extract(tab, spec, "price"))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][1]["sku"], "000042")
        self.assertEqual(parse_values(rows[0][1], "price"), ({"buy": "1250", "retail": "1750"}, []))

    def test_legacy_xls_keeps_leading_zeros(self):
        wb = xlwt.Workbook()
        s = wb.add_sheet("Прайс")
        s.write_merge(0, 0, 0, 3, "Поставщик")
        for i, k in enumerate(HEADER):
            s.write(2, i, k)
        s.write(3, 0, 42, xlwt.easyxf(num_format_str="000000"))
        for i, value in enumerate(ROWS[0][1:], 1):
            s.write(3, i, value)
        b = BytesIO()
        wb.save(b)
        tab = parse(b.getvalue(), "xls")["sheets"][0]
        spec = guess(tab, Index([]), "receipt")
        self.assertFalse(spec["uncertain"])
        self.assertEqual(tab["rows"][-1][1]["0"], "000042")
        self.assertEqual(tab["merges"][0], [1, 0, 1, 3])

    def test_dates_percent_and_error_formula_not_price(self):
        wb = Workbook()
        s = wb.active
        s.append([date(2025, 1, 1), 0.25, "=1+1", "#DIV/0!"])
        s["B1"].number_format = "0.00%"
        result = parse(save(wb), "xlsx")
        for v in result["sheets"][0]["rows"][0][1].values():
            self.assertIsNone(number(v))
        self.assertIn("Формулы", " ".join(result["notes"]))
        prices, errors = parse_values({"buy": "⚠ Нет результата формулы", "retail": "1050"}, "price")
        self.assertEqual(prices, {"retail": "1050"})
        self.assertTrue(errors)

    def test_active_content_xml_and_format_rejected(self):
        data = book()
        for bad in (
            b"",
            b"<!doctype html>",
            b"%PDF",
            b"PK\x03\x04",
            b"\0" * (MAX_BYTES + 1),
            book([["X", "=WEBSERVICE(A1)"]]),
            replace_parts(data, **{"xl/vbaProject.bin": b"macro"}),
            replace_parts(data, **{"xl/embeddings/file.xml": b"payload"}),
            replace_parts(data, **{"../x": b"a"}),
            replace_parts(data, **{"xl/worksheets/sheet1.xml": b"<!DOCTYPE book><book/>"}),
            replace_parts(data, **{"xl/data.xml": b" " * 1100000}),
        ):
            with self.assertRaises(InvalidWorkbook):
                parse(bad, "xlsx")
        for ext in ("xls", "xlsm", "csv", "zip", "html"):
            with self.assertRaises(InvalidWorkbook):
                parse(data, ext)

    def test_bounded_data(self):
        for n in ("MAX_CELLS", "MAX_ROWS", "MAX_COLUMNS"):
            with patch("catalog.books." + n, 1), self.assertRaises(InvalidWorkbook):
                parse(book(), "xlsx")
        with self.assertRaises(InvalidWorkbook):
            parse(book([], header=None), "xlsx")

    def test_identity_conflicts_not_silent(self):
        goods = DemoCatalog().catalog()
        i = Index(goods)
        self.assertTrue(i.find({"title": goods[0]["title"]})[-1])
        self.assertTrue(i.find({"sku": "A-01", "barcode": "0123456789"})[-1])
        self.assertEqual(i.find({"sku": "A-01", "barcode": goods[1]["barcode"]})[1], "conflict")
        dup = Index([*goods, {**goods[0], "id": 3}])
        self.assertIsNone(dup.find({"barcode": goods[0]["barcode"]})[0])

    def test_missing_header_and_inconsistent_columns(self):
        tab = parse(book(header=None), "xlsx")["sheets"][0]
        spec = guess(tab, Index(DemoCatalog().catalog()), "price")
        self.assertTrue(spec["uncertain"])
        self.assertIn("sku", spec["mapping"])
        for m in (
            {"sku": "0"},
            {"title": "80", "buy": "1"},
            {"qty": "0", "buy": "0"},
            {"title": "1", "buy": "1"},
        ):
            with self.assertRaises(ValueError):
                validate_mapping(tab, {"mapping": m}, "price")
        self.assertTrue(parse_values({"qty": "2", "buy": ""}, "receipt")[1])
        self.assertEqual(parse_values({"retail": "0", "buy": "250"}, "price"), ({"buy": "250"}, []))

    def test_generic_prices_use_catalogue_to_distinguish_cost(self):
        rows = [[f"K{k}", 120 + k] for k in range(10)]
        goods = [dict(id=k, sku=r[0], buy=str(r[1] - 1), retail="280") for k, r in enumerate(rows)]
        tab = parse(book(rows, ["Артикул", "Цена руб."]), "xlsx")["sheets"][0]
        self.assertIn("retail", guess(tab, Index([]), "price")["uncertain"])
        self.assertEqual(guess(tab, Index(goods), "price")["mapping"], {"sku": "0", "buy": "1"})

    def test_shared_formula_markup_and_rounding_are_different_roles(self):
        data = book(
            [
                [f"ST-{i}", 1, "Товар " + str(i), "100 мл", 100 * i, 170 * i, None, 170 * i]
                for i in range(1, 8)
            ],
            header=None,
        )
        path = "xl/worksheets/sheet1.xml"
        with ZipFile(BytesIO(data)) as z:
            xml = z.read(path).decode()
        for i in range(1, 8):
            for col, group, formula in (("F", 0, "E1+(E1*70%)"), ("H", 1, "MROUND(F1,10)")):
                fragment = f'<c r="{col}{i}" t="n">'
                fx = (
                    f'<f t="shared" si="{group}"/>'
                    if i > 1
                    else f'<f t="shared" ref="{col}1:{col}7" si="{group}">{formula}</f>'
                )
                xml = xml.replace(fragment, fragment + fx)
        tab = parse(replace_parts(data, **{path: xml.encode()}), "xlsx")["sheets"][0]
        self.assertEqual(tab["relations"]["4:5:markup"], 7)
        spec = guess(tab, Index([]), "price")
        self.assertEqual(spec["mapping"]["buy"], "4")
        self.assertEqual(spec["mapping"]["retail"], "5")
        self.assertIn("округлённые", spec["price_note"])
        self.assertTrue(spec["uncertain"])

    def test_rounding_alone_never_creates_a_cost_price(self):
        prices = [1002, 1107, 2385, 2651, 3677, 4693]
        tab = parse(book([[f"SKU-{p}", p, round(p / 10) * 10] for p in prices], header=None), "xlsx")[
            "sheets"
        ][0]
        spec = guess(tab, Index([]), "price")
        self.assertNotIn("buy", spec["mapping"])
        self.assertEqual(spec["mapping"]["retail"], "1")
