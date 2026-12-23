"""Read spreadsheet data, never evaluate expressions or resolve external resources.

Only plain JSON leaves the parser. The XLSX reader ignores worksheet dimensions
and presentation objects, which often describe millions of formatted empty cells.
"""

import io
import posixpath
import re
import struct
import unicodedata
import zipfile
from decimal import Decimal, InvalidOperation
from pathlib import PurePosixPath
from urllib.parse import unquote

import olefile
import xlrd
from defusedxml import ElementTree as xml

from .limits import (
    MAX_BYTES,
    MAX_CELLS,
    MAX_COLUMNS,
    MAX_ROWS,
    MAX_SHEETS,
    MAX_TEXT,
    MAX_XML,
    InvalidWorkbook,
)
from .relations import classify

OLE = bytes.fromhex("D0CF11E0A1B11AE1")
DANGEROUS = "Книга содержит макросы, команды или вложенные объекты. Сохраните только значения в новом XLSX."
CORRUPT = "Не удалось прочитать структуру книги. Откройте её в Excel и сохраните заново в формате XLSX."
PASSWORD = "Книга защищена паролем. Сохраните копию без шифрования."
TOO_LARGE = "Слишком большая таблица. Разделите её на файлы до 20 000 непустых строк и 250 000 ячеек."
CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f\u200b\u202a-\u202e\u2066-\u2069\ufeff]")
REF = re.compile(r"([A-Z]{1,3})([1-9]\d{0,6})")
BAD_FORMULA = re.compile(
    r"(?i)(?:\b(?:DDE|EXEC|CALL|REGISTER(?:\.ID)?|RUN|WEBSERVICE|RTD|EVALUATE|SHELL)\s*\(|"
    r"\|[^!]{0,1024}!|(?:powershell|cmd)(?:\.exe)?\s*[|'!])"
)
ERROR_MARK = "⚠ "
BAD_PART = re.compile(
    r"(?i)(?:^|/)(?:activex|embeddings|macrosheets|intlmacrosheets|dialogsheets|customui)(?:/|$)|vba(?:data|project)|\.(?:exe|cmd|js|bat|dll|ps1|xll|hta|lnk|vbs|msi|com|jar|scr|xlsm|zip)$"
)


def cleaned(value):
    return CONTROL.sub("", unicodedata.normalize("NFC", str(value))).strip()


def numeric(raw, fmt=""):
    try:
        n = Decimal(raw)
        if not n.is_finite() or abs(n.adjusted()) > 100 or len(n.as_tuple().digits) > 40:
            return ERROR_MARK + "Число вне диапазона"
        text = format(n, "f")
        if "." in text:
            text = text.rstrip("0").rstrip(".")
        mask = fmt.split(";", 1)[0].strip()
        if re.fullmatch(r"0{2,32}", mask) and text.isdigit():
            text = text.zfill(len(mask))
        if "%" in mask:
            return format(n * 100, "f") + "%"
        return text
    except (InvalidOperation, ValueError):
        return ERROR_MARK + "Ошибка числа"


def tag(element):
    return element.tag.rsplit("}", 1)[-1]


def ref(s):
    m = REF.fullmatch(s.upper())
    if not m:
        raise InvalidWorkbook(CORRUPT)
    c = 0
    for v in m[1]:
        c = c * 26 + ord(v) - 64
    return int(m[2]), c - 1


class Book:
    def __init__(self):
        self.sheets = []
        self.notes = set()
        self.cells = 0
        self.rows = 0
        self.size = 0
        self.extra_size = 0

    def display(self, tab, row, col, val, bucket="display"):
        value = cleaned(val)[:MAX_TEXT]
        self.extra_size += len(value.encode()) + 20
        if self.extra_size <= 2 * 1024 * 1024 and value:
            tab.setdefault(bucket, {}).setdefault(str(row), {})[str(col)] = value

    def date(self, tab, row, col, value, epoch):
        try:
            d = xlrd.xldate_as_datetime(float(value), epoch)
            self.display(
                tab,
                row,
                col,
                d.strftime("%d.%m.%Y %H:%M:%S" if d.hour or d.minute or d.second else "%d.%m.%Y"),
            )
        except (ValueError, TypeError, OverflowError):
            self.display(tab, row, col, value)

    def add(self, name):
        if len(self.sheets) >= MAX_SHEETS:
            raise InvalidWorkbook("В книге больше 32 листов. Сохраните нужные листы отдельно.")
        tab = {
            "name": cleaned(name)[:80] or f"Лист {len(self.sheets) + 1}",
            "rows": [],
            "width": 0,
            "merges": [],
        }
        self.sheets.append(tab)
        return tab

    def row(self, tab, num, values):
        out = {}
        for col, val in values.items():
            val = cleaned(val)
            if not val:
                continue
            if len(val) > MAX_TEXT:
                val = ERROR_MARK + "Длиннее 1024 символов"
                self.notes.add("Длинные значения отмечены в таблице. Проверьте их перед запуском.")
            if col < 0 or col >= MAX_COLUMNS:
                raise InvalidWorkbook("Данные выходят за столбец IV. Оставьте не более 256 столбцов.")
            self.size += len(val.encode())
            out[str(col)] = val
            tab["width"] = max(tab["width"], col + 1)
        if out:
            self.rows += 1
            self.cells += len(out)
            if self.rows > MAX_ROWS or self.cells > MAX_CELLS or self.size > 16 * 1024 * 1024:
                raise InvalidWorkbook(TOO_LARGE)
            if tab["rows"] and num <= tab["rows"][-1][0]:
                raise InvalidWorkbook("Нарушена нумерация строк. Пересохраните книгу в Excel.")
            tab["rows"].append([num, out])

    def merge(self, tab, r1, c1, r2, c2):
        if len(tab["merges"]) >= 20000:
            raise InvalidWorkbook(TOO_LARGE)
        if 0 <= c1 <= c2 < MAX_COLUMNS and r1 <= r2:
            tab["merges"].append([r1, c1, r2, c2])

    def result(self):
        sheets = [t for t in self.sheets if t["rows"]]
        if not sheets:
            raise InvalidWorkbook("В книге нет заполненных видимых листов.")
        if any(t["merges"] for t in sheets):
            self.notes.add("В объединённых ячейках учитывается верхнее левое значение.")
        return {"sheets": sheets, "notes": sorted(self.notes)}


def checked_archive(z, book):
    infos = z.infolist()
    if len(infos) > 1800 or sum(i.file_size for i in infos) > MAX_XML:
        raise InvalidWorkbook(
            "Распакованная книга превышает лимит 96 МБ или содержит слишком много частей."
        )
    names = set()
    for i in infos:
        path = unquote(i.filename).casefold()
        if (
            path.startswith("/")
            or "\\" in path
            or ".." in PurePosixPath(path).parts
            or ":" in path
            or path in names
            or "\x00" in path
            or (i.external_attr >> 16) & 0o170000 == 0o120000
        ):
            raise InvalidWorkbook(CORRUPT)
        names.add(path)
        if i.flag_bits & 1:
            raise InvalidWorkbook(PASSWORD)
        if i.compress_type not in (zipfile.ZIP_DEFLATED, zipfile.ZIP_STORED) or (
            i.file_size > 1024 * 1024 and i.file_size > 250 * max(i.compress_size, 1)
        ):
            raise InvalidWorkbook(
                "Необычная степень сжатия. Пересохраните документ или разделите на части."
            )
        if BAD_PART.search(path) or (path.endswith(".bin") and not path.startswith("xl/printersettings/")):
            raise InvalidWorkbook(DANGEROUS)
        if "externallinks" in path:
            book.notes.add("Внешние связи отключены. Учтены только значения, сохранённые в файле.")
        if path.endswith(".rels") or path == "[content_types].xml":
            if i.file_size > 2 * 1024 * 1024:
                raise InvalidWorkbook(CORRUPT)
            root = xml.fromstring(z.read(i), forbid_dtd=True)
            for e in root:
                kind = (e.get("ContentType", "") + e.get("Type", "")).casefold()
                if (
                    tag(e) == "Default"
                    and "oleobject" in kind
                    and not any(p.endswith("." + e.get("Extension", "").lower()) for p in names)
                ):
                    # Some exporters declare an unused OLE MIME type even without an embedded stream.
                    continue
                if any(
                    k in kind
                    for k in (
                        "vba",
                        "macroenabled",
                        "macrosheet",
                        "oleobject",
                        "activex",
                        "ddelink",
                        "relationships/package",
                    )
                ):
                    raise InvalidWorkbook(DANGEROUS)
                if e.get("TargetMode", "").lower() == "external":
                    book.notes.add("Внешние связи отключены. Учтены только значения, сохранённые в файле.")
    if not {"[content_types].xml", "xl/workbook.xml", "xl/_rels/workbook.xml.rels"} <= names:
        raise InvalidWorkbook(
            "Это не книга XLSX. Архивы, текст и файлы с изменённым расширением не принимаются."
        )


def string_text(el):
    return "".join(sub.text or "" for sub in el.iter() if tag(sub) == "t")


def xml_parts(z, part, wanted):
    with z.open(part) as stream:
        for _, el in xml.iterparse(stream, events=("end",), forbid_dtd=True):
            if tag(el) in wanted:
                yield el
                el.clear()


def formats(z):
    if "xl/styles.xml" not in z.namelist():
        return {}
    codes = {9: "0%", 10: "0.00%"}
    for i in (*range(14, 23), *range(27, 37), *range(45, 48), *range(50, 59)):
        codes[i] = "date"
    out = {}
    for el in xml_parts(z, "xl/styles.xml", ("numFmt", "cellXfs")):
        if tag(el) == "numFmt":
            code = el.get("formatCode", "")
            if re.search(r"(?i)(yy|dd[./\-]|mm[./\-]|h:mm)", code):
                code = "date"
            codes[int(el.get("numFmtId"))] = code
        else:
            for j, xf in enumerate(el):
                out[j] = codes.get(int(xf.get("numFmtId", 0)), "")
    return out


def cell_value(el, strings, fmt, book):
    kind = el.get("t", "n")
    value = ""
    formula = False
    for sub in el:
        name = tag(sub)
        if name == "f":
            if BAD_FORMULA.search(sub.text or ""):
                raise InvalidWorkbook(DANGEROUS)
            formula = True
        elif name == "v":
            value = sub.text or ""
        elif name == "is":
            value = string_text(sub)
    if formula:
        book.notes.add(
            "Формулы не вычисляются. Проверьте сохранённые результаты, особенно если цены менялись."
        )
        if not value:
            return ERROR_MARK + "Нет результата формулы"
    if kind == "e":
        return ERROR_MARK + "Ошибка Excel"
    if not value:
        return ""
    if kind == "s":
        i = int(value)
        if not (0 <= i < len(strings)):
            raise InvalidWorkbook(CORRUPT)
        return strings[i]
    if kind == "n":
        if fmt == "date":
            return ERROR_MARK + "Формат даты"
        value = numeric(value, fmt)
    if kind == "b":
        return "Да" if value == "1" else "Нет"
    return value


def xlsx(raw, book):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        checked_archive(z, book)
        strings = []
        if "xl/sharedStrings.xml" in z.namelist():
            for el in xml_parts(z, "xl/sharedStrings.xml", ("si",)):
                if len(strings) >= MAX_CELLS:
                    raise InvalidWorkbook(TOO_LARGE)
                strings.append(string_text(el))
        styles = formats(z)
        links = {}
        for el in xml_parts(z, "xl/_rels/workbook.xml.rels", ("Relationship",)):
            if not el.get("Type", "").endswith("/worksheet") or el.get("TargetMode") == "External":
                continue
            part = posixpath.normpath(posixpath.join("xl", el.get("Target", ""))).lstrip("/")
            if not part.startswith("xl/worksheets/") or not part.endswith(".xml"):
                raise InvalidWorkbook(CORRUPT)
            links[el.get("Id")] = part
        seen = set()
        epoch = 0
        for sheet in xml_parts(z, "xl/workbook.xml", ("workbookPr", "sheet")):
            if tag(sheet) == "workbookPr":
                epoch = int(sheet.get("date1904", "0").lower() in ("1", "true"))
                continue
            if sheet.get("state", "visible") != "visible":
                book.notes.add("Скрытые листы пропущены.")
                continue
            rid = next((v for k, v in sheet.attrib.items() if k.endswith("}id")), None)
            if rid not in links:
                continue
            part = links[rid]
            if part in seen:
                raise InvalidWorkbook(CORRUPT)
            seen.add(part)
            tab = book.add(sheet.get("name", ""))
            row = 0
            shared = {}
            for el in xml_parts(z, part, ("row", "mergeCell")):
                if tag(el) == "mergeCell":
                    a, b = el.get("ref", "").split(":")
                    book.merge(tab, *ref(a), *ref(b))
                    continue
                row = int(el.get("r", row + 1))
                if row < 1 or row > 1048576:
                    raise InvalidWorkbook(CORRUPT)
                values = {}
                col = -1
                for cell in el:
                    if tag(cell) != "c":
                        continue
                    if cell.get("r"):
                        r, col = ref(cell.get("r"))
                        if r != row or col in values:
                            raise InvalidWorkbook(CORRUPT)
                    else:
                        col += 1
                    val = cell_value(cell, strings, styles.get(int(cell.get("s", 0)), ""), book)
                    if val:
                        for elpart in cell:
                            if tag(elpart) == "v" and elpart.text:
                                if val == ERROR_MARK + "Формат даты":
                                    book.date(tab, row, col, elpart.text, epoch)
                                if cell.get("t") == "e":
                                    book.display(tab, row, col, elpart.text)
                            if tag(elpart) == "f":
                                if elpart.text:
                                    book.display(tab, row, col, "=" + elpart.text, "formulas")
                                relation = classify(tab, elpart.text, row, col)
                                if elpart.get("t") == "shared" and row <= 5000:
                                    token = (elpart.get("si", "")[:12], col)
                                    if relation and ":" in elpart.get("ref", "") and len(shared) < 2048:
                                        a, b = elpart.get("ref").split(":")
                                        begin, left = ref(a)
                                        stop, right = ref(b)
                                        if left <= col <= right and begin <= row <= stop:
                                            shared[token] = (relation, stop)
                                    elif not elpart.text and token in shared:
                                        relation, stop = shared[token]
                                        if row <= stop:
                                            tab["relations"][relation] += 1
                    if val:
                        values[col] = val
                book.row(tab, row, values)


def checked_biff(stream, book):
    # Inspect the BIFF stream, not just the OLE directory. Never execute Excel 4 macros or DDE.
    pos = 0
    while pos + 4 <= len(stream):
        kind, size = struct.unpack_from("<HH", stream, pos)
        pos += 4
        if pos + size > len(stream):
            raise InvalidWorkbook(CORRUPT)
        if kind == 0x002F:
            raise InvalidWorkbook(PASSWORD)
        if kind == 0x00D3 or (kind == 0x0085 and size >= 6 and stream[pos + 5] in (1, 6)):
            raise InvalidWorkbook(DANGEROUS)
        if kind == 0x01AE and size > 4 and stream[pos : pos + 2] == b"\0\0":
            raise InvalidWorkbook(DANGEROUS)
        if kind in (6, 0x0206, 0x0406):
            book.notes.add(
                "Формулы не вычисляются. Проверьте сохранённые результаты, особенно если цены менялись."
            )
        pos += size


def xls(raw, book):
    with olefile.OleFileIO(io.BytesIO(raw)) as ole:
        nodes = ole.listdir(streams=True, storages=True)
        for node in nodes:
            path = "/".join(node).casefold()
            if "encryptedpackage" in path or "encryptioninfo" in path:
                raise InvalidWorkbook(PASSWORD)
            if any(
                k in path
                for k in (
                    "vba",
                    "macros",
                    "objectpool",
                    "ole10native",
                    "activex",
                    "mbd",
                    "_sx_db",
                    "package",
                )
            ):
                raise InvalidWorkbook(DANGEROUS)
        books = [node for node in nodes if len(node) == 1 and node[0].lower() in {"workbook", "book"}]
        if len(books) != 1 or ole.get_size(books[0]) > MAX_BYTES:
            raise InvalidWorkbook(CORRUPT)
        # Extracting the stream directly also handles exporters with nonstandard sector padding.
        stream = ole.openstream(books[0]).read()
    checked_biff(stream, book)
    wb = xlrd.open_workbook(
        file_contents=stream, formatting_info=True, ragged_rows=True, on_demand=True, logfile=io.StringIO()
    )
    try:
        if wb.nsheets > MAX_SHEETS:
            raise InvalidWorkbook("В книге больше 32 листов.")
        for ix in range(wb.nsheets):
            s = wb.sheet_by_index(ix)
            if s.visibility:
                book.notes.add("Скрытые листы пропущены.")
                continue
            tab = book.add(s.name)
            for r1, r2, c1, c2 in s.merged_cells:
                book.merge(tab, r1 + 1, c1, r2, c2 - 1)
            for i in range(s.nrows):
                values = {}
                for j, cell in enumerate(s.row(i)):
                    kind = cell.ctype
                    if kind in (xlrd.XL_CELL_EMPTY, xlrd.XL_CELL_BLANK):
                        continue
                    val = cell.value
                    if kind == xlrd.XL_CELL_NUMBER:
                        fmt = wb.format_map.get(wb.xf_list[cell.xf_index].format_key)
                        val = numeric(str(val), fmt.format_str if fmt else "")
                    elif kind == xlrd.XL_CELL_DATE:
                        book.date(tab, i + 1, j, val, wb.datemode)
                        val = ERROR_MARK + "Формат даты"
                    elif kind == xlrd.XL_CELL_ERROR:
                        book.display(tab, i + 1, j, xlrd.error_text_from_code.get(val, "#ERROR"))
                        val = ERROR_MARK + "Ошибка Excel"
                    elif kind == xlrd.XL_CELL_BOOLEAN:
                        val = "Да" if val else "Нет"
                    values[j] = val
                book.row(tab, i + 1, values)
            wb.unload_sheet(ix)
    finally:
        wb.release_resources()


def parse(raw, ext):
    if not raw:
        raise InvalidWorkbook("Файл пуст.")
    if len(raw) > MAX_BYTES:
        raise InvalidWorkbook("Файл больше 50 МБ. Разделите его на части.")
    ext = ext.lower()
    if ext == "pdf":
        from .pdf import parse_pdf

        return parse_pdf(raw)
    if ext not in ("xls", "xlsx"):
        raise InvalidWorkbook("Поддерживаются только файлы XLS и XLSX.")
    book = Book()
    try:
        if raw.startswith(OLE):
            if ext != "xls":
                with olefile.OleFileIO(io.BytesIO(raw)) as ole:
                    if ole.exists("EncryptedPackage"):
                        raise InvalidWorkbook(PASSWORD)
                raise InvalidWorkbook("Книга в формате XLS. Сохраните её с правильным расширением.")
            xls(raw, book)
        elif raw.startswith(b"PK\x03\x04") and ext == "xlsx":
            xlsx(raw, book)
        else:
            raise InvalidWorkbook(
                "Содержимое не соответствует расширению файла. Сохраните книгу как XLS или XLSX."
            )
    except InvalidWorkbook:
        raise
    except (MemoryError, RecursionError) as exc:
        raise InvalidWorkbook(TOO_LARGE) from exc
    except Exception as exc:
        raise InvalidWorkbook(CORRUPT) from exc
    return book.result()
