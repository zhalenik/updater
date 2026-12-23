"""Prepare immutable input rows and a revisable plan. All target IDs come from this branch."""

from collections import Counter
from decimal import Decimal
from itertools import islice

from django.db.models import Count, Q

from catalog.matching import IDENTITY, PRICES, Index, extract, guess, validate_mapping
from catalog.numbers import key, norm, number

from . import products
from .models import Line
from .security import UserError, positive, text
from .yclients import YCError, allowed, blocked, transaction_cost

READY = ("matched", "new")
GROUPS = {
    "matched": "Совпали",
    "check": "Проверить",
    "missing": "Не найдены",
    "new": "К созданию",
    "error": "Ошибки",
    "same": "Без изменений",
    "filtered": "Без повышения",
}
SAFE_FIELDS = (
    "id",
    "title",
    "sku",
    "barcode",
    "comment",
    "critical_amount",
    "desired_amount",
    "retail",
    "buy",
    "unit",
    "unit_id",
    "service_unit_id",
    "category_id",
    "category",
    "ratio",
    "modified",
)


def snapshot(g, warehouse=None):
    before = {k: g.get(k, "") for k in SAFE_FIELDS}
    if warehouse:
        before["qty"] = g.get("stock", {}).get(str(warehouse), "0")
    return before


def reference(api, book, kind, progress):
    perms = api.permissions()
    goods = api.catalog(progress)
    if perms.get("storages_goods_prime_cost_view_access") is not True:
        for g in goods:
            g["buy"] = ""
    storages = []
    categories = {}
    units = {}
    if kind == "price":
        try:
            storages = api.warehouses(perms)
        except YCError:
            # Missing warehouse access must not prevent a price comparison.
            pass
    if kind == "receipt":
        if not allowed(perms, "receipt"):
            raise UserError("В YCLIENTS нет права на приход товаров. Проверьте раздел «Склад».")
        storages = api.warehouses(perms)
        if not storages:
            raise UserError("Не найден доступный склад. Проверьте доступ к складам и приходу в YCLIENTS.")
        if allowed(perms, "create"):
            categories = {str(v["id"]): v["title"] for v in api.categories()}
        for g in goods:
            if not g.get("blocked") and g["category_id"] and g["category"]:
                categories[str(g["category_id"])] = g["category"]
            for prefix in ("unit", "service_unit"):
                if g.get(prefix + "_id") and g.get(prefix):
                    units[str(g[prefix + "_id"])] = g[prefix]
    if not goods and kind == "price":
        raise UserError("Каталог пуст. Для создания карточек используйте приёмку по накладной.")
    return {
        "goods": goods,
        "warehouses": storages,
        "categories": categories,
        "units": units,
        "sheets": layouts(book, goods, kind) if book.get("sheets") and not book.get("pages") else [],
        "perms": perms,
    }


def layouts(book, goods, kind):
    idx = Index(goods)
    specs = []
    for sheet in book["sheets"]:
        spec = guess(sheet, idx, kind)
        preview = ((r, row) for r, row in sheet["rows"] if not spec["header"] or r >= spec["header"] - 1)
        spec["preview"] = [[r, {k: v[:90] for k, v in row.items()}] for r, row in islice(preview, 5)]
        specs.append(spec)
    return specs


def default_selection(ref):
    specs = ref["sheets"]
    if ref.get("normalized"):
        return {
            str(i): {k: s[k] for k in ("mapping", "header", "uncertain")}
            for i, s in enumerate(specs)
            if not s.get("empty")
        }
    chosen = max(range(len(specs)), key=lambda i: specs[i]["score"])
    spec = specs[chosen]
    return {str(chosen): {k: spec[k] for k in ("mapping", "header", "uncertain")}}


def mappings(book, proposed, kind):
    if not isinstance(proposed, dict) or not proposed or len(proposed) > len(book["sheets"]):
        raise UserError("Выберите хотя бы один лист.")
    out = {}
    for i, tab in enumerate(book["sheets"]):
        if str(i) in proposed:
            if not tab["rows"]:
                raise UserError("На выбранном листе нет распознанных позиций.")
            try:
                out[str(i)] = validate_mapping(tab, proposed[str(i)], kind)
            except ValueError as exc:
                raise UserError(str(exc)) from exc
    if len(out) != len(proposed):
        raise UserError("Проверьте выбранные листы.")
    return out


def price_changes(before, values, perms, manual=False):
    after = {}
    warnings = []
    for field in PRICES:
        if field not in values:
            continue
        cur = before.get(field)
        val = values[field]
        if cur == val:
            continue
        if not allowed(perms, field):
            raise UserError(
                "Не хватает прав на изменение "
                + ("цены продажи." if field == "retail" else "себестоимости.")
            )
        after[field] = val
        if not manual and (
            not cur or Decimal(cur) <= 0 or abs(Decimal(val) / Decimal(cur) - 1) > Decimal("0.5")
        ):
            warnings.append("Цена изменилась более чем на 50% или ранее не задана.")
    buy = after.get("buy", before.get("buy"))
    retail = after.get("retail", before.get("retail"))
    if not manual and buy and retail and Decimal(buy) > Decimal(retail) > 0 and after:
        warnings.append("Продажа ниже себестоимости.")
    return after, list(dict.fromkeys(warnings))


def existing(line, g, run, values, perms, manual=False, idx=None):
    line.title = g["title"]
    line.good = g["id"]
    line.before = snapshot(g, run.warehouse)
    line.new_item = {}
    reason = blocked(g, run.kind)
    if reason:
        raise UserError(reason)
    if run.kind == "price":
        after, warnings = price_changes(line.before, values, perms, manual)
        after.update(products.attributes(line.before, values, perms, idx))
    else:
        if not allowed(perms, "receipt", run.warehouse):
            raise UserError("Нет права на приход на выбранный склад.")
        after = {k: values[k] for k in ("qty", "buy") if k in values}
        warnings = []
    line.after = after
    return warnings


def prepare(run, book, ref):
    idx = Index(ref["goods"])
    lines = []
    notes = list(book["notes"])
    if run.kind == "price":
        notes.append("Нулевые и пустые цены не переносятся.")
        if run.pricing.get("only_up"):
            notes.append("Обновим только позиции, у которых итоговая цена продажи выросла.")
        if (
            not any(set(spec["mapping"]) & set(PRICES) for spec in run.selection.values())
            and not run.write_fields
        ):
            notes.append(products.FIELD_NOTE)
    if len(book["sheets"]) > 1:
        notes.append(
            f"Листов в книге — {len(book['sheets'])}. Для обработки выбрано — {len(run.selection)}."
        )
    # Repricing reuses original cells and preserves manual decisions. Mapping changes
    # clear the old projection explicitly, so stale links cannot move to another row.
    previous = (
        {(prev.sheet, prev.row): prev for prev in run.lines.filter(Q(excluded=True) | Q(method="manual"))}
        if run.pk and not run._state.adding
        else {}
    )
    kept = 0
    ignored = 0
    for pos, spec in run.selection.items():
        tab = book["sheets"][int(pos)]
        before = len(lines)
        raw_rows = (
            ((n, {k: cells[i] for k, i in spec["mapping"].items()}) for n, cells in tab["rows"])
            if run.indexed
            else extract(tab, spec, run.kind)
        )
        for n, src in raw_rows:
            saved = previous.get((tab["name"], n))
            if saved and saved.method == "manual" and saved.source == src:
                if run.kind == "price":
                    values = saved.manual_values or saved.after
                    saved.manual_values = values
                    saved.after = {f: v for f, v in values.items() if f in products.fields(run)}
                    saved.group = "matched" if saved.after else "same"
                    saved.selected = bool(saved.after) and not saved.excluded
                    saved.note = "Сверено вручную." if saved.after else "Включённые поля не меняются."
                    products.filter_line(run, saved)
                saved.seq = len(lines) + 1
                saved.pk = None
                lines.append(saved)
                kept += 1
                continue
            line = Line(
                run=run,
                seq=len(lines) + 1,
                row=n,
                sheet=tab["name"],
                source=src,
                group="matched",
                excluded=bool(saved and saved.excluded),
            )
            lines.append(line)
            local = idx.find(src)
            ai_warning = ""
            if book.get("normalized"):
                from .ai_match import reconcile

                line.ai_used = run.ai_status == "ready" and str(n) not in tab["restored"]
                ai_warning = tab["flags"].get(str(n), "")
                local = reconcile(tab, n, spec, local, idx)
            g, line.method, line.candidates, reason = local
            if run.indexed:
                g = idx.items.get(tab["ids"][n - 1])
                line.method, line.candidates, reason = "catalog", [], ""
                if not g:
                    reason = "Товар больше не доступен в филиале."
            line.title = (src.get("title") or src.get("sku") or src.get("barcode") or "Без названия")[:250]
            values, errors = products.plan(run, src)
            line.after = values
            if any(src.get(k, "").startswith("⚠") for k in IDENTITY):
                errors.append("Ошибка Excel в поле товара.")
            if not any(key(src.get(f), f) for f in IDENTITY):
                errors.append("Нет признаков для поиска товара.")
            warnings = [s for s in (reason, ai_warning) if s]
            if g:
                try:
                    warnings += existing(line, g, run, values, ref["perms"], idx=idx)
                except UserError as exc:
                    errors.append(str(exc))
            if errors:
                if (
                    errors == ["Нет цены для обновления."]
                    and run.kind == "price"
                    and not set(spec["mapping"]).intersection(PRICES)
                ):
                    errors = [products.FIELD_NOTE]
                line.group = "error"
                line.note = " ".join([*errors, ai_warning]).strip()[:400]
            elif g and not line.after and run.kind == "price":
                line.group = "same"
                line.note = (ai_warning + " Выбранные поля уже актуальны.").strip()[:400]
            elif not g and not line.candidates:
                line.group = "missing"
                line.note = (
                    "Новой карточке нужны категория и единица."
                    if run.kind == "receipt"
                    else "Выберите товар вручную или пропустите строку."
                )
                line.note = (ai_warning + " " + line.note).strip()[:400]
            elif warnings:
                line.group = "check"
                line.note = " ".join(warnings)[:400]
            else:
                line.selected = not line.excluded
            products.filter_line(run, line)
        ignored += max(0, sum(n > spec["header"] for n, _ in tab["rows"]) - (len(lines) - before))
    if kept:
        notes.append(f"Сохранены ручные правки в строках — {kept}. Правило цен к ним не применялось.")
    dupes = Counter(line.good for line in lines if line.good)
    duplicates = products.duplicate_targets(lines) if run.kind == "price" else set()
    for line in lines:
        if duplicates and any(
            (k, key(line.after[k], k)) in duplicates for k in IDENTITY if k in line.after
        ):
            line.selected = False
            line.group = "check"
            line.note = "Повтор нового названия или кода. Оставьте одну позицию."
        if line.good and dupes[line.good] > 1 and line.method != "manual":
            line.selected = False
            if line.group in {"matched", "same"}:
                line.group = "check"
            line.note = ("Повтор товара в файле. Выберите одну строку. " + line.note)[:400]
    if ignored:
        notes.append(f"Пропущено строк с заголовками, итогами или без данных — {ignored}.")
    if any(v.get("uncertain") for v in run.selection.values()):
        notes.append("Не все столбцы определены уверенно. Проверьте их перед запуском.")
    return lines, notes


def stats(run):
    result = {k: {"count": 0, "selected": 0} for k in GROUPS}
    for s in (
        run.lines.order_by()
        .values("group")
        .annotate(n=Count("id"), include=Count("id", filter=Q(selected=True)))
    ):
        result[s["group"]] = {"count": s["n"], "selected": s["include"]}
    if run.kind == "receipt":
        for group, values in (
            run.lines.filter(selected=True).order_by().values_list("group", "after").iterator()
        ):
            total = Decimal(result[group].get("amount", "0")) + transaction_cost(values)
            result[group]["amount"] = format(total, "f")
    return result


def edit(line, run, ref, data):
    action = data.get("action")
    if action == "skip":
        line.selected = False
        line.excluded = True
        line.save(update_fields=["selected", "excluded"])
        return
    if action == "select":
        if line.group not in READY:
            raise UserError("Сначала проверьте строку и сохраните её.")
        if line.good and run.lines.filter(selected=True, good=line.good).exclude(pk=line.pk).exists():
            raise UserError("Эта карточка уже выбрана в другой строке.")
        line.selected = True
        line.excluded = False
        line.save(update_fields=["selected", "excluded"])
        return
    if action not in ("link", "new"):
        raise UserError("Неизвестное действие.")
    values = {}
    for field in ("retail", "buy", "qty"):
        raw = data.get(field)
        if raw in (None, "") or field == "qty" and run.kind == "price":
            continue
        value = number(raw, field == "qty")
        if not value:
            raise UserError("Укажите положительные цены с точностью до копеек и количество до тысячных.")
        values[field] = value
    if run.kind == "price":
        for f in products.ATTRS:
            if f in data and data.get(f) not in ("", None):
                v = products.attribute(data[f], f)
                if v is not None:
                    values[f] = v
        if not set(values).issubset(products.fields(run)):
            raise UserError("Поле выключено для этого запуска. Измените выбор в разделе «Что обновлять».")
        if not values:
            raise UserError("Заполните хотя бы одно из выбранных полей.")
    if not values or run.kind == "receipt" and not {"qty", "buy"}.issubset(values):
        raise UserError(
            "Укажите количество и закупочную цену."
            if run.kind == "receipt"
            else "Укажите хотя бы одну цену."
        )
    if action == "link":
        pk = positive(data.get("good"))
        g = next((x for x in ref["goods"] if x["id"] == pk), None)
        if not g:
            raise UserError("Товар не найден в выбранном филиале.")
        if run.indexed and pk != line.good:
            raise UserError("Индексировать можно только выбранную карточку.")
        existing(line, g, run, values, ref["perms"], manual=True, idx=Index(ref["goods"]))
        if run.kind == "price":
            if run.pricing.get("only_up") and not products.raised(line.before, line.after):
                raise UserError(products.FILTER_NOTE)
            line.manual_values = line.after
        if line.after and run.lines.filter(good=pk, selected=True).exclude(pk=line.pk).exists():
            raise UserError(
                "Карточка уже выбрана. Отключите повтор или объедините количество в одной строке."
            )
        line.group = "matched" if line.after else "same"
    else:
        if run.kind != "receipt" or not allowed(ref["perms"], "create"):
            raise UserError("Нет доступа к созданию товаров.", 403)
        category = positive(data.get("category"))
        unit = positive(data.get("unit"))
        if str(category) not in ref["categories"] or str(unit) not in ref["units"]:
            raise UserError("Выберите категорию и единицу измерения из справочника филиала.")
        creation = {
            "title": text(data.get("title"), 200, True),
            "sku": text(data.get("sku", ""), 80),
            "barcode": text(data.get("barcode", ""), 100),
            "unit_id": unit,
            "category_id": category,
        }
        if any(creation[k].startswith(("⚠", "=", "+", "@")) for k in IDENTITY):
            raise UserError("Проверьте название и коды нового товара.")
        idx = Index(ref["goods"])
        if any(idx.by[f].get(key(creation[f], f)) for f in IDENTITY):
            raise UserError(
                "В каталоге уже есть товар с таким названием или кодом. Сопоставьте его вручную."
            )
        line.title = creation["title"]
        line.good = None
        line.before = {}
        line.new_item = creation
        line.after = values
        line.group = "new"
    line.excluded = False
    line.method = "manual"
    line.note = "Сверено вручную." if line.after else "Изменений нет."
    line.candidates = []
    line.selected = bool(line.after)
    line.save()


def validate_launch(run, lines):
    if any(s.get("uncertain") for s in run.selection.values()):
        raise UserError("Проверьте и подтвердите столбцы.")
    if not lines:
        raise UserError("Выберите товары для запуска.")
    if run.kind == "receipt":
        if not run.warehouse:
            raise UserError("Выберите склад.")
        if len(lines) > 1000:
            raise UserError("За один раз можно принять до 1000 позиций. Разделите накладную.")
        if not norm(run.invoice):
            raise UserError("Укажите номер накладной для защиты от повторного прихода.")
    if run.kind == "price" and products.duplicate_targets(lines):
        raise UserError("Повтор нового названия или кода. Оставьте одну позицию.")
    seen = set()
    for line in lines:
        if run.kind == "price":
            products.validate_changes(run, line)
        if line.group not in READY or line.state != "review":
            raise UserError("Среди выбранных строк есть неподтверждённые.")
        if line.group == "matched":
            if not line.good or line.good in seen:
                raise UserError("Одна карточка выбрана несколько раз.")
            seen.add(line.good)
        elif run.kind == "receipt" and line.new_item:
            for field in IDENTITY:
                val = key(line.new_item.get(field), field)
                if val and (field, val) in seen:
                    raise UserError("Новые товары повторяются. Проверьте наименования и коды.")
                if val:
                    seen.add((field, val))
        else:
            raise UserError("Карточка не выбрана.")
