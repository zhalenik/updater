"""Inspect PDF objects and rasterize in the network-isolated, resource-limited child."""

import base64
import io
import math
import re

from .limits import MAX_OUTPUT, InvalidWorkbook

MAX_PAGES = 10
MAX_SIDE = 2050
PIXELS = 3_000_000
BLOCKED = "PDF содержит вложение, сценарий или интерактивную форму. Распечатайте документ в новый PDF."
LIMIT = "Слишком сложный PDF. Разделите документ или уменьшите разрешение скана."
INVALID = "Не удалось прочитать PDF. Откройте документ и заново сохраните в PDF."
FORBIDDEN = {
    "/JS",
    "/JavaScript",
    "/Launch",
    "/EmbeddedFiles",
    "/EF",
    "/AA",
    "/XFA",
    "/RichMediaContent",
    "/RichMediaSettings",
    "/AF",
    "/Collection",
    "/SubmitForm",
    "/ImportData",
    "/Rendition",
    "/Sound",
}
ACTIONS = {
    "/JavaScript",
    "/Launch",
    "/GoToE",
    "/GoToR",
    "/SubmitForm",
    "/ImportData",
    "/ResetForm",
    "/Rendition",
    "/Movie",
    "/RichMedia",
    "/Sound",
    "/Thread",
    "/SetOCGState",
    "/Trans",
    "/GoTo3DView",
}


def preflight(raw):
    from pypdf import PdfReader
    from pypdf.generic import ArrayObject, DictionaryObject, IndirectObject

    if not re.match(rb"%PDF-(?:1\.[0-7]|2\.0)[\r\n \t]", raw) or not raw.rstrip().endswith(b"%%EOF"):
        raise InvalidWorkbook("Содержимое файла не соответствует формату PDF.")
    reader = PdfReader(io.BytesIO(raw), strict=True)
    if reader.is_encrypted:
        raise InvalidWorkbook("Снимите защиту паролем с PDF.")
    root = reader.root_object
    if root.get("/AcroForm") and root["/AcroForm"].get("/Fields"):
        raise InvalidWorkbook(BLOCKED)
    todo = [root]
    seen = set()
    steps = 0
    while todo:
        obj = todo.pop()
        steps += 1
        if steps > 110000 or len(todo) > 90000:
            raise InvalidWorkbook(LIMIT)
        if isinstance(obj, IndirectObject):
            key = (obj.idnum, obj.generation)
            if key in seen:
                continue
            seen.add(key)
            obj = obj.get_object()
        if isinstance(obj, DictionaryObject):
            if (
                FORBIDDEN.intersection(obj)
                or str(obj.get("/Type", "")) in {"/EmbeddedFile", "/Filespec"}
                or str(obj.get("/S", "")) in ACTIONS
                or str(obj.get("/Subtype", "")) in {"/RichMedia", "/3D", "/Movie", "/FileAttachment"}
                or "/OpenAction" in obj
                and isinstance(obj["/OpenAction"], DictionaryObject)
                and obj["/OpenAction"].get("/S") != "/GoTo"
            ):
                raise InvalidWorkbook(BLOCKED)
            if obj.get("/Subtype") == "/Image":
                w, h = int(obj["/Width"]), int(obj["/Height"])
                if min(w, h) < 1 or max(w, h) > 24000 or w * h > 42_000_000:
                    raise InvalidWorkbook(LIMIT)
            todo.extend(obj.values())
        elif isinstance(obj, ArrayObject):
            todo.extend(obj)
    count = len(reader.pages)
    if not 1 <= count <= MAX_PAGES:
        raise InvalidWorkbook(f"Нужно от 1 до {MAX_PAGES} страниц PDF. Разделите документ на части.")
    return count


def page_data(page):
    width, height = page.get_size()
    if not all(math.isfinite(d) and 24 <= d <= 14400 for d in (width, height)):
        raise InvalidWorkbook(LIMIT)
    scale = min(4, MAX_SIDE / max(width, height), math.sqrt(PIXELS / (width * height)))
    text = ""
    textpage = page.get_textpage()
    try:
        if textpage.count_chars() > 50000:
            raise InvalidWorkbook(LIMIT)
        # Text is used locally to flag unverifiable values. Never trust a hidden text layer.
        text = textpage.get_text_bounded()[:50000]
    finally:
        textpage.close()
    bitmap = page.render(scale=scale, may_draw_forms=False, draw_annots=False)
    try:
        image = bitmap.to_pil().convert("RGB")
        buf = io.BytesIO()
        image.save(buf, "JPEG", quality=90, subsampling=0)
        if buf.tell() > 2600000:
            buf = io.BytesIO()
            image.save(buf, "JPEG", quality=80)
        if buf.tell() > 2600000:
            raise InvalidWorkbook(LIMIT)
        return base64.b64encode(buf.getvalue()).decode("ascii"), text
    finally:
        bitmap.close()


def parse_pdf(raw):
    try:
        count = preflight(raw)
        import pypdfium2 as pdf

        pages = []
        texts = []
        tabs = []
        size = 0
        with pdf.PdfDocument(raw) as doc:
            if len(doc) != count or doc.count_attachments() or doc.get_formtype():
                raise InvalidWorkbook(BLOCKED)
            for i in range(count):
                page = doc[i]
                try:
                    data, text = page_data(page)
                finally:
                    page.close()
                size += len(data) + len(text.encode())
                if size > MAX_OUTPUT - 500000:
                    raise InvalidWorkbook(LIMIT)
                pages.append(data)
                texts.append(text)
                tabs.append({"name": f"Страница {i + 1}", "rows": [], "width": 0, "merges": []})
        return {"sheets": tabs, "pages": pages, "texts": texts, "notes": []}
    except InvalidWorkbook:
        raise
    except (MemoryError, RecursionError) as exc:
        raise InvalidWorkbook(LIMIT) from exc
    except Exception as exc:
        raise InvalidWorkbook(INVALID) from exc
