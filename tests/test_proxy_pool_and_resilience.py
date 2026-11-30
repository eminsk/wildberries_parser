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
    MobileProxySpace,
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
    is_safari_impersonate,
    load_own_cookies_bundle,
    normalize_proxy_url,
    parse_proxy_list,
    save_own_cookies_bundle,
)
from wb_parser.browser import _browser_proxy_context
from wb_parser.cli import main as cli_main
from wb_parser.client import SEARCH_ENDPOINTS, _resolve_preset_redirect_urls
from wb_parser.gui.app import (
    WBGUIConfig,
    _parse_int,
    _split_rank_pair_line,
    classify_proxy_error,
    compute_gui_url_pause,
    resolve_gui_proxy_context,
)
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
    def test_direct_ip_caps_retries_and_uses_safari_first(self) -> None:
        assert is_safari_impersonate(DEFAULT_IMPERSONATE_POOL[0])
        assert "safari184_ios" in DEFAULT_IMPERSONATE_POOL
        assert "chrome136" in DEFAULT_IMPERSONATE_POOL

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


class TestAvitoSDKParityAndWBVerification:
    def test_safari_ios_clean_headers_and_own_cookies_bundle(self) -> None:
        with patch("wb_parser.http.CURL_CFFI_AVAILABLE", True):
            tr = SyncWBTransport(direct_min_interval=0.0)
            try:
                assert is_safari_impersonate(tr.impersonate)
                hdrs = tr.build_headers()
                assert "User-Agent" not in hdrs
                assert "Accept-Language" not in hdrs
                assert "Origin" not in hdrs
                assert hdrs["Referer"] == "https://www.wildberries.ru/"
            finally:
                tr.close()

        chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136.0.0.0 Safari/537.36"
        with tempfile.TemporaryDirectory() as tmp:
            bundle_path = Path(tmp) / "own_cookies.json"
            save_own_cookies_bundle(
                bundle_path,
                cookies="x_wbaas_token=tok123; _wbauid=999",
                user_agent=chrome_ua,
            )
            c_dict, loaded_ua, fp, wbaas = load_own_cookies_bundle(bundle_path)
            assert c_dict["_wbauid"] == "999"
            assert wbaas == "tok123"
            assert loaded_ua == chrome_ua
            assert fp is not None and fp.get("impersonate") == "chrome136"

            with WBClient(
                cookies=c_dict,
                wbaas_token=wbaas,
                user_agent=loaded_ua,
                fingerprint=fp,
                direct_min_interval=0.0,
            ) as client:
                assert client.transport.impersonate == "chrome136"
                req_hdrs = client.transport.build_headers()
                assert req_hdrs["User-Agent"] == chrome_ua
                assert req_hdrs["x-wbaas-token"] == "tok123"
                assert "136" in req_hdrs.get("sec-ch-ua", "")

    def test_curl77_recovery_and_double_asterisk_mask(self) -> None:
        assert has_masked_proxy_password("http://user:**@203.0.113.5:8080") is True
        tr = SyncWBTransport(max_retries=2, direct_min_interval=0.0)
        calls = []

        class _FakeResp:
            status_code = 200
            text = '{"ok": true}'
            content = b'{"ok": true}'
            headers = {"content-type": "application/json"}

        fake_session = MagicMock()

        def fake_get(*args, **kwargs):
            calls.append(kwargs.get("verify"))
            if len(calls) == 1:
                raise RuntimeError("curl: (77) error setting certificate verify locations")
            return _FakeResp()

        fake_session.get.side_effect = fake_get
        with patch.object(tr, "_get_or_create_client", return_value=("cffi", fake_session)):
            data = tr.get_json("https://cdn.wbbasket.ru/api/v3/upstreams")
        assert data == {"ok": True}
        assert len(calls) == 2
        assert tr.verify is False
        tr.close()

    def test_browser_proxy_context_mobileproxy_and_search_rank_helpers(self) -> None:
        with _browser_proxy_context("203.0.113.40:8080:myuser:mypass") as local_proxy:
            assert local_proxy is not None and local_proxy.startswith("http://127.0.0.1:")

        url = MobileProxySpace("abc-key-77").change_url or ""
        assert "proxy_key=abc-key-77" in url and "changeip.mobileproxy.space" in url
        assert MobileProxySpace.build_change_url("abc-key-77") == url

        assert "https://search.wb.ru/exactmatch/ru/common/v4/search" not in SEARCH_ENDPOINTS
        preset_urls, preset_id = _resolve_preset_redirect_urls(
            {"shardKey": "men/shoes", "query": "preset=100500"}
        ) or ((), "")
        assert preset_id == "100500"
        assert preset_urls[0].startswith("https://www.wildberries.ru/__internal/catalog/")
        assert preset_urls[1].startswith("https://catalog.wb.ru/catalog/")

        assert _split_rank_pair_line("141217830 : кроссовки sb dunk") == ("141217830", "кроссовки sb dunk")
        assert _split_rank_pair_line("141217830 кроссовки sb dunk - белые") == (
            "141217830",
            "кроссовки sb dunk - белые",
        )
        assert _split_rank_pair_line("https://www.wildberries.ru/catalog/141217830/detail.aspx : кеды") == (
            "https://www.wildberries.ru/catalog/141217830/detail.aspx",
            "кеды",
        )
        assert _parse_int("bad", 3) == 3
        assert compute_gui_url_pause(1, total_targets=2, has_proxy=False) >= 1.0

        with WBClient(direct_min_interval=0.0) as client:
            with patch.object(
                client.transport,
                "ping",
                side_effect=[
                    {"ok": True, "status_code": 200, "blocked": False, "latency_ms": 12.0, "tls": "curl_cffi"},
                    {"ok": False, "status_code": 498, "blocked": True, "latency_ms": 40.0, "error": "WBAAS"},
                ],
            ):
                ping_res = client.ping(probe_search=True)
        assert ping_res["ok"] is True
        assert ping_res["search_ok"] is False
        assert ping_res["search_status_code"] == 498
        assert ping_res["search_blocked"] is True

    def test_gui_rank_error_surfacing_and_cookies_bundle_loading(self) -> None:
        from wb_parser.gui.app import WBGUIApp

        with pytest.raises(SystemExit) as se:
            cli_main(["cookies", "--help"])
        assert se.value.code == 0

        chrome_ua = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/136.0.0.0 Safari/537.36"
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            save_own_cookies_bundle(
                base / "storage" / "own_cookies.json",
                cookies="x_wbaas_token=tok_bundle; _wbauid=777",
                user_agent=chrome_ua,
                fingerprint={"impersonate": "chrome136"},
            )
            cfg = WBGUIConfig()
            cfg.rank_pairs = ["141217830 : кроссовки sb dunk"]
            cfg.rank_pages = 2

            fake_app = WBGUIApp.__new__(WBGUIApp)
            fake_app._save_ui_to_config = lambda: cfg
            fake_app.btn_rank_check = MagicMock()
            fake_app.opt_rank_sort = MagicMock()
            fake_app.opt_rank_sort.get.return_value = "popular"
            fake_app.rank_scroll = MagicMock()
            fake_app.rank_scroll.winfo_children.return_value = []
            logged = []
            rendered_statuses = []
            scheduled_callbacks = []

            fake_app._log = lambda msg: logged.append(msg)
            fake_app._render_rank_status = lambda title, hint="", detail="", **kw: rendered_statuses.append(
                (title, hint, detail, kw)
            )
            fake_app.root = MagicMock()
            fake_app.root.after.side_effect = lambda _delay, fn: scheduled_callbacks.append(fn)

            with patch("wb_parser.gui.app._get_base_dir", return_value=base):
                built = WBGUIApp._build_client_from_cfg(fake_app, cfg)
                try:
                    assert built.transport.wbaas_token == "tok_bundle"
                    assert built.transport.user_agent == chrome_ua
                    assert built.transport.impersonate == "chrome136"
                finally:
                    built.close()

                class _ImmediateThread:
                    def __init__(self, target=None, daemon=None):
                        self._target = target

                    def start(self):
                        if self._target:
                            self._target()

                with patch.object(
                    WBRankTracker,
                    "check_batch",
                    side_effect=WBAntiBotError("HTTP 498 wbaas", status_code=498),
                ), patch("wb_parser.gui.app.threading.Thread", _ImmediateThread):
                    WBGUIApp._run_rank_check(fake_app)

            for cb in scheduled_callbacks:
                cb()

            assert any("498/403" in title for title, _, _, _ in rendered_statuses)
            assert any("WBAAS" in line for line in logged)
            fake_app.btn_rank_check.configure.assert_any_call(state="normal")

    def test_wb_browser_block_detection_and_clean_get_headers(self) -> None:
        from wb_parser.browser import _decode_wbaas_meta, _is_wb_page_blocked

        assert _is_wb_page_blocked('<html><script src="wbaas.js"></script><div>Кроссовки Nike...</div></html>', 350) is False
        assert _is_wb_page_blocked('<html data-req-uuid="abc" data-req-ip="1.2.3.4"><head></head></html>', 0) is True

        b64_meta = base64.b64encode(b'100|37.214.33.123|Mozilla/5.0|1796254068|reusable|2|{"hash":"abc123"}').decode()
        meta = _decode_wbaas_meta(f"1.1000.id.{b64_meta}.sig")
        assert meta["ip"] == "37.214.33.123"
        assert meta["has_hash"] is True

        tr = SyncWBTransport(user_agent="Mozilla/5.0 Chrome/136.0.0.0", direct_min_interval=0.0)
        hdrs = tr.build_headers(url="https://www.wildberries.ru/__internal/u-search/exactmatch/ru/common/v18/search")
        assert "Origin" not in hdrs
        assert hdrs["sec-fetch-site"] == "same-origin"
        assert hdrs["sec-fetch-mode"] == "cors"
        tr.close()
