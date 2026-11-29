"""
Multi-format exporters for Wildberries Parser SDK:
Styled Excel (.xlsx), UTF-8 BOM CSV, JSON, JSONL, and Pandas DataFrame.
"""

from __future__ import annotations

import csv
import json
import re
from pathlib import Path
from typing import Any, List, Union

from wb_parser.models import WBProduct

_EXCEL_ILLEGAL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x0c\x0e-\x1f]")
_EXCEL_MAX_CELL_CHARS = 32767
_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def _strip_illegal_xml(value: str) -> str:
    """Remove XML 1.0 control chars forbidden by OpenPyXL/Excel and enforce 32,767-char cap."""
    cleaned = _EXCEL_ILLEGAL_CHARS_RE.sub("", value)
    if len(cleaned) > _EXCEL_MAX_CELL_CHARS:
        cleaned = cleaned[: _EXCEL_MAX_CELL_CHARS - 3] + "..."
    return cleaned


def _excel_safe(value: Any) -> Any:
    """Sanitize Excel/CSV cell values (strip illegal XML chars & neutralize formula injection)."""
    if not isinstance(value, str):
        return value
    cleaned = _strip_illegal_xml(value)
    stripped = cleaned.lstrip()
    if cleaned.startswith(_FORMULA_PREFIXES) or stripped.startswith(("=", "+", "-", "@")):
        return "'" + cleaned
    return cleaned


def _safe_url(url: Any) -> str:
    """Clean control characters from hyperlink URLs and verify http(s) scheme."""
    if not isinstance(url, str):
        return ""
    cleaned = _EXCEL_ILLEGAL_CHARS_RE.sub("", url).strip()
    if cleaned.startswith(("http://", "https://")):
        return cleaned
    return ""


def to_json(products: List[WBProduct], filepath: Union[str, Path], indent: int = 2) -> Path:
    """Export products to formatted UTF-8 JSON file."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = [p.to_dict() for p in products]
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=indent), encoding="utf-8")
    return path


def to_jsonl(products: List[WBProduct], filepath: Union[str, Path]) -> Path:
    """Export products to newline-delimited JSON Lines (JSONL) file."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        for p in products:
            f.write(p.to_json() + "\n")
    return path


def to_csv(
    products: List[WBProduct],
    filepath: Union[str, Path],
    delimiter: str = ";",
) -> Path:
    """Export products to UTF-8 BOM CSV (opens cleanly in Russian Excel without encoding garbling)."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    fieldnames = [
        "nm_id",
        "root_id",
        "name",
        "brand",
        "subject",
        "price",
        "wallet_price",
        "wallet_discount_pct",
        "basic_price",
        "discount_pct",
        "old_price",
        "price_drop",
        "rating",
        "review_rating",
        "valuation",
        "feedback_count",
        "volume",
        "supplier_id",
        "supplier",
        "vendor_code",
        "sizes",
        "url",
        "image_links",
        "description",
        "specs",
        "collected_at",
    ]

    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames, delimiter=delimiter)
        writer.writeheader()
        for p in products:
            specs_str = "; ".join(f"{k}: {v}" for k, v in p.specs.items())
            writer.writerow(
                {
                    "nm_id": p.id,
                    "root_id": p.root,
                    "name": _excel_safe(p.name),
                    "brand": _excel_safe(p.brand),
                    "subject": _excel_safe(p.subject),
                    "price": p.price,
                    "wallet_price": p.wallet_price if p.wallet_price is not None else "",
                    "wallet_discount_pct": p.wallet_discount_pct if p.wallet_discount_pct is not None else "",
                    "basic_price": p.basic_price,
                    "discount_pct": p.discount,
                    "old_price": p.old_price if p.old_price is not None else "",
                    "price_drop": p.price_drop if p.price_drop is not None else "",
                    "rating": p.rating,
                    "review_rating": p.review_rating,
                    "valuation": _excel_safe(p.valuation),
                    "feedback_count": p.feedback_count,
                    "volume": p.volume,
                    "supplier_id": p.supplier_id,
                    "supplier": _excel_safe(p.supplier),
                    "vendor_code": _excel_safe(p.vendor_code),
                    "sizes": _excel_safe(", ".join(p.sizes)),
                    "url": _safe_url(p.url) or _excel_safe(p.url),
                    "image_links": _excel_safe(p.image_links_str),
                    "description": _excel_safe(p.description),
                    "specs": _excel_safe(specs_str),
                    "collected_at": _excel_safe(p.collected_at),
                }
            )
    return path


def to_excel(
    products: List[WBProduct],
    filepath: Union[str, Path],
    sheet_name: str = "Wildberries Catalog",
) -> Path:
    """Export products to a styled `.xlsx` spreadsheet with clickable WB links and price-drop highlights."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)

    try:
        import openpyxl
        from openpyxl.styles import Alignment, Font, PatternFill
        from openpyxl.utils import get_column_letter
    except ImportError:  # pragma: no cover
        return to_csv(products, path.with_suffix(".csv"))

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = sheet_name[:31]

    headers = [
        "Артикул (nm_id)",
        "Root ID (imt_id)",
        "Название",
        "Бренд",
        "Категория",
        "Цена (₽)",
        "С WB Кошельком (₽)",
        "До скидки (₽)",
        "Скидка (%)",
        "Снижение цены (₽)",
        "Рейтинг",
        "Отзывы (текст)",
        "Остаток",
        "ID продавца",
        "Ссылка WB",
        "Главное фото (.webp)",
        "Характеристики",
        "Скидка Кошелька (%)",
        "Старая цена (₽)",
        "Продавец",
        "Артикул продавца",
        "Размеры",
        "Рейтинг (отзывы)",
        "Описание",
        "Все фото",
        "Дата сбора",
    ]

    header_fill = PatternFill(start_color="4C1D95", end_color="4C1D95", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    drop_fill = PatternFill(start_color="DCFCE7", end_color="DCFCE7", fill_type="solid")
    link_font = Font(color="2563EB", underline="single")
    wrap_align = Alignment(vertical="top", wrap_text=True)

    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        cell = ws.cell(row=1, column=col_idx)
        cell.fill = header_fill
        cell.font = header_font
        cell.alignment = Alignment(horizontal="center", vertical="center")

    ws.freeze_panes = "A2"

    for row_idx, p in enumerate(products, start=2):
        specs_str = "\n".join(f"{k}: {v}" for k, v in p.specs.items())
        clean_links = [_safe_url(u) or _strip_illegal_xml(str(u)) for u in p.image_links if u]
        main_img = clean_links[0] if clean_links else ""
        safe_url = _safe_url(p.url)
        drop_val = p.price_drop if p.price_drop is not None else 0

        rating_num: Any = p.rating
        if p.valuation:
            try:
                rating_num = float(str(p.valuation).replace(",", ".").strip())
            except (TypeError, ValueError):
                rating_num = p.rating

        row_values = [
            p.id,
            p.root,
            _excel_safe(p.name),
            _excel_safe(p.brand),
            _excel_safe(p.subject),
            p.price,
            p.wallet_price if p.wallet_price is not None else "",
            p.basic_price,
            p.discount,
            drop_val if drop_val > 0 else "",
            rating_num,
            p.feedback_count,
            p.volume,
            p.supplier_id,
            safe_url or _excel_safe(p.url),
            main_img,
            _excel_safe(specs_str),
            p.wallet_discount_pct if p.wallet_discount_pct is not None else "",
            p.old_price if p.old_price is not None else "",
            _excel_safe(p.supplier),
            _excel_safe(p.vendor_code),
            _excel_safe(", ".join(p.sizes)),
            p.review_rating or rating_num,
            _excel_safe(p.description),
            _excel_safe("\n".join(clean_links)),
            _excel_safe(p.collected_at),
        ]
        ws.append(row_values)

        if safe_url:
            c_url = ws.cell(row=row_idx, column=15)
            c_url.hyperlink = safe_url
            c_url.font = link_font

        if main_img.startswith(("http://", "https://")):
            c_img = ws.cell(row=row_idx, column=16)
            c_img.hyperlink = main_img
            c_img.font = link_font

        if drop_val > 0:
            ws.cell(row=row_idx, column=6).fill = drop_fill
            ws.cell(row=row_idx, column=10).fill = drop_fill

        for wrap_col in (17, 24, 25):
            ws.cell(row=row_idx, column=wrap_col).alignment = wrap_align

    col_widths = {
        1: 16, 2: 16, 3: 42, 4: 20, 5: 20, 6: 12, 7: 18, 8: 14, 9: 12,
        10: 16, 11: 10, 12: 14, 13: 10, 14: 14, 15: 36, 16: 36, 17: 44,
        18: 16, 19: 14, 20: 24, 21: 18, 22: 22, 23: 14, 24: 48, 25: 38, 26: 24,
    }
    for col_idx, width in col_widths.items():
        ws.column_dimensions[get_column_letter(col_idx)].width = width

    if products:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(products) + 1}"

    wb.save(str(path))
    return path


def rank_results_to_excel(
    results: List[Any],
    filepath: Union[str, Path],
    sheet_name: str = "WB Search Ranks",
) -> Path:
    """Export search position tracker results (`RankResult`) to styled Excel `.xlsx`."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _strip_illegal_xml(sheet_name)[:31] or "WB Search Ranks"

    headers = [
        "Артикул (nm_id)",
        "Ключевой запрос",
        "Позиция в выдаче",
        "Страница",
        "Слот на стр.",
        "Прошлая позиция",
        "Динамика",
        "Название",
        "Цена (₽)",
        "WB Кошелёк (₽)",
        "Время проверки",
        "Бренд",
    ]
    ws.append(headers)
    header_fill = PatternFill(start_color="4C1D95", end_color="4C1D95", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    for r in results:
        delta = ""
        if getattr(r, "rank_delta", None) is not None:
            delta = f"+{r.rank_delta}" if r.rank_delta > 0 else str(r.rank_delta)
        ws.append([
            r.nm_id,
            _excel_safe(r.query),
            r.position if r.position is not None else "Не найден",
            r.page if r.page is not None else "",
            r.page_position if r.page_position is not None else "",
            r.previous_position if r.previous_position is not None else "",
            _excel_safe(delta) if isinstance(delta, str) else delta,
            _excel_safe(getattr(r, "title", "")),
            getattr(r, "price", 0.0),
            getattr(r, "wallet_price", "") or "",
            _excel_safe(str(getattr(r, "checked_at", ""))),
            _excel_safe(getattr(r, "brand", "")),
        ])

    for i, w in enumerate([16, 30, 18, 10, 12, 16, 12, 38, 12, 16, 26, 20], start=1):
        ws.column_dimensions[get_column_letter(i)].width = w
    if results:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(results) + 1}"
    wb.save(str(path))
    return path


def reviews_to_excel(
    summary: Any,
    filepath: Union[str, Path],
    sheet_name: str = "WB Reviews",
) -> Path:
    """Export Wildberries review summary (AI pros/cons + size fit + complete review fields) to `.xlsx`."""
    path = Path(filepath)
    path.parent.mkdir(parents=True, exist_ok=True)
    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill
    from openpyxl.utils import get_column_letter

    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = _strip_illegal_xml(sheet_name)[:31] or "WB Reviews"

    headers = [
        "nm_id",
        "Оценка",
        "Плюсы",
        "Недостатки",
        "Комментарий",
        "Соответствие размера",
        "Цвет",
        "Размер",
        "Дата",
        "Ответ продавца",
        "Автор",
        "Страна",
        "Полезно (+)",
        "Неполезно (-)",
        "Теги (bables)",
        "Фото",
        "Ссылки / ключи фото",
        "Соответствие описанию",
        "Соответствие фото",
        "ID отзыва",
    ]
    header_fill = PatternFill(start_color="4C1D95", end_color="4C1D95", fill_type="solid")
    header_font = Font(bold=True, color="FFFFFF", size=11)
    ws.append(headers)
    for col_idx in range(1, len(headers) + 1):
        c = ws.cell(row=1, column=col_idx)
        c.fill = header_fill
        c.font = header_font
        c.alignment = Alignment(horizontal="center", vertical="center")
    ws.freeze_panes = "A2"

    reviews = getattr(summary, "reviews", []) or []
    for r in reviews:
        ans_text = str(getattr(r, "answer_text", "") or "").strip()
        reply_cell = ans_text if ans_text else ("Да" if getattr(r, "has_answer", False) else "Нет")
        photos = list(getattr(r, "photos", []) or [])
        bables = list(getattr(r, "bables", []) or [])
        ws.append([
            getattr(r, "nm_id", 0) or getattr(summary, "nm_id", 0),
            getattr(r, "rating", 5),
            _excel_safe(str(getattr(r, "pros", "") or "")),
            _excel_safe(str(getattr(r, "cons", "") or "")),
            _excel_safe(str(getattr(r, "text", "") or "")),
            _excel_safe(str(getattr(r, "matching_size", "") or "")),
            _excel_safe(str(getattr(r, "color", "") or "")),
            _excel_safe(str(getattr(r, "size", "") or "")),
            _excel_safe(str(getattr(r, "created_date", "") or "")),
            _excel_safe(reply_cell),
            _excel_safe(str(getattr(r, "author", "") or "")),
            _excel_safe(str(getattr(r, "author_country", "") or "")),
            int(getattr(r, "useful_count", 0) or 0),
            int(getattr(r, "unuseful_count", 0) or 0),
            _excel_safe(", ".join(str(b) for b in bables)),
            len(photos),
            _excel_safe("\n".join(str(ph) for ph in photos)),
            _excel_safe(str(getattr(r, "matching_description", "") or "")),
            _excel_safe(str(getattr(r, "matching_photo", "") or "")),
            _excel_safe(str(getattr(r, "id", "") or "")),
        ])

    wide_cols = {3: 28, 4: 28, 5: 36, 10: 32, 15: 24, 17: 32}
    for col_idx in range(1, len(headers) + 1):
        ws.column_dimensions[get_column_letter(col_idx)].width = wide_cols.get(col_idx, 15)
    if reviews:
        ws.auto_filter.ref = f"A1:{get_column_letter(len(headers))}{len(reviews) + 1}"

    ws2 = wb.create_sheet("AI Summary")
    fit_str = ", ".join(f"{k}: {v}" for k, v in (getattr(summary, "size_fit", {}) or {}).items()) or "н/д"
    bables_str = ", ".join(str(t) for t in (getattr(summary, "bables_tags", []) or [])) or "—"
    rdist = getattr(summary, "rating_distribution", {}) or {}
    rdist_str = ", ".join(f"{k}★: {rdist.get(k, 0)}" for k in (5, 4, 3, 2, 1))
    ws2.append(["Параметр", "Значение"])
    ws2.append(["nm_id", getattr(summary, "nm_id", "")])
    ws2.append(["root_id", getattr(summary, "root_id", "")])
    ws2.append(["Товар", _excel_safe(str(getattr(summary, "product_name", "") or ""))])
    ws2.append(["Средний рейтинг", getattr(summary, "avg_rating", 0.0)])
    ws2.append([
        "Проанализировано / Всего",
        f"{getattr(summary, 'total_analyzed', 0)} / {getattr(summary, 'total_available', 0)}",
    ])
    ws2.append(["Размерная сетка", _excel_safe(fit_str)])
    ws2.append(["Теги отзывов (bables)", _excel_safe(bables_str)])
    ws2.append(["Отзывов с фото", getattr(summary, "photos_count", sum(len(getattr(r, "photos", []) or []) for r in reviews))])
    ws2.append(["Ответов продавца", getattr(summary, "answers_count", sum(1 for r in reviews if getattr(r, "has_answer", False)))])
    ws2.append(["Распределение оценок", _excel_safe(rdist_str)])
    ws2.append(["Режим AI", _excel_safe(str(getattr(summary, "summary_mode", "offline") or "offline"))])
    ws2.append([])
    ws2.append(["Главные плюсы", "Главные минусы"])

    pros = list(getattr(summary, "top_pros", []) or [])
    cons = list(getattr(summary, "top_cons", []) or [])
    for i in range(max(len(pros), len(cons))):
        ws2.append([
            _excel_safe(str(pros[i])) if i < len(pros) else "",
            _excel_safe(str(cons[i])) if i < len(cons) else "",
        ])

    ws2.column_dimensions["A"].width = 45
    ws2.column_dimensions["B"].width = 45

    wb.save(str(path))
    return path


def to_dataframe(products: List[WBProduct]) -> Any:
    """Convert products to a `pandas.DataFrame` (requires `pandas` optional dependency)."""
    try:
        import pandas as pd
    except ImportError as exc:  # pragma: no cover
        raise ImportError("pandas is required for to_dataframe(): uv add pandas") from exc
    return pd.DataFrame([p.to_dict() for p in products])
