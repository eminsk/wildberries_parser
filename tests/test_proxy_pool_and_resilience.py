"""Regression tests for WB ProxyPool, x-wbaas-token UA alignment, preset redirect, SQLite closing, Async wallet/client parity, Bot, CLI, MCP, and GUI."""

from __future__ import annotations

import asyncio
import base64
from pathlib import Path
import tempfile
from unittest.mock import MagicMock, patch

import pytest

from wb_parser import (
    AsyncWBClient,
    ProxyPool,
    WBAntiBotError,
    WBClient,
    WBConfig,
    WBPriceTracker,
    WBProduct,
    WBRankTracker,
    WBRateLimitError,
    WBTelegramBot,
    WBValidationError,
    WBWalletCalculator,
    extract_wbaas_user_agent,
    has_masked_proxy_password,
    normalize_proxy_url,
    parse_proxy_list,
)
from wb_parser.cli import main as cli_main
from wb_parser.gui.app import WBGUIConfig, classify_proxy_error, resolve_gui_proxy_context
from wb_parser.http import AsyncWBTransport, HttpResponse, SyncWBTransport
from wb_parser.mcp_server import WBMCPServer
from wb_parser.proxy_pool import DEFAULT_IMPERSONATE_POOL


def _make_sample_wbaas_token(ua: str) -> str:
    payload = base64.b64encode(f"0|203.0.113.1|{ua}|1780000000".encode("utf-8")).decode("ascii")
    return f"1.1000.hash1.{payload}.sig"


class TestWBProxyAndWbaasAlignment:
    def test_six_formats_and_masked_rejection(self) -> None:
        assert normalize_proxy_url("http://u:p@203.0.113.10:8080") == "http://u:p@203.0.113.10:8080"
        assert normalize_proxy_url("u:p@203.0.113.10:8080") == "http://u:p@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080@u:p") == "http://u:p@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080:u:p") == "http://u:p@203.0.113.10:8080"
        assert normalize_proxy_url("u:p:203.0.113.10:8080") == "http://u:p@203.0.113.10:8080"
        assert normalize_proxy_url("203.0.113.10:8080") == "http://203.0.113.10:8080"
        assert has_masked_proxy_password("http://u:***@203.0.113.10:8080") is True
        with pytest.raises(WBValidationError):
            SyncWBTransport(proxy="203.0.113.10:8080:u:***")

    def test_wbaas_token_user_agent_and_sec_ch_ua_extracted(self) -> None:
        ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/148.0.0.0 Safari/537.36"
        tok = _make_sample_wbaas_token(ua)
        assert extract_wbaas_user_agent(wbaas_token=tok) == ua

        tr = SyncWBTransport(wbaas_token=tok, direct_min_interval=0.0)
        hdrs = tr.build_headers()
        assert hdrs["User-Agent"] == ua
        assert hdrs["x-wbaas-token"] == tok
        assert 'v="148"' in hdrs["sec-ch-ua"]
        assert hdrs["sec-ch-ua-platform"] == '"Windows"'
        tr.close()


class TestWBTransportResilience:
    def test_direct_ip_caps_retries_and_avoids_safari180(self) -> None:
        assert "safari180_ios" not in DEFAULT_IMPERSONATE_POOL
        assert DEFAULT_IMPERSONATE_POOL == ("chrome136", "chrome131", "chrome124", "safari184_ios")

        tr = SyncWBTransport(max_retries=5, direct_min_interval=0.0, impersonate="auto")
        profiles = []

        def fake_raw(url, params=None, headers=None, proxy=None, impersonate=None):
            profiles.append(impersonate)
            return HttpResponse(status_code=429, text="rate", content=b"rate", headers={})

        with patch.object(tr, "_raw_get", side_effect=fake_raw), patch("wb_parser.http.time.sleep"):
            with pytest.raises(WBRateLimitError):
                tr.get_json("https://cdn.wbbasket.ru/api/v3/upstreams")

        assert len(profiles) == 2
        assert profiles[0] != profiles[1]
        tr.close()

    def test_rotate_proxy_discards_session_and_pool_failover(self) -> None:
        tr = SyncWBTransport(
            proxy="203.0.113.10:8080:u:p",
            proxy_change_url="https://changeip.mobileproxy.space/?proxy_key=xyz&format=json",
            impersonate="auto",
        )
        old_session = tr._cffi_session or tr._httpx_client or tr._requests_session
        old_imp = tr.impersonate
        with patch("wb_parser.http.httpx.Client") as mock_cli, patch("wb_parser.http.time.sleep"):
            mock_cli.return_value.__enter__.return_value.get.return_value = MagicMock(status_code=200)
            assert tr.rotate_proxy() is True
        assert tr.ip_rotations == 1
        assert tr.impersonate != old_imp
        assert (tr._cffi_session or tr._httpx_client or tr._requests_session) is not old_session
        tr.close()

        proxies = ["203.0.113.1:8000", "203.0.113.2:8000"]
        pool_tr = SyncWBTransport(proxies=proxies, proxy_min_interval=0.0)

        def fake_pool_raw(url, params=None, headers=None, proxy=None, impersonate=None):
            if proxy == "http://203.0.113.1:8000":
                return HttpResponse(status_code=498, text="wbaas", content=b"wbaas", headers={"server": "wbaas"})
            return HttpResponse(status_code=200, text='{"ok": true}', content=b'{"ok": true}', headers={})

        with patch.object(pool_tr, "_raw_get", side_effect=fake_pool_raw):
            assert pool_tr.get_json("https://example.org/test") == {"ok": True}
        assert pool_tr.proxy_pool is not None and pool_tr.proxy_pool.healthy_count() == 1
        pool_tr.close()


class TestWBSQLitePresetAndAsyncParity:
    def test_windows_sqlite_tempdir_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            db_path = Path(tmpdir) / "wb_prices.db"
            pt = WBPriceTracker(db_path)
            pt.track_products([WBProduct(id=141217830, name="Sneakers", price=5000)])
            assert pt.get_price_drops() == []

            fake_client = MagicMock()
            fake_client.fetch_search_page.return_value = [WBProduct(id=141217830, name="Sneakers", price=5000)]
            rt = WBRankTracker(fake_client, db_path=db_path)
            rank_res = rt.check_rank(141217830, "кроссовки")
            assert rank_res.position == 1
            assert len(rt.get_history(141217830, "кроссовки")) == 1

    def test_preset_redirect_and_async_wallet_client_parity(self) -> None:
        class _DualTransport:
            async def get_json(self, url, params=None, headers=None):
                if "upstreams" in url:
                    return {"recommend": {"mediabasket_route_map": [{"hosts": [{"host": "basket-01.wbbasket.ru", "vol_range_from": 0, "vol_range_to": 9999}]}]}}
                if "default-payment.json" in url:
                    return {"state": 0, "data": [{"is_active": True, "wc_type": "Незалогиненный кошелёк", "discount_value": 5}]}
                if "settings-front.json" in url:
                    return {"variables": {"wlt1DiscountDisplayMaxPrice": 100000, "pricesDeltaToShowSale": 1}}
                if "u-search" in url:
                    return {"shardKey": "men_shoes", "query": "preset=987654"}
                if "catalog/men_shoes/v2/catalog" in url:
                    assert params and params.get("preset") == "987654"
                    return {"data": {"products": [{"id": 141217830, "name": "Dunk Low", "root": 9001, "sizes": [{"price": {"product": 1000000, "basic": 1200000}}]}]}}
                if "detail" in url:
                    return {"data": {"products": [{"id": 141217830, "name": "Dunk Low", "root": 9001, "sizes": [{"price": {"product": 1000000, "basic": 1200000}}]}]}}
                if "card.json" in url:
                    return {"nm_id": 141217830, "imt_name": "Dunk Low", "subj_name": "Кеды"}
                if "feedbacks" in url:
                    return {"feedbackCount": 12, "valuation": "4.9"}
                return {}

            async def ping(self, url):
                return {"ok": True, "status_code": 200, "blocked": False, "latency_ms": 12.0}

            async def close(self):
                return None

        async def run() -> None:
            with tempfile.TemporaryDirectory() as tmpdir:
                db = Path(tmpdir) / "async_wb.db"
                client = AsyncWBClient(transport=_DualTransport(), tracker_db=db)
                assert isinstance(client.wallet, WBWalletCalculator)
                wres = await client.wallet_price(1000)
                assert wres.applied is True and wres.wallet_price == 950.0
                search_res = await client.search("кроссовки preset", max_pages=1, limit=10)
                assert len(search_res) == 1
                assert search_res[0].id == 141217830
                assert search_res[0].wallet_price == 9500.0
                assert len(client.tracker.get_history(141217830)) >= 1
                await client.close()

        asyncio.run(run())

    def test_wb_config_from_toml(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            p = Path(tmpdir) / "wb.toml"
            p.write_text('[wildberries]\nproxies = ["203.0.113.1:8001", "203.0.113.2:8002"]\nimpersonate = "chrome131"\n', encoding="utf-8")
            cfg = WBConfig.from_file(p)
            client = WBClient.from_config(cfg, tracker_db=None)
            assert client.transport.has_proxy_pool is True
            assert client.transport.impersonate == "chrome131"
            client.close()


class TestWBBotCLIMCPGUI:
    def test_bot_proxies_and_tg_proxy_commands(self) -> None:
        bot = WBTelegramBot(bot_token="123:ABC", proxy="203.0.113.10:8000:u:secret")
        sent = []

        class _FakeNotifier:
            def send_message(self, text, **kwargs):
                sent.append(text)
                return True

        with patch.object(bot, "_new_notifier", side_effect=lambda *a, **kw: _FakeNotifier()):
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/proxies 203.0.113.1:8001:u1:p1\n203.0.113.2:8002:u2:p2"}})
            assert len(bot.proxies) == 2
            assert "p1" not in sent[-1]
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/tg_proxy socks5://127.0.0.1:1080"}})
            assert bot.tg_proxy == "socks5://127.0.0.1:1080"
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/proxy off"}})
            assert bot.proxy is None
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/proxies off"}})
            assert bot.proxies == []
            bot.handle_update({"message": {"chat": {"id": 1}, "text": "/tg_proxy off"}})
            assert bot.tg_proxy is None

    def test_mcp_cli_and_gui_helpers(self) -> None:
        with patch.dict("os.environ", {"WB_PROXIES": "203.0.113.1:8001,203.0.113.2:8002", "WB_TG_PROXY": "socks5://127.0.0.1:1080"}):
            srv = WBMCPServer()
            assert srv.tg_proxy == "socks5://127.0.0.1:1080"
            assert srv.client.transport.has_proxy_pool is True
            srv.client.close()

        with pytest.raises(SystemExit) as se:
            cli_main(["search", "--help"])
        assert se.value.code == 0

        ctx = resolve_gui_proxy_context("203.0.113.10:8080:u:p", "203.0.113.11:8081:u2:p2", "wb_key")
        assert ctx["mode"] == "pool" and len(ctx["proxies"]) == 1
        with pytest.raises(ValueError):
            resolve_gui_proxy_context("http://u:***@203.0.113.10:8080", "", "")
        msg, color = classify_proxy_error(status_code=498, blocked=True)
        assert "498" in msg and color == "#ef4444"
        assert WBGUIConfig().proxies_text == ""
