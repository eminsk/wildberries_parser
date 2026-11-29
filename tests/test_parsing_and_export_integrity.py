"""
Comprehensive round-trip tests for WB parsing, CDN/feedbacks edge cases,
reviews field completeness, and Excel/CSV/CLI/MCP export integrity.
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from typing import Any, Dict, Optional

import openpyxl

from wb_parser import cli
from wb_parser.client import AsyncWBClient, WBClient
from wb_parser.export import _excel_safe, rank_results_to_excel, reviews_to_excel, to_csv, to_excel
from wb_parser.mcp_server import WBMCPServer
from wb_parser.models import FeedbackInfo, WBProduct
from wb_parser.rank import RankResult
from wb_parser.reviews import ReviewItem, SmartReviewAnalyzer


class _RichMockTransport:
    def get_json(self, url: str, params: Optional[Dict[str, Any]] = None, headers: Any = None) -> Any:
        if "upstreams" in url:
            return {}
        if "default-payment.json" in url:
            return {
                "state": 0,
                "data": [{"wc_type": "Незалогиненный кошелёк", "discount_value": 3, "is_active": True}],
            }
        if "settings-front.json" in url:
            return {"variables": {"wlt1DiscountDisplayMaxPrice": 50000}}
        if "card.json" in url:
            return {
                "nm_id": 141217830,
                "imt_id": 181851928,
                "imt_name": "Кроссовки\x0b SB Dunk =TEST()",
                "subj_name": None,
                "subj_root_name": "Обувь",
                "vendor_code": "DUNK-01",
                "description": "Описание\x00 с грязным\x1f символом " + ("А" * 33000),
                "selling": {"brand_name": "Nike", "supplier_id": 626520, "supplier_name": "SneakerShop"},
                "media": {"photo_count": 2},
                "sizes_table": {
                    "values": [
                        {"tech_size": "41", "chrt_id": 1},
                        {"tech_size": "42", "chrt_id": 2},
                    ]
                },
                "options": [{"name": "Цвет", "value": "=серый\x07"}],
                "grouped_options": [
                    {
                        "group_name": "Материалы",
                        "options": [
                            {"name": "Подошва", "value": "Резина"},
                            {"name": "Цвет", "value": "Игнор дубль"},
                        ],
                    }
                ],
                "compositions": [{"name": "Кожа", "value": 80}, {"name": "Текстиль", "value": 20}],
                "full_colors": [{"nm_id": 141217830}, {"nm_id": 183855588}],
            }
        if "feedbacks1.wb.ru/feedbacks/v1/181851928" in url:
            return {
                "feedbackCountWithText": 2,
                "feedbackCount": 5,
                "valuation": "4,8",
                "feedbacks": [
                    {
                        "id": "fb-1",
                        "nmId": 141217830,
                        "productValuation": 5,
                        "pros": "+Удобные\x0b",
                        "cons": None,
                        "text": "Отличные кроссовки",
                        "matchingSize": "ok",
                        "matchingDescription": "Да",
                        "matchingPhoto": "Да",
                        "color": None,
                        "size": None,
                        "createdDate": "2026-11-29T10:00:00Z",
                        "wbUserDetails": {"name": "Ольга", "country": "RU", "hasPhoto": True},
                        "photos": [{"key": "3/abc-123", "isReady": True}],
                        "votes": {"pluses": 7, "minuses": 1},
                        "answer": {"text": "Спасибо за покупку!", "createDate": "2026-11-29T12:00:00Z"},
                        "bables": ["по размеру", "качество"],
                    },
                    {
                        "id": "fb-2",
                        "nmId": 141217830,
                        "productValuation": None,
                        "pros": "Лёгкие",
                        "cons": "-Маломерят чуть\x1f",
                        "text": "В целом доволен",
                        "matchingSize": None,
                        "color": "серый",
                        "size": "42",
                        "bables": None,
                        "answer": None,
                        "video": None,
                        "votes": {"pluses": 2, "minuses": 0},
                    },
                ],
            }
        return {}

    def ping(self, url: str = "") -> Dict[str, Any]:
        return {"ok": True, "status_code": 200, "latency_ms": 5.0, "tls": "mock"}

    def close(self) -> None:
        pass


class _RichAsyncTransport:
    def __init__(self) -> None:
        self._sync = _RichMockTransport()

    async def get_json(self, url: str, params: Optional[Dict[str, Any]] = None, headers: Any = None) -> Any:
        return self._sync.get_json(url, params=params, headers=headers)

    async def ping(self, url: str = "") -> Dict[str, Any]:
        return self._sync.ping(url)

    async def close(self) -> None:
        pass


def test_wb_null_fields_and_card_json_enrichment() -> None:
    prod = WBProduct.model_validate(
        {
            "id": 12345,
            "name": None,
            "brand": None,
            "supplier": None,
            "rating": None,
            "reviewRating": None,
            "feedback_count": None,
            "volume": None,
            "totalQuantity": 44,
            "sizes": [],
            "sizes_table": {"values": [{"tech_size": "M"}, {"tech_size": "L"}]},
            "grouped_options": [{"options": [{"name": "Материал", "value": "Хлопок"}]}],
            "compositions": [{"name": "Хлопок", "value": 100}],
            "full_colors": [{"nm_id": 12345}, {"nm_id": 67890}],
        }
    )
    assert prod.volume == 44
    assert prod.sizes == ["M", "L"]
    assert prod.specs["Материал"] == "Хлопок"
    assert prod.specs["Состав"] == "Хлопок 100%"
    assert prod.color_ids == [12345, 67890]

    fb = FeedbackInfo.model_validate(
        {
            "feedbackCountWithText": None,
            "feedbackCount": "1 250",
            "valuation": None,
            "valuationDistributionPercent": None,
            "feedbacks": None,
        }
    )
    assert fb.feedback_count == 0
    assert fb.total_feedback_count == 1250
    assert fb.feedbacks == []

    rev = ReviewItem.model_validate({"nmId": None, "productValuation": None, "bables": None, "color": None})
    assert rev.nm_id == 0
    assert rev.rating == 5
    assert rev.bables == []


def test_wb_reviews_sync_and_async_field_completeness() -> None:
    client = WBClient(transport=_RichMockTransport())
    summary = client.analyze_reviews(141217830, ai_mode="offline")

    assert summary.total_analyzed == 2
    assert summary.total_available == 5
    assert summary.photos_count == 1
    assert summary.answers_count == 1
    assert "по размеру" in summary.bables_tags

    first = summary.reviews[0]
    assert first.author == "Ольга"
    assert first.author_country == "RU"
    assert first.answer_text == "Спасибо за покупку!"
    assert first.useful_count == 7
    assert first.unuseful_count == 1
    assert first.photos == ["3/abc-123"]
    assert first.matching_description == "Да"
    assert first.matching_photo == "Да"

    async def _run() -> None:
        async with AsyncWBClient(transport=_RichAsyncTransport()) as ac:
            async_sum = await ac.analyze_reviews(141217830, ai_mode="offline")
            assert async_sum.total_analyzed == 2
            assert async_sum.reviews[0].answer_text == "Спасибо за покупку!"

    asyncio.run(_run())


def test_wb_excel_csv_cli_and_mcp_roundtrip(tmp_path: Path, monkeypatch) -> None:
    assert _excel_safe("\t=1+1") == "'\t=1+1"
    assert "\x0b" not in _excel_safe("bad\x00text\x0bhere")
    assert len(_excel_safe("X" * 35000)) == 32767

    client = WBClient(transport=_RichMockTransport())
    prod = client.get_card_cdn(141217830)
    prod.price = 4990.0
    prod.basic_price = 7990.0
    prod.wallet_price = 4840.0
    prod.wallet_discount_pct = 3.0
    prod.old_price = 5500.0
    prod.valuation = "4,8"
    prod.feedback_count = 312
    prod.volume = 17
    prod.supplier = "=ShopName"

    xlsx_path = to_excel([prod], tmp_path / "wb_full.xlsx")
    wb = openpyxl.load_workbook(xlsx_path)
    ws = wb.active
    assert ws.cell(row=2, column=1).value == 141217830
    assert "\x0b" not in ws.cell(row=2, column=3).value
    assert ws.cell(row=2, column=11).value == 4.8  # numeric rating
    assert ws.cell(row=2, column=18).value == 3.0  # wallet_discount_pct
    assert ws.cell(row=2, column=19).value == 5500.0  # old_price
    assert ws.cell(row=2, column=20).value == "'=ShopName"  # formula guarded supplier
    assert ws.cell(row=2, column=21).value == "DUNK-01"
    assert ws.cell(row=2, column=22).value == "41, 42"
    assert len(ws.cell(row=2, column=24).value) == 32767
    assert "basket-10.wbbasket.ru" in ws.cell(row=2, column=25).value
    assert ws.cell(row=2, column=26).value == prod.collected_at

    csv_path = to_csv([prod], tmp_path / "wb_full.csv")
    csv_text = csv_path.read_text(encoding="utf-8-sig")
    assert "'=ShopName" in csv_text
    assert "DUNK-01" in csv_text

    # Rank Excel round-trip with control chars & brand
    rank_xlsx = rank_results_to_excel(
        [RankResult(nm_id=141217830, query="=q", position=2, page=1, page_position=2, title="Kross\x0b", brand="Nike", price=4990.0)],
        tmp_path / "rank.xlsx",
    )
    rwb = openpyxl.load_workbook(rank_xlsx)
    assert rwb.active.cell(row=2, column=8).value == "Kross"
    assert rwb.active.cell(row=2, column=12).value == "Nike"

    # Reviews Excel round-trip
    summary = client.analyze_reviews(141217830, ai_mode="offline")
    rev_xlsx = reviews_to_excel(summary, tmp_path / "reviews.xlsx")
    rbook = openpyxl.load_workbook(rev_xlsx)
    rws = rbook["WB Reviews"]
    assert rws.cell(row=2, column=3).value == "'+Удобные"
    assert rws.cell(row=2, column=10).value == "Спасибо за покупку!"
    assert rws.cell(row=2, column=11).value == "Ольга"
    assert rws.cell(row=2, column=12).value == "RU"
    assert rws.cell(row=2, column=13).value == 7
    assert rws.cell(row=2, column=15).value == "по размеру, качество"
    assert rws.cell(row=2, column=16).value == 1
    assert rws.cell(row=2, column=17).value == "3/abc-123"
    assert rws.cell(row=2, column=20).value == "fb-1"
    ais = rbook["AI Summary"]
    ai_map = {ais.cell(row=r, column=1).value: ais.cell(row=r, column=2).value for r in range(1, ais.max_row + 1)}
    assert ai_map["Теги отзывов (bables)"] == "по размеру, качество"
    assert ai_map["Отзывов с фото"] == 1
    assert ai_map["Ответов продавца"] == 1

    # CLI `reviews -o file.xlsx` must write valid .xlsx (NOT JSON)
    cli_xlsx = tmp_path / "cli_reviews.xlsx"
    monkeypatch.setattr(cli, "_build_client", lambda args: WBClient(transport=_RichMockTransport()))
    monkeypatch.setattr(sys, "argv", ["wb-parser", "reviews", "141217830", "--mode", "offline", "-o", str(cli_xlsx)])
    assert cli.main() == 0
    cli_wb = openpyxl.load_workbook(cli_xlsx)
    assert "WB Reviews" in cli_wb.sheetnames

    # MCP `wb_smart_reviews` with `excel_path`
    mcp_xlsx = tmp_path / "mcp_reviews.xlsx"
    srv = WBMCPServer(client=WBClient(transport=_RichMockTransport()))
    resp = srv.handle_request(
        {
            "jsonrpc": "2.0",
            "id": 99,
            "method": "tools/call",
            "params": {
                "name": "wb_smart_reviews",
                "arguments": {"target": "141217830", "ai_mode": "offline", "excel_path": str(mcp_xlsx)},
            },
        }
    )
    assert resp["result"]["structuredContent"]["answers_count"] == 1
    assert openpyxl.load_workbook(mcp_xlsx)["WB Reviews"].cell(row=2, column=10).value == "Спасибо за покупку!"
