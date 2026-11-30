"""
Browser session harvester for Wildberries (`wb_parser.browser`).

Captures browser cookies, `x_wbaas_token`, and matching `User-Agent` across:
1. Optional `[browser]` extra (`selenium` Chrome with automatic Edge fallback)
2. Optional `playwright` if installed
3. Zero-dependency stdlib Chromium CDP launcher (`chrome.exe` / `msedge.exe` / `chromium`)
   so GUI cookie/WBAAS capture works cleanly out of the box even without Selenium.
"""

from __future__ import annotations

import base64
from contextlib import contextmanager
import json
import logging
import os
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import threading
import time
import urllib.request
from pathlib import Path
from typing import Any, Dict, Iterator, List, Optional
from urllib.parse import unquote, urlparse

from wb_parser.cookies import extract_wbaas_user_agent, infer_impersonate_from_ua
from wb_parser.exceptions import WBAntiBotError
from wb_parser.proxy_pool import normalize_proxy_url

logger = logging.getLogger("wb_parser.browser")

WB_BASE_URL = "https://www.wildberries.ru/"
WB_CAPTURE_URL = "https://www.wildberries.ru/catalog/0/search.aspx?search=%D0%BA%D1%80%D0%BE%D1%81%D1%81%D0%BE%D0%B2%D0%BA%D0%B8"

_WB_HARD_BLOCK_MARKERS = (
    "checking your browser",
    "доступ ограничен",
    "слишком много запросов",
    "подтвердите, что вы не бот",
    "ddos-guard",
    "почти готово",
    "проверка браузера",
)


def _is_wb_page_blocked(html: str, text_len: int = 0) -> bool:
    """Return True only when Wildberries shows an active WBAAS/interstitial gate rather than SPA shell JS."""
    low = (html or "")[:6000].lower()
    if not low.strip():
        return True
    if ("data-req-uuid=" in low or "data-req-ip=" in low) and text_len < 300:
        return True
    if any(m in low for m in _WB_HARD_BLOCK_MARKERS) and text_len < 600:
        return True
    return False


def _decode_wbaas_meta(token: str) -> Dict[str, Any]:
    """Decode non-secret public metadata embedded inside `x_wbaas_token` (`ip`, `has_hash`)."""
    meta: Dict[str, Any] = {"ip": "", "has_hash": False}
    parts = (token or "").split(".")
    if len(parts) >= 4:
        b64 = parts[3] + ("=" * (-len(parts[3]) % 4))
        try:
            decoded = base64.b64decode(b64).decode("utf-8", errors="ignore")
            fields = decoded.split("|")
            if len(fields) >= 2:
                meta["ip"] = fields[1].strip()
            meta["has_hash"] = '"hash":""' not in decoded and len(decoded) > 20
        except Exception:
            pass
    return meta


def is_browser_available() -> bool:
    """Return True when optional `selenium` (`[browser]` extra) is installed."""
    try:
        import selenium  # noqa: F401
        return True
    except ImportError:
        return False


def _find_chromium_binary() -> Optional[str]:
    """Locate system Google Chrome, Chromium, or Microsoft Edge binary."""
    env_bin = os.environ.get("WB_BROWSER_BIN") or os.environ.get("CHROME_BIN")
    if env_bin and Path(env_bin).is_file():
        return env_bin

    candidates: List[str] = []
    if os.name == "nt":
        for root in (
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ):
            if not root:
                continue
            candidates.extend(
                [
                    os.path.join(root, "Google", "Chrome", "Application", "chrome.exe"),
                    os.path.join(root, "Microsoft", "Edge", "Application", "msedge.exe"),
                    os.path.join(root, "Chromium", "Application", "chrome.exe"),
                ]
            )
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge", "chrome"):
            found = shutil.which(name)
            if found:
                candidates.append(found)
        candidates.extend(
            [
                "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
                "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
            ]
        )

    for path in candidates:
        if path and Path(path).is_file():
            return path
    return None


def is_cdp_browser_available() -> bool:
    """Return True when local Chrome/Edge/Chromium is available for CDP capture."""
    return _find_chromium_binary() is not None


def is_session_capture_available() -> bool:
    """Return True when Selenium, Playwright, or local Chrome/Edge CDP capture can run."""
    if is_browser_available() or is_cdp_browser_available():
        return True
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


class _LocalAuthProxyForwarder:
    """Lightweight `127.0.0.1:0` -> authenticated upstream HTTP CONNECT tunnel for Chromium."""

    def __init__(self, proxy_url: str) -> None:
        parsed = urlparse(proxy_url)
        if not parsed.hostname or not parsed.port:
            raise ValueError(f"Invalid upstream proxy URL: {proxy_url!r}")
        self.upstream_host = parsed.hostname
        self.upstream_port = int(parsed.port)
        self.username = unquote(parsed.username or "")
        self.password = unquote(parsed.password or "")
        token = base64.b64encode(f"{self.username}:{self.password}".encode("utf-8")).decode("ascii")
        self.auth_header = f"Proxy-Authorization: Basic {token}\r\n".encode("ascii")
        self._stop = threading.Event()
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(64)
        self._sock.settimeout(0.5)
        self.port = int(self._sock.getsockname()[1])
        self._thread = threading.Thread(target=self._serve, daemon=True)

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> "_LocalAuthProxyForwarder":
        self._thread.start()
        return self

    def stop(self) -> None:
        self._stop.set()
        try:
            self._sock.close()
        except Exception:
            pass

    def _serve(self) -> None:
        while not self._stop.is_set():
            try:
                client, _ = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()

    def _handle_client(self, client: socket.socket) -> None:
        upstream: Optional[socket.socket] = None
        try:
            client.settimeout(15.0)
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = client.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return
            head, sep, rest = buf.partition(b"\r\n\r\n")
            if not any(line.lower().startswith(b"proxy-authorization:") for line in head.split(b"\r\n")):
                head = head + b"\r\n" + self.auth_header.rstrip(b"\r\n")
            upstream = socket.create_connection((self.upstream_host, self.upstream_port), timeout=15.0)
            upstream.settimeout(None)
            client.settimeout(None)
            upstream.sendall(head + sep + rest)

            sockets = [client, upstream]
            while not self._stop.is_set():
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                if exceptional:
                    break
                for src in readable:
                    dst = upstream if src is client else client
                    data = src.recv(65536)
                    if not data:
                        return
                    dst.sendall(data)
        except Exception:
            pass
        finally:
            for s in (client, upstream):
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass


@contextmanager
def _browser_proxy_context(proxy: Optional[str]) -> Iterator[Optional[str]]:
    if not proxy or not str(proxy).strip():
        yield None
        return
    norm = normalize_proxy_url(proxy)
    if not norm:
        yield None
        return
    parsed = urlparse(norm)
    scheme = (parsed.scheme or "http").lower()
    if (parsed.username or parsed.password) and scheme in ("http", "https"):
        fwd = _LocalAuthProxyForwarder(norm).start()
        try:
            yield fwd.local_url
        finally:
            fwd.stop()
        return
    if parsed.username or parsed.password:
        host = f"[{parsed.hostname}]" if parsed.hostname and ":" in parsed.hostname else parsed.hostname
        yield f"{scheme}://{host}:{parsed.port}" if host and parsed.port else None
        return
    yield norm


class _MinimalCDPClient:
    """Minimal RFC-6455 WebSocket client over stdlib `socket` for Chromium CDP."""

    def __init__(self, ws_url: str, timeout: float = 10.0) -> None:
        parsed = urlparse(ws_url)
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or 80
        path = parsed.path or "/"
        self._sock = socket.create_connection((host, port), timeout=timeout)
        self._sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        handshake = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        ).encode("ascii")
        self._sock.sendall(handshake)
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self._sock.recv(4096)
            if not chunk:
                raise RuntimeError("CDP WebSocket handshake failed")
            buf += chunk
        self._msg_id = 0

    def _send_text(self, text: str) -> None:
        payload = text.encode("utf-8")
        mask_key = os.urandom(4)
        header = bytearray([0x81])
        n = len(payload)
        if n < 126:
            header.append(0x80 | n)
        elif n < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", n))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", n))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i % 4] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def _recv_exact(self, n: int) -> bytes:
        out = bytearray()
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise EOFError("CDP socket closed")
            out.extend(chunk)
        return bytes(out)

    def _recv_frame(self) -> str:
        while True:
            b1, b2 = self._recv_exact(2)
            opcode = b1 & 0x0F
            length = b2 & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            if b2 & 0x80:
                mask = self._recv_exact(4)
                data = bytearray(self._recv_exact(length))
                for i in range(length):
                    data[i] ^= mask[i % 4]
                payload = bytes(data)
            else:
                payload = self._recv_exact(length)
            if opcode == 0x8:
                raise EOFError("CDP WebSocket closed")
            if opcode == 0x9:
                pong = bytearray([0x8A, 0x80]) + os.urandom(4)
                self._sock.sendall(bytes(pong))
                continue
            if opcode in (0x1, 0x0):
                return payload.decode("utf-8", errors="replace")

    def call(self, method: str, params: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        self._msg_id += 1
        target_id = self._msg_id
        self._send_text(json.dumps({"id": target_id, "method": method, "params": params or {}}))
        deadline = time.monotonic() + 10.0
        while time.monotonic() < deadline:
            msg = json.loads(self._recv_frame())
            if msg.get("id") == target_id:
                return msg
        raise TimeoutError(f"CDP call timed out: {method}")

    def close(self) -> None:
        try:
            self._sock.close()
        except Exception:
            pass


def _create_browser_driver(headless: bool = False, proxy: Optional[str] = None) -> object:
    try:
        from selenium import webdriver
        from selenium.webdriver.chrome.options import Options as ChromeOptions
    except ImportError as exc:  # pragma: no cover
        raise WBAntiBotError(
            'Optional browser capture requires `selenium`. Install via: uv add "wb-sdk-pro[browser]"'
        ) from exc

    options = ChromeOptions()
    options.add_argument("--no-sandbox")
    options.add_argument("--disable-dev-shm-usage")
    options.add_argument("--disable-blink-features=AutomationControlled")
    options.add_experimental_option("excludeSwitches", ["enable-automation"])
    options.add_experimental_option("useAutomationExtension", False)
    options.add_argument("--window-size=1280,900")
    if headless:
        options.add_argument("--headless=new")
    if proxy:
        options.add_argument(f"--proxy-server={proxy}")

    driver = None
    try:
        driver = webdriver.Chrome(options=options)
    except Exception as chrome_exc:
        try:
            from selenium.webdriver.edge.options import Options as EdgeOptions

            edge_opts = EdgeOptions()
            edge_opts.add_argument("--no-sandbox")
            edge_opts.add_argument("--disable-dev-shm-usage")
            edge_opts.add_argument("--disable-blink-features=AutomationControlled")
            edge_opts.add_experimental_option("excludeSwitches", ["enable-automation"])
            edge_opts.add_experimental_option("useAutomationExtension", False)
            edge_opts.add_argument("--window-size=1280,900")
            if headless:
                edge_opts.add_argument("--headless=new")
            if proxy:
                edge_opts.add_argument(f"--proxy-server={proxy}")
            driver = webdriver.Edge(options=edge_opts)
        except Exception:
            raise chrome_exc

    try:
        driver.execute_cdp_cmd(  # type: ignore[attr-defined]
            "Page.addScriptToEvaluateOnNewDocument",
            {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"},
        )
    except Exception:
        pass
    driver.set_page_load_timeout(60)  # type: ignore[attr-defined]
    return driver


def _format_wb_session(cookies_list: List[Dict[str, Any]], user_agent: str, backend: str) -> Dict[str, Any]:
    cookie_map: Dict[str, str] = {}
    for c in cookies_list:
        name = str(c.get("name") or "").strip()
        val = str(c.get("value") or "")
        if name and val:
            cookie_map[name] = val
    wbaas_tok = cookie_map.get("x_wbaas_token", "")
    ua = extract_wbaas_user_agent(wbaas_tok, cookie_map) or user_agent
    cookie_str = "; ".join(f"{k}={v}" for k, v in cookie_map.items())
    meta = _decode_wbaas_meta(wbaas_tok) if wbaas_tok else {"ip": "", "has_hash": False}
    return {
        "cookies": cookie_str,
        "wbaas_token": wbaas_tok,
        "token_ip": meta.get("ip", ""),
        "user_agent": ua,
        "impersonate": infer_impersonate_from_ua(ua) or "chrome136",
        "backend": backend,
        "count": len(cookie_map),
    }


def _collect_selenium_wb_cookies(driver: Any) -> List[Dict[str, Any]]:
    try:
        resp = driver.execute_cdp_cmd("Network.getAllCookies", {})
        all_c = (resp or {}).get("cookies") or []
        filtered = [
            c
            for c in all_c
            if "wildberries" in str(c.get("domain") or "").lower()
            or "wb.ru" in str(c.get("domain") or "").lower()
        ]
        if filtered:
            return filtered
    except Exception:
        pass
    try:
        return list(driver.get_cookies() or [])
    except Exception:
        return []


def _harvest_wb_via_cdp(
    url: str,
    *,
    headless: bool = False,
    proxy: Optional[str] = None,
    wait_seconds: int = 90,
) -> Dict[str, Any]:
    binary = _find_chromium_binary()
    if not binary:
        raise WBAntiBotError(
            'Optional browser capture requires Chrome/Edge or `selenium` (`uv add "wb-sdk-pro[browser]"`).'
        )

    tmpdir = tempfile.mkdtemp(prefix="wb_cdp_")
    proc: Optional[subprocess.Popen[bytes]] = None
    cdp: Optional[_MinimalCDPClient] = None
    try:
        args = [
            binary,
            "--remote-debugging-port=0",
            f"--user-data-dir={tmpdir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-blink-features=AutomationControlled",
            "--window-size=1280,900",
        ]
        if headless:
            args.append("--headless=new")
        if proxy:
            args.append(f"--proxy-server={proxy}")
        args.append(url)

        proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        port_file = Path(tmpdir) / "DevToolsActivePort"
        port = 0
        for _ in range(40):
            if proc.poll() is not None:
                break
            if port_file.is_file():
                lines = port_file.read_text(encoding="utf-8", errors="ignore").splitlines()
                if lines and lines[0].strip().isdigit():
                    port = int(lines[0].strip())
                    break
            time.sleep(0.25)
        if port <= 0:
            raise WBAntiBotError("Could not attach to Chrome/Edge DevTools port.")

        ws_url = None
        for _ in range(25):
            try:
                with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3.0) as resp:
                    targets = json.loads(resp.read().decode("utf-8"))
                for tgt in targets:
                    if tgt.get("type") == "page" and tgt.get("webSocketDebuggerUrl"):
                        ws_url = str(tgt["webSocketDebuggerUrl"])
                        break
                if ws_url:
                    break
            except Exception:
                time.sleep(0.25)
        if not ws_url:
            raise WBAntiBotError("Could not locate Chrome/Edge tab for Wildberries cookie capture.")

        cdp = _MinimalCDPClient(ws_url, timeout=10.0)
        try:
            cdp.call("Network.enable")
            cdp.call(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": "Object.defineProperty(navigator, 'webdriver', {get: () => undefined});"},
            )
        except Exception:
            pass

        last_cookies: List[Dict[str, Any]] = []
        user_agent = ""
        first_unblocked_ts: Optional[float] = None
        is_catalog_url = "/catalog/" in url.lower()
        deadline = time.time() + max(5, int(wait_seconds))
        while time.time() < deadline:
            if proc.poll() is not None:
                break
            try:
                eval_res = cdp.call(
                    "Runtime.evaluate",
                    {
                        "expression": (
                            "JSON.stringify({ua: navigator.userAgent, "
                            "len: (document.body ? document.body.innerText.trim().length : 0), "
                            "cards: document.querySelectorAll('[data-nm-id], article.product-card').length, "
                            "html: document.documentElement ? document.documentElement.outerHTML.slice(0, 6000) : ''})"
                        ),
                        "returnByValue": True,
                    },
                )
                raw_val = (((eval_res.get("result") or {}).get("result") or {}).get("value")) or "{}"
                state = json.loads(raw_val)
                user_agent = str(state.get("ua") or user_agent)
                cookies_resp = cdp.call("Network.getAllCookies")
                all_c = ((cookies_resp.get("result") or {}).get("cookies")) or []
                wb_cookies = [
                    c
                    for c in all_c
                    if "wildberries" in str(c.get("domain") or "").lower()
                    or "wb.ru" in str(c.get("domain") or "").lower()
                ]
                if wb_cookies:
                    last_cookies = wb_cookies
                tok_val = next(
                    (str(c.get("value") or "") for c in wb_cookies if str(c.get("name") or "") == "x_wbaas_token"),
                    "",
                )
                has_token = bool(tok_val)
                has_hash = _decode_wbaas_meta(tok_val).get("has_hash", False) if tok_val else False
                cards_count = int(state.get("cards") or 0)
                text_len = int(state.get("len") or 0)
                blocked = _is_wb_page_blocked(str(state.get("html") or ""), text_len)
                if has_token and not blocked and text_len > 150:
                    if first_unblocked_ts is None:
                        first_unblocked_ts = time.monotonic()
                    ready = (not is_catalog_url) or cards_count > 0 or has_hash or (time.monotonic() - first_unblocked_ts >= 10.0)
                    if ready:
                        time.sleep(1.5)
                        try:
                            cookies_resp2 = cdp.call("Network.getAllCookies")
                            all_c2 = ((cookies_resp2.get("result") or {}).get("cookies")) or []
                            wb_c2 = [
                                c
                                for c in all_c2
                                if "wildberries" in str(c.get("domain") or "").lower()
                                or "wb.ru" in str(c.get("domain") or "").lower()
                            ]
                            if wb_c2:
                                last_cookies = wb_c2
                        except Exception:
                            pass
                        break
            except Exception:
                break
            time.sleep(1.5)

        return _format_wb_session(last_cookies, user_agent, f"cdp:{Path(binary).name}")
    finally:
        if cdp is not None:
            cdp.close()
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
                proc.wait(timeout=3.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        shutil.rmtree(tmpdir, ignore_errors=True)


def harvest_wb_session(
    url: str = WB_CAPTURE_URL,
    *,
    headless: bool = False,
    proxy: Optional[str] = None,
    wait_seconds: int = 90,
    allow_cdp_fallback: bool = True,
    prefer_cdp: bool = True,
) -> Dict[str, Any]:
    """
    Open Wildberries in visible Chrome/Edge (`headless=False`) so WBAAS / user verification completes,
    and return `{"cookies": ..., "wbaas_token": ..., "user_agent": ..., "impersonate": ..., "backend": ...}`.
    """
    with _browser_proxy_context(proxy) as safe_proxy:
        if prefer_cdp and allow_cdp_fallback and is_cdp_browser_available():
            try:
                res = _harvest_wb_via_cdp(
                    url,
                    headless=headless,
                    proxy=safe_proxy,
                    wait_seconds=wait_seconds,
                )
                if res.get("count", 0) > 0:
                    return res
            except Exception as exc:
                logger.debug(f"CDP WB session capture fell back to Selenium: {exc}")

        if is_browser_available():
            driver = _create_browser_driver(headless=headless, proxy=safe_proxy)
            last_cookies: List[Dict[str, Any]] = []
            user_agent = ""
            first_unblocked_ts: Optional[float] = None
            is_catalog_url = "/catalog/" in url.lower()
            try:
                driver.get(url)  # type: ignore[attr-defined]
                deadline = time.time() + max(5, int(wait_seconds))
                while time.time() < deadline:
                    try:
                        cookies = _collect_selenium_wb_cookies(driver)
                        if cookies:
                            last_cookies = cookies
                        try:
                            ua_val = driver.execute_script("return navigator.userAgent;")  # type: ignore[attr-defined]
                            if ua_val:
                                user_agent = str(ua_val)
                        except Exception:
                            pass
                        source = str(getattr(driver, "page_source", "") or "")
                        try:
                            metrics = driver.execute_script(  # type: ignore[attr-defined]
                                "return {len: (document.body ? document.body.innerText.trim().length : 0), "
                                "cards: document.querySelectorAll('[data-nm-id], article.product-card').length};"
                            ) or {}
                            text_len = int(metrics.get("len") or 0)
                            cards_count = int(metrics.get("cards") or 0)
                        except Exception:
                            text_len = 0
                            cards_count = 0
                        tok_val = next(
                            (str(c.get("value") or "") for c in (cookies or []) if c.get("name") == "x_wbaas_token"),
                            "",
                        )
                        has_token = bool(tok_val)
                        has_hash = _decode_wbaas_meta(tok_val).get("has_hash", False) if tok_val else False
                        if has_token and not _is_wb_page_blocked(source, text_len) and text_len > 150:
                            if first_unblocked_ts is None:
                                first_unblocked_ts = time.monotonic()
                            ready = (
                                (not is_catalog_url)
                                or cards_count > 0
                                or has_hash
                                or (time.monotonic() - first_unblocked_ts >= 10.0)
                            )
                            if ready:
                                time.sleep(1.5)
                                fresh = _collect_selenium_wb_cookies(driver)
                                if fresh:
                                    last_cookies = fresh
                                break
                    except Exception:
                        break
                    time.sleep(1.5)
                return _format_wb_session(last_cookies, user_agent, "selenium")
            finally:
                try:
                    driver.quit()  # type: ignore[attr-defined]
                except Exception:
                    pass

        if not allow_cdp_fallback:
            raise WBAntiBotError(
                'Optional browser capture requires `selenium`. Install via: uv add "wb-sdk-pro[browser]"'
            )

        return _harvest_wb_via_cdp(
            url,
            headless=headless,
            proxy=safe_proxy,
            wait_seconds=wait_seconds,
        )


__all__ = [
    "harvest_wb_session",
    "is_browser_available",
    "is_cdp_browser_available",
    "is_session_capture_available",
]
