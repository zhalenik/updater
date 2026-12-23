"""Bounded millimetre layouts shared by PDF, PNG, ZPL and TSPL exports."""

import csv
import io
import json
import math
import threading
import time
import zipfile
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.utils import timezone
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from .security import UserError, text

FONTS = {
    "inter": ("Inter", 2048, 1530, 1530),
    "montserrat": ("Montserrat", 1000, 712, 724),
    "robotocondensed": ("Roboto Condensed", 2048, 1496, 1496),
    "ptserif": ("PT Serif", 1000, 724, 724),
    "robotomono": ("Roboto Mono", 2048, 1497, 1498),
}
TAGS = {
    "price": "Цена",
    "name": "Название",
    "sku": "Артикул",
    "barcode": "Штрихкод",
    "unit": "Ед. изм.",
    "category": "Категория",
    "old": "Прежняя цена",
    "branch": "Филиал",
    "date": "Дата печати",
    "text": "Свой текст",
    "bars": "Штрихкод Code 128",
    "qr": "QR-код",
    "line": "Линия",
    "box": "Рамка",
}
DATA_TAGS = ("price", "name", "sku", "barcode", "unit", "category", "old", "branch", "date")
PAPERS = {"a4": (210, 297), "a5": (148, 210), "a6": (105, 148), "letter": (215.9, 279.4)}
LOCK = threading.RLock()
TYPES = {
    "pdf": "application/pdf",
    "print": "application/pdf",
    "png": "application/zip",
    "zpl": "application/octet-stream",
    "tspl": "application/octet-stream",
    "csv": "text/csv; charset=utf-8",
    "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "niimbot": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
}
FIELDS = {
    "kind": "price",
    "x": 0.6,
    "y": 0.7,
    "w": 28.8,
    "h": 8.6,
    "size": 7,
    "font": "inter",
    "bold": True,
    "align": "center",
    "invert": False,
    "text": "",
}
DEFAULT = {"width": 30, "height": 10, "currency": "р.", "cents": False, "fields": [FIELDS]}


def numeric(v, lo, hi):
    if type(v) not in (int, float) or not lo <= v <= hi:
        raise UserError(f"Допустимый диапазон — от {lo:g} до {hi:g}. Проверьте размеры и поля.")
    return round(float(v), 3)


def choice(val, options):
    if not isinstance(val, str) or val not in options:
        raise UserError("Проверьте тип поля и параметры экспорта.")
    return val


def parse(raw):
    try:
        if not raw or len(raw) > 32000:
            raise ValueError()
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError()
        return data
    except (ValueError, TypeError, RecursionError) as exc:
        raise UserError("Не удалось прочитать параметры макета.") from exc


def validate(data):
    if not isinstance(data, dict):
        raise UserError("Нет макета.")
    w = numeric(data.get("width"), 8, 210)
    h = numeric(data.get("height"), 6, 297)
    blocks = data.get("fields")
    if not isinstance(blocks, list) or not 1 <= len(blocks) <= 20:
        raise UserError("Разместите на этикетке от 1 до 20 полей.")
    fields = []
    for f in blocks:
        if not isinstance(f, dict):
            raise UserError("Проверьте настройки полей.")
        tag = choice(f.get("kind"), TAGS)
        x = numeric(f.get("x"), 0, w)
        y = numeric(f.get("y"), 0, h)
        width = numeric(f.get("w"), 1, w)
        height = numeric(f.get("h"), 0.1 if tag == "line" else 1, h)
        if x + width > w + 0.001 or y + height > h + 0.001:
            raise UserError("Рамки полей должны быть внутри ценника.")
        fields.append(
            {
                "kind": tag,
                "x": x,
                "y": y,
                "w": width,
                "h": height,
                "size": numeric(f.get("size", 3), 0.5, 120),
                "font": choice(f.get("font", "inter"), FONTS),
                "bold": f.get("bold") is True,
                "align": choice(f.get("align", "center"), ("left", "center", "right")),
                "invert": f.get("invert") is True,
                "text": text(f.get("text", ""), 160),
            }
        )
    return {
        "width": w,
        "height": h,
        "fields": fields,
        "currency": choice(data.get("currency", "р."), ("р.", " ₽", " руб.", "")),
        "cents": data.get("cents") is True,
    }


def options(raw):
    if not isinstance(raw, dict):
        raise UserError("Проверьте параметры экспорта.")
    cols = raw.get("columns", ["price"])
    if (
        not isinstance(cols, list)
        or not 1 <= len(cols) <= len(DATA_TAGS)
        or any(t not in DATA_TAGS for t in cols)
        or len(set(cols)) != len(cols)
    ):
        raise UserError("Отметьте столбцы для файла.")
    dpi = raw.get("dpi", 203)
    offset = raw.get("offset", 0)
    if (
        type(dpi) is not int
        or dpi not in (203, 300, 600)
        or type(offset) is not int
        or not 0 <= offset <= 5000
    ):
        raise UserError("Проверьте разрешение или начальную позицию.")
    return {
        "paper": choice(raw.get("paper", "roll"), (*PAPERS, "roll", "custom")),
        "sheetWidth": numeric(raw.get("sheetWidth", 210), 10, 600),
        "sheetHeight": numeric(raw.get("sheetHeight", 297), 10, 900),
        "marginX": numeric(raw.get("marginX", 6), 0, 100),
        "marginY": numeric(raw.get("marginY", 6), 0, 100),
        "gapX": numeric(raw.get("gapX", 2), 0, 50),
        "gapY": numeric(raw.get("gapY", 2), 0, 50),
        "landscape": raw.get("landscape") is True,
        "outline": raw.get("outline") is True,
        "dpi": dpi,
        "offset": offset,
        "columns": cols,
        "repeat": raw.get("repeat") is not False,
        "header": raw.get("header") is not False,
        "delimiter": choice(raw.get("delimiter", ";"), (";", ",", "\t")),
        "mono": raw.get("mono") is True,
        "threshold": int(numeric(raw.get("threshold", 160), 32, 240)),
        "gap": numeric(raw.get("gap", 2), 0, 40),
        "numeric": raw.get("numeric") is True,
    }


def arrangement(design, opt):
    w, h = design["width"], design["height"]
    if opt["paper"] == "roll":
        return (w, h, 1, 1, 0, 0, 0, 0, 0)
    sw, sh = PAPERS.get(opt["paper"], (opt["sheetWidth"], opt["sheetHeight"]))
    if opt["landscape"]:
        sw, sh = sh, sw
    mx, my, gx, gy = (opt[k] for k in ("marginX", "marginY", "gapX", "gapY"))
    nx = math.floor((sw - 2 * mx + gx + 0.00001) / (w + gx))
    ny = math.floor((sh - 2 * my + gy + 0.00001) / (h + gy))
    if min(nx, ny) < 1:
        raise UserError("Этикетка не помещается на листе. Проверьте размеры, отступы и ориентацию.")
    if opt["offset"] >= nx * ny:
        raise UserError(f"На листе {nx * ny} мест. Уменьшите номер первой наклейки.")
    return (sw, sh, nx, ny, mx, my, gx, gy, opt["offset"])


def formatted(raw, design):
    if not raw:
        return ""
    n = Decimal(raw)
    val = format(n, ".2f" if design["cents"] or n != n.to_integral_value() else ".0f")
    return val.replace(".", ",") + design["currency"]


def values(row, design, branch):
    return {
        **row,
        "price": formatted(row.get("retail"), design),
        "old": formatted(row.get("old"), design),
        "date": timezone.localdate().strftime("%d.%m.%Y"),
        "branch": branch,
    }


def typeface(block):
    key = block["font"]
    name = key + "-" + ("Bold" if block["bold"] else "Regular")
    if name not in pdfmetrics.getRegisteredFontNames():
        path = Path(settings.BASE_DIR) / "static" / "fonts" / "print" / (name + ".ttf")
        pdfmetrics.registerFont(TTFont(name, str(path)))
    return name


def draw_word(c, block, value):
    font = typeface(block)
    if block["font"] == "robotomono":
        value = value.replace("₽", "р.")
    w, h = block["w"] * mm, block["h"] * mm
    if block["invert"]:
        c.setFillGray(0)
        c.rect(0, 0, w, h, fill=1, stroke=0)
        c.setFillGray(1)
    if not value:
        return
    _, units, norm_height, bold_height = FONTS[block["font"]]
    digit = bold_height if block["bold"] else norm_height
    priced = block["kind"] in ("price", "old")
    glyphs = value.rstrip("р.б ₽у") if priced else value
    suffix = value[len(glyphs) :] if priced else ""
    if priced and block["font"] == "inter" and block["bold"]:
        top = 1514 if "9" in glyphs else 1510 if any(ch in glyphs for ch in "02368") else 1490
        bottom = -22 if "9" in glyphs else -20 if any(ch in glyphs for ch in "03568") else 0
        digit = top - bottom
    cap = min(block["size"] * mm, h / (1.22 if priced else 1.53))
    if priced and "," in glyphs:
        cap = min(cap, h / 1.29)

    def em(size):
        return size * units / digit

    def length(val, s):
        return pdfmetrics.stringWidth(val, font, s)

    lines = [glyphs]
    if not priced:
        # Fit text to the box, preferring word boundaries. Long words can also be condensed.
        words = glyphs.split()
        if len(words) > 1:
            for _ in range(10):
                lines = [""]
                for word in words:
                    trial = (lines[-1] + " " + word).strip()
                    if lines[-1] and length(trial, em(cap)) > w:
                        lines.append(word)
                    else:
                        lines[-1] = trial
                if len(lines) * 1.5 * cap <= h and len(lines) <= 8:
                    break
                cap *= 0.86
            if len(lines) > 8:
                lines = [glyphs]
            cap = min(cap, h / (1.5 * len(lines)))
    size = em(cap)
    for i, chunk in enumerate(lines):
        text_width = length(chunk, size)
        suffix_width = length(suffix, size * 0.65) + 0.18 * mm if suffix else 0
        extent = text_width + suffix_width
        horizontal = min(1, w * 0.985 / max(0.01, extent))
        x = {"left": 0, "center": 0.5, "right": 1}[block["align"]] * (w - horizontal * extent)
        y = (h - cap) / 2 + cap * (0.09 if priced else 0.025)
        if priced and "," in glyphs:
            y += cap * 0.04
        y += ((len(lines) - 1) / 2 - i) * cap * 1.5
        c.saveState()
        c.translate(x, y)
        c.scale(horizontal, 1)
        c.setFont(font, size)
        c.drawString(0, 0, chunk)
        if suffix:
            c.setFont(font, size * 0.65)
            c.drawString(text_width + 0.18 * mm, 0, suffix)
        c.restoreState()


def draw(c, design, row, outline=False):
    from reportlab.graphics.barcode import createBarcodeDrawing

    w, h = design["width"] * mm, design["height"] * mm
    if outline:
        c.saveState()
        c.setStrokeGray(0.67)
        c.setLineWidth(0.3)
        c.rect(0, 0, w, h)
        c.restoreState()
    if not any(
        (
            block["text"]
            if block["kind"] == "text"
            else block["kind"] in {"bars", "qr"} or row.get(block["kind"])
        )
        for block in design["fields"]
    ):
        raise UserError("На ценнике нет данных. Добавьте цену или другое заполненное поле.")
    for block in design["fields"]:
        kind = block["kind"]
        width = block["w"] * mm
        height = block["h"] * mm
        c.saveState()
        c.translate(block["x"] * mm, h - block["y"] * mm - height)
        clip = c.beginPath()
        clip.rect(0, 0, width, height)
        c.clipPath(clip, stroke=0, fill=0)
        if kind in ("bars", "qr"):
            code = block["text"] or row.get("barcode") or row.get("sku") or ""
            if not code or (
                kind == "bars" and (len(code) > 64 or not code.isascii() or not code.isprintable())
            ):
                raise UserError(
                    "Для графического кода нужны данные. Code 128 поддерживает латиницу, цифры и знаки ASCII до 64 символов."
                )
            try:
                obj = createBarcodeDrawing(
                    "Code128" if kind == "bars" else "QR", value=code, humanReadable=False
                )
                sx, sy = width / obj.width, height / obj.height
                if kind == "qr":
                    sx = sy = min(sx, sy)
                c.translate((width - sx * obj.width) / 2, (height - sy * obj.height) / 2)
                c.scale(sx, sy)
                obj.drawOn(c, 0, 0)
            except Exception as exc:
                raise UserError("Не удалось собрать код. Уменьшите длину значения.") from exc
        elif kind == "box":
            c.setLineWidth(0.25 * mm)
            c.rect(0.125 * mm, 0.125 * mm, width - 0.25 * mm, height - 0.25 * mm)
        elif kind == "line":
            c.rect(0, 0, width, height, fill=1, stroke=0)
        else:
            value = block["text"] if kind == "text" else str(row.get(kind) or "")
            draw_word(c, block, value)
        c.restoreState()


def pdf(groups, design, opt):
    sw, sh, nx, ny, mx, my, gx, gy, index = arrangement(design, opt)
    out = io.BytesIO()
    c = Canvas(out, pagesize=(sw * mm, sh * mm), pageCompression=1)
    c.setTitle("Ценники Updater")
    start = time.monotonic()
    code_count = sum(b["kind"] in ("bars", "qr") for b in design["fields"])
    if len(groups) * code_count > 1200:
        raise UserError("Слишком много графических кодов. Разделите печать на партии до 1 200 кодов.")
    for k, (row, n) in enumerate(groups):
        if time.monotonic() - start > 40:
            raise UserError("Сложный макет. Разделите печать на несколько частей.")
        name = f"label{k}"
        c.beginForm(name, 0, 0, design["width"] * mm, design["height"] * mm)
        draw(c, design, row, opt["outline"])
        c.endForm()
        for _ in range(n):
            col, ln = index % nx, index // nx
            c.saveState()
            c.translate(
                (mx + col * (design["width"] + gx)) * mm,
                (sh - my - design["height"] - ln * (design["height"] + gy)) * mm,
            )
            c.doForm(name)
            c.restoreState()
            index += 1
            if index == nx * ny:
                c.showPage()
                index = 0
    if index:
        c.showPage()
    c.save()
    return out.getvalue()


def raster(design, row, dpi, mono=False, threshold=160):
    """Only rasterise our own one-page PDF. Uploaded PDFs are handled by the isolated parser."""
    import pypdfium2 as pdfium
    from PIL import Image

    raw = pdf([(row, 1)], design, options({}))
    with pdfium.PdfDocument(raw) as document:
        page = document[0]
        bmp = page.render(scale=dpi / 72, grayscale=True)
        im = bmp.to_pil().copy()
        bmp.close()
        page.close()
    size = tuple(round(design[k] * dpi / 25.4) for k in ("width", "height"))
    if im.size != size:
        im = im.resize(size, resample=Image.Resampling.LANCZOS)
    if mono:
        im = im.point(lambda px: 255 if px > threshold else 0, "1")
    return im


def png(image, dpi):
    buf = io.BytesIO()
    image.save(buf, format="PNG", dpi=(dpi, dpi))
    return buf.getvalue()


def thermal(groups, design, opt, mode):
    from PIL import ImageOps

    dpi = opt["dpi"]
    pixels = round(design["width"] * dpi / 25.4) * round(design["height"] * dpi / 25.4)
    if pixels > 10000000 or len(groups) * pixels > 110000000 or len(groups) > 500:
        raise UserError(
            "Слишком много изображений. Уменьшите DPI или печатайте партиями до 500 разных позиций."
        )
    out = io.BytesIO()
    start = time.monotonic()
    archive = zipfile.ZipFile(out, "w", compression=zipfile.ZIP_STORED) if mode == "png" else None
    for i, (row, q) in enumerate(groups, 1):
        if time.monotonic() - start > 40:
            raise UserError("Печать займёт слишком много времени. Уменьшите размер партии.")
        im = raster(design, row, dpi, mode != "png" or opt["mono"], opt["threshold"])
        if mode == "png":
            archive.writestr(f"label-{i:04d}-x{q}.png", png(im, dpi))
        else:
            w, h = im.size
            stride = (w + 7) // 8
            if mode == "zpl":
                buf = ImageOps.invert(im.convert("L")).convert("1").tobytes()
                out.write(f"^XA^PW{w}^LL{h}".encode())
                # Split large bitmaps to stay under ^GF's 99,999-byte field limit.
                lines = max(1, 99999 // stride)
                for y in range(0, h, lines):
                    part = buf[y * stride : (y + lines) * stride]
                    out.write(
                        f"^FO0,{y}^GFA,{len(part)},{len(part)},{stride},".encode()
                        + part.hex().upper().encode()
                        + b"^FS"
                    )
                out.write(f"^PQ{q}^XZ\r\n".encode())
            else:
                from PIL import Image

                aligned = Image.new("1", (stride * 8, h), 1)
                aligned.paste(im)
                out.write(
                    f"SIZE {design['width']:g} mm,{design['height']:g} mm\r\nGAP {opt['gap']:g} mm,0 mm\r\nCLS\r\nBITMAP 0,0,{stride},{h},0,".encode()
                    + aligned.tobytes()
                    + f"\r\nPRINT 1,{q}\r\n".encode()
                )
        if out.tell() > 32 * 1024 * 1024:
            raise UserError("Выгрузка больше 32 МБ. Уменьшите число разных ценников.")
    if archive:
        archive.close()
    return out.getvalue()


def table(groups, design, opt, mode):
    from openpyxl import Workbook
    from openpyxl.cell import WriteOnlyCell
    from openpyxl.utils import get_column_letter

    rows = []
    cols = opt["columns"]
    if opt["header"]:
        rows.append([TAGS[k] for k in cols] + ([] if opt["repeat"] else ["Количество"]))
    for row, n in groups:
        record = [row.get(k, "") or "" for k in cols]
        if opt["numeric"] and "price" in cols:
            record[cols.index("price")] = Decimal(row["retail"])
        if opt["repeat"]:
            rows.extend([record] * n)
        else:
            rows.append(record + [n])
    if mode == "csv":
        out = io.StringIO(newline="")
        writer = csv.writer(out, delimiter=opt["delimiter"], quoting=csv.QUOTE_ALL)
        for record in rows:
            writer.writerow(
                [
                    "'" + v if isinstance(v, str) and v.lstrip().startswith(("=", "+", "-", "@")) else v
                    for v in record
                ]
            )
        return out.getvalue().encode("utf-8-sig")
    out = io.BytesIO()
    book = Workbook(write_only=True)
    sheet = book.create_sheet("Ценники")
    for k in range(len(rows[0])):
        sheet.column_dimensions[get_column_letter(k + 1)].width = 22
    for record in rows:
        cells = []
        for v in record:
            cell = WriteOnlyCell(sheet, value=v)
            if isinstance(v, str):
                cell.data_type = "s"
            cells.append(cell)
        sheet.append(cells)
    book.save(out)
    return out.getvalue()
