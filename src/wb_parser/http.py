"""
Resilient HTTP Transport Layer for Wildberries SDK Pro (Sync & Async), aligned with `avito-sdk`.

Features:
- Multi-profile TLS/HTTP2 fingerprinting via `curl_cffi` prioritizing verified Safari iOS profiles
  (`safari184_ios`, `safari180_ios`, `safari172_ios`) with Chrome fallbacks (`chrome136`, `chrome131`, `chrome124`).
- Clean native `curl_cffi` headers (never overwrites `Accept-Language`, `User-Agent`, or `sec-ch-ua*` unless
  explicit `wbaas_token` / `user_agent` / browser `fingerprint` requires strict WBAAS alignment).
- Thread-local session isolation (`threading.local` + generation counter) for CPython No-GIL & PyPy.
- Forced IPv4 routing (`CURLOPT_IPRESOLVE_V4` / `local_address='0.0.0.0'`) + Windows 8.3 `get_ca_bundle()` + `curl(77)` recovery.
- Multi-proxy LRU `ProxyPool` with 6-format normalization, per-proxy pacing, exponential WAF cooldown & failover.
- MobileProxy IP rotation with cooldown reset + bounded direct-IP anti-abuse retries.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import random
import sys
import threading
import time
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple, Union

try:
    import httpx
except ImportError:  # pragma: no cover
    httpx = None  # type: ignore[assignment]

try:
    import h2 as _h2  # noqa: F401
    HTTP2_AVAILABLE = True
except ImportError:  # pragma: no cover
    HTTP2_AVAILABLE = False

try:
    import requests as std_requests
except ImportError:  # pragma: no cover
    std_requests = None  # type: ignore[assignment]

from wb_parser.cookies import (
    build_sec_ch_ua_headers,
    extract_wbaas_user_agent,
    infer_impersonate_from_ua,
    parse_cookie_header,
)
from wb_parser.exceptions import (
    WBAntiBotError,
    WBNetworkError,
    WBNotFoundError,
    WBRateLimitError,
    WBValidationError,
)
from wb_parser.proxy_pool import (
    DEFAULT_IMPERSONATE_POOL,
    ProxyPool,
    ProxySlot,
    has_masked_proxy_password,
    is_safari_impersonate,
    mask_proxy_url,
    normalize_proxy_url,
    parse_proxy_list,
    pick_safari_ios_impersonate,
)

try:
    from curl_cffi import requests as cffi_requests
    CURL_CFFI_AVAILABLE = True
except ImportError:  # pragma: no cover
    cffi_requests = None
    CURL_CFFI_AVAILABLE = False

logger = logging.getLogger("wb_parser.http")

_CURLOPT_IPRESOLVE = 113
_CURL_IPRESOLVE_V4 = 1
_CURLOPT_CONNECTTIMEOUT_MS = 156

DEFAULT_DESKTOP_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/136.0.0.0 Safari/537.36"
)

DEFAULT_HEADERS: Dict[str, str] = {
    "Accept": "*/*",
    "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
    "Referer": "https://www.wildberries.ru/",
}

_FALLBACK_CFFI_PROFILES: Tuple[str, ...] = ("safari184_ios", "chrome131", "chrome124")


def _normalize_ca_path(path: str) -> str:
    """Normalize CA bundle path using Windows 8.3 short paths when non-ASCII chars exist."""
    if sys.platform == "win32" and not all(ord(c) < 128 for c in path):
        try:
            import ctypes

            buf = ctypes.create_unicode_buffer(1024)
            if ctypes.windll.kernel32.GetShortPathNameW(path, buf, 1024) > 0:
                short_path = buf.value
                if short_path and os.path.isfile(short_path) and all(ord(c) < 128 for c in short_path):
                    return short_path
        except Exception:
            pass
    return path


def get_ca_bundle() -> Union[str, bool]:
    """Locate valid CA certificate bundle, guarding against PyInstaller/`_MEIPASS` & Windows curl(77)."""
    for env_var in ("SSL_CERT_FILE", "CURL_CA_BUNDLE", "REQUESTS_CA_BUNDLE"):
        path = os.environ.get(env_var)
        if path and os.path.isfile(path):
            return _normalize_ca_path(path)
    try:
        import certifi

        cert_path = certifi.where()
        if cert_path and os.path.isfile(cert_path):
            return _normalize_ca_path(cert_path)
    except Exception:
        pass
    if hasattr(sys, "_MEIPASS"):
        mei_path = os.path.join(getattr(sys, "_MEIPASS"), "certifi", "cacert.pem")
        if os.path.isfile(mei_path):
            return _normalize_ca_path(mei_path)
    return True


def _is_curl_77_error(err_msg: str) -> bool:
    low = err_msg.lower()
    return "(77)" in low or "certificate verify locations" in low or "trust anchors" in low


def _merge_headers_ci(base: Dict[str, str], overrides: Dict[str, str]) -> Dict[str, str]:
    merged = dict(base)
    for k, v in overrides.items():
        if v is None:
            continue
        k_low = str(k).lower()
        for existing in [ek for ek in merged if str(ek).lower() == k_low]:
            del merged[existing]
        merged[str(k)] = str(v)
    return merged


@dataclass
class HttpResponse:
    """Normalized HTTP response wrapper independent of backend transport."""

    status_code: int
    text: str
    content: bytes
    headers: Dict[str, str]

    def json(self) -> Any:
        import json

        return json.loads(self.content.decode("utf-8"))


class BaseWBTransport:
    """Shared ProxyPool wiring, WBAAS alignment, header building, status handling, and pacing logic."""

    def __init__(
        self,
        *,
        proxy: Optional[str] = None,
        proxies: Optional[Union[str, Path, Sequence[str], ProxyPool]] = None,
        proxy_change_url: Optional[str] = None,
        proxy_min_interval: Optional[float] = None,
        proxy_cooldown: float = 60.0,
        direct_min_interval: float = 1.5,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
        wbaas_token: Optional[str] = None,
        user_agent: Optional[str] = None,
        fingerprint: Optional[Dict[str, Any]] = None,
        timeout: float = 12.0,
        max_retries: int = 3,
        force_ipv4: bool = True,
        impersonate: str = "auto",
        verify: Union[str, bool, None] = None,
    ) -> None:
        raw_proxy = proxy.strip() if proxy and proxy.strip() else None
        self.proxy_change_url = (
            proxy_change_url.strip() if proxy_change_url and proxy_change_url.strip() else None
        )

        if raw_proxy and has_masked_proxy_password(raw_proxy):
            raise WBValidationError(
                "Proxy password is masked ('***'). Enter the full proxy password before making requests."
            )
        if proxies is not None and not isinstance(proxies, ProxyPool):
            if has_masked_proxy_password(proxies):
                raise WBValidationError(
                    "Proxy list contains masked passwords ('***'). Enter full proxy credentials."
                )

        self.proxy_pool: Optional[ProxyPool] = None
        if isinstance(proxies, ProxyPool):
            self.proxy_pool = proxies
            self.proxy = self.proxy_pool.slots[0].url if self.proxy_pool.slots else None
        else:
            combined_entries: List[str] = []
            if raw_proxy:
                combined_entries.extend(parse_proxy_list(raw_proxy, normalize=True))
            if proxies is not None:
                for entry in parse_proxy_list(proxies, normalize=True):
                    if entry not in combined_entries:
                        combined_entries.append(entry)

            if len(combined_entries) > 1 or proxies is not None:
                if combined_entries:
                    self.proxy_pool = ProxyPool(
                        combined_entries,
                        change_url=self.proxy_change_url,
                        min_interval=proxy_min_interval,
                        cooldown_seconds=proxy_cooldown,
                        impersonate_pool=DEFAULT_IMPERSONATE_POOL,
                    )
                    self.proxy = self.proxy_pool.slots[0].url
                else:
                    self.proxy = None
            elif len(combined_entries) == 1:
                entry = combined_entries[0]
                if "|" in entry:
                    p_url, inline_change = entry.split("|", 1)
                    self.proxy = normalize_proxy_url(p_url)
                    if not self.proxy_change_url and inline_change.strip():
                        self.proxy_change_url = inline_change.strip()
                else:
                    self.proxy = normalize_proxy_url(entry)
            else:
                self.proxy = None

        if isinstance(cookies, dict):
            self.cookies_dict = {str(k): str(v) for k, v in cookies.items() if k and v is not None}
        else:
            self.cookies_dict = parse_cookie_header(cookies)
        self.wbaas_token = wbaas_token.strip() if wbaas_token and wbaas_token.strip() else None
        if self.wbaas_token:
            if self.wbaas_token.startswith("x_wbaas_token="):
                self.wbaas_token = self.wbaas_token.split("=", 1)[1].strip()
            self.cookies_dict.setdefault("x_wbaas_token", self.wbaas_token)
        elif "x_wbaas_token" in self.cookies_dict:
            self.wbaas_token = self.cookies_dict["x_wbaas_token"]

        token_ua = extract_wbaas_user_agent(self.wbaas_token, self.cookies_dict)
        self.user_agent = (user_agent.strip() if user_agent and user_agent.strip() else None) or token_ua
        self.fingerprint: Dict[str, Any] = dict(fingerprint) if isinstance(fingerprint, dict) else {}
        self.timeout = float(timeout)
        self.max_retries = max(1, int(max_retries))
        self.force_ipv4 = bool(force_ipv4)
        self.direct_min_interval = max(0.0, float(direct_min_interval))
        self.impersonate_mode = (impersonate or "auto").strip() or "auto"
        self._auto_impersonate = self.impersonate_mode.lower() in ("auto", "safari_ios", "ios")
        self._using_fp_impersonate = False
        self._tls_idx = 0
        self.impersonate = (
            pick_safari_ios_impersonate() if self._auto_impersonate else self.impersonate_mode
        )
        self._sync_profile_from_fingerprint()
        self.verify: Union[str, bool] = get_ca_bundle() if verify is None else verify
        self.ip_rotations: int = 0
        self._direct_lock = threading.Lock()
        self._last_direct_ts: float = 0.0

    def _sync_profile_from_fingerprint(self) -> None:
        fp_imp = self.fingerprint.get("impersonate") if isinstance(self.fingerprint, dict) else None
        if isinstance(fp_imp, str) and fp_imp.strip():
            self.impersonate = fp_imp.strip()
            self._using_fp_impersonate = True
        else:
            self._using_fp_impersonate = False
            if self._auto_impersonate:
                if self.user_agent:
                    inferred = infer_impersonate_from_ua(self.user_agent)
                    if inferred:
                        self.impersonate = inferred
                        return
                if not is_safari_impersonate(self.impersonate):
                    self.impersonate = pick_safari_ios_impersonate()
            else:
                self.impersonate = self.impersonate_mode

        fp_headers = self.fingerprint.get("headers") if isinstance(self.fingerprint, dict) else None
        if not self.user_agent and isinstance(fp_headers, dict):
            for hk, hv in fp_headers.items():
                if str(hk).lower() == "user-agent" and hv:
                    self.user_agent = str(hv).strip()
                    break

    @property
    def has_proxy_pool(self) -> bool:
        return self.proxy_pool is not None and len(self.proxy_pool) > 0

    def _next_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if not self._auto_impersonate or self._using_fp_impersonate:
            return self.impersonate
        pool = DEFAULT_IMPERSONATE_POOL or ("safari184_ios", "chrome136", "chrome131")
        self._tls_idx = (self._tls_idx + 1) % len(pool)
        chosen = pool[self._tls_idx]
        if chosen == self.impersonate and len(pool) > 1:
            self._tls_idx = (self._tls_idx + 1) % len(pool)
            chosen = pool[self._tls_idx]
        self.impersonate = chosen
        if slot is not None:
            slot.impersonate = chosen
        return chosen

    def _effective_impersonate(self, slot: Optional[ProxySlot] = None) -> str:
        if self._using_fp_impersonate or not self._auto_impersonate:
            return self.impersonate
        if slot is not None and slot.impersonate:
            return slot.impersonate
        return self.impersonate

    def build_headers(
        self,
        extra: Optional[Dict[str, str]] = None,
        *,
        impersonate: Optional[str] = None,
        url: Optional[str] = None,
    ) -> Dict[str, str]:
        fp_headers = (
            self.fingerprint.get("headers")
            if isinstance(self.fingerprint, dict) and isinstance(self.fingerprint.get("headers"), dict)
            else {}
        )
        has_custom_profile = bool(self.user_agent or fp_headers)

        if CURL_CFFI_AVAILABLE and not has_custom_profile:
            headers: Dict[str, str] = {
                "Accept": "*/*",
                "Referer": "https://www.wildberries.ru/",
            }
        elif has_custom_profile:
            headers = dict(DEFAULT_HEADERS)
            if fp_headers:
                headers = _merge_headers_ci(headers, {str(k): str(v) for k, v in fp_headers.items()})
            if self.user_agent:
                headers["User-Agent"] = self.user_agent
                ch_hints = build_sec_ch_ua_headers(self.user_agent)
                if ch_hints:
                    headers = _merge_headers_ci(headers, ch_hints)
            if url and "wildberries.ru/__internal" in url.lower():
                headers.setdefault("sec-fetch-dest", "empty")
                headers.setdefault("sec-fetch-mode", "cors")
                headers.setdefault("sec-fetch-site", "same-origin")
        else:
            headers = dict(DEFAULT_HEADERS)
            headers["User-Agent"] = DEFAULT_DESKTOP_UA
            headers = _merge_headers_ci(headers, build_sec_ch_ua_headers(DEFAULT_DESKTOP_UA))

        if self.wbaas_token:
            headers["x-wbaas-token"] = self.wbaas_token
        if extra:
            headers = _merge_headers_ci(headers, extra)
        return headers

    def _raise_for_status(self, resp: HttpResponse, url: str) -> None:
        code = resp.status_code
        if code == 404:
            raise WBNotFoundError(f"Resource not found (404): {url}")
        if code == 429:
            raise WBRateLimitError(f"Wildberries rate limit HTTP 429 at {url}")
        if code in (498, 403, 439):
            server = resp.headers.get("server", "")
            hint = (
                "WBAAS protection (498/403). Supply a residential/mobile RU proxy "
                "or valid browser cookies / x-wbaas-token."
            )
            raise WBAntiBotError(
                f"HTTP {code} ({server or 'WAF'}) blocked {url}. {hint}",
                status_code=code,
                url=url,
            )
        if code >= 500:
            raise WBNetworkError(f"Wildberries upstream server error {code} at {url}")
        if code >= 400:
            raise WBNetworkError(f"HTTP error {code} at {url}")

    def _backoff(self, attempt: int) -> float:
        return min(8.0, (0.6 * (2 ** attempt)) + random.uniform(0.15, 0.55))

    def _direct_wait_seconds(self) -> float:
        if self.direct_min_interval <= 0:
            return 0.0
        with self._direct_lock:
            now = time.monotonic()
            if self._last_direct_ts <= 0:
                self._last_direct_ts = now
                return 0.0
            target = self._last_direct_ts + self.direct_min_interval + random.uniform(0.1, 0.4)
            if target > now:
                wait = target - now
                self._last_direct_ts = target
                return wait
            self._last_direct_ts = now
            return 0.0

    def _cffi_kwargs(
        self,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Build keyword arguments for `curl_cffi` Session / AsyncSession."""
        curl_opts: Dict[int, Any] = {
            _CURLOPT_CONNECTTIMEOUT_MS: min(7000, max(2000, int(self.timeout * 1000)))
        }
        if self.force_ipv4:
            curl_opts[_CURLOPT_IPRESOLVE] = _CURL_IPRESOLVE_V4
        active_proxy = proxy if proxy is not None else self.proxy
        proxies = {"http": active_proxy, "https": active_proxy} if active_proxy else None
        return {
            "impersonate": impersonate or self.impersonate,
            "timeout": self.timeout,
            "proxies": proxies,
            "curl_options": curl_opts,
            "verify": self.verify,
        }


class SyncWBTransport(BaseWBTransport):
    """Thread-safe synchronous transport with Safari iOS / Chrome TLS, ProxyPool failover & IPv4 routing."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._session_lock = threading.RLock()
        self._thread_local = threading.local()
        self._session_generation: int = 0
        self._cffi_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        self._httpx_clients: Dict[Optional[str], Any] = {}
        self._requests_sessions: Dict[Optional[str], Any] = {}
        self._get_or_create_client(self.proxy, self.impersonate)

    def _tl_buckets(self) -> Tuple[Dict[Tuple[Optional[str], str], Any], Dict[Optional[str], Any], Dict[Optional[str], Any]]:
        gen = getattr(self._thread_local, "generation", -1)
        if gen != self._session_generation or not hasattr(self._thread_local, "cffi"):
            for attr in ("cffi", "httpx", "req"):
                old_map = getattr(self._thread_local, attr, None)
                if isinstance(old_map, dict):
                    for obj in list(old_map.values()):
                        if obj is not None:
                            try:
                                obj.close()
                            except Exception:
                                pass
                    old_map.clear()
            self._thread_local.cffi = {}
            self._thread_local.httpx = {}
            self._thread_local.req = {}
            self._thread_local.generation = self._session_generation
        return self._thread_local.cffi, self._thread_local.httpx, self._thread_local.req

    @property
    def _cffi_session(self) -> Any:
        cffi_map, _, _ = self._tl_buckets()
        return cffi_map.get((self.proxy, self.impersonate)) or self._cffi_sessions.get((self.proxy, self.impersonate))

    @property
    def _httpx_client(self) -> Any:
        _, httpx_map, _ = self._tl_buckets()
        return httpx_map.get(self.proxy) or self._httpx_clients.get(self.proxy)

    @property
    def _requests_session(self) -> Any:
        _, _, req_map = self._tl_buckets()
        return req_map.get(self.proxy) or self._requests_sessions.get(self.proxy)

    def _init_clients(self) -> None:
        self._get_or_create_client(self.proxy, self.impersonate)

    def apply_fingerprint(
        self,
        fingerprint: Optional[Dict[str, Any]] = None,
        user_agent: Optional[str] = None,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
        wbaas_token: Optional[str] = None,
    ) -> None:
        """Apply updated cookies, `x-wbaas-token`, User-Agent, and fingerprint and recycle sessions."""
        with self._session_lock:
            if fingerprint is not None:
                self.fingerprint = dict(fingerprint) if isinstance(fingerprint, dict) else {}
            if cookies:
                parsed = cookies if isinstance(cookies, dict) else parse_cookie_header(cookies)
                self.cookies_dict.update(parsed)
            if wbaas_token is not None:
                tok = wbaas_token.strip()
                if tok.startswith("x_wbaas_token="):
                    tok = tok.split("=", 1)[1].strip()
                self.wbaas_token = tok or None
                if self.wbaas_token:
                    self.cookies_dict["x_wbaas_token"] = self.wbaas_token
            elif "x_wbaas_token" in self.cookies_dict:
                self.wbaas_token = self.cookies_dict["x_wbaas_token"]

            tok_ua = extract_wbaas_user_agent(self.wbaas_token, self.cookies_dict)
            if user_agent is not None:
                self.user_agent = user_agent.strip() or tok_ua
            elif tok_ua:
                self.user_agent = tok_ua
            self._sync_profile_from_fingerprint()
            self._session_generation += 1
            self.close()
            self._init_clients()

    def _create_cffi_session(self, proxy: Optional[str], impersonate: str) -> Any:
        assert cffi_requests is not None
        candidates = [impersonate] + [p for p in _FALLBACK_CFFI_PROFILES if p != impersonate]
        last_exc: Optional[Exception] = None
        for profile in candidates:
            try:
                sess = cffi_requests.Session(**self._cffi_kwargs(proxy=proxy, impersonate=profile))
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                return sess
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "impersonat" not in msg and "browser" not in msg and "not support" not in msg:
                    raise
        raise last_exc or RuntimeError("Failed to create curl_cffi session")

    def _get_or_create_client(self, proxy: Optional[str], impersonate: str) -> Tuple[str, Any]:
        cffi_map, httpx_map, req_map = self._tl_buckets()
        if CURL_CFFI_AVAILABLE and cffi_requests is not None:
            key = (proxy, impersonate)
            sess = cffi_map.get(key)
            if sess is None:
                sess = self._create_cffi_session(proxy, impersonate)
                cffi_map[key] = sess
                with self._session_lock:
                    self._cffi_sessions[key] = sess
            elif self.cookies_dict:
                sess.cookies.update(self.cookies_dict)
            return "cffi", sess
        if httpx is not None:  # pragma: no cover
            client = httpx_map.get(proxy)
            if client is None:
                transport = httpx.HTTPTransport(local_address="0.0.0.0") if self.force_ipv4 else None
                client = httpx.Client(
                    http2=HTTP2_AVAILABLE,
                    timeout=httpx.Timeout(self.timeout),
                    proxy=proxy,
                    transport=transport,
                    cookies=self.cookies_dict or None,
                    verify=self.verify,
                )
                httpx_map[proxy] = client
                with self._session_lock:
                    self._httpx_clients[proxy] = client
            return "httpx", client
        if std_requests is not None:  # pragma: no cover
            sess = req_map.get(proxy)
            if sess is None:
                sess = std_requests.Session()
                sess.verify = self.verify
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                if proxy:
                    sess.proxies.update({"http": proxy, "https": proxy})
                req_map[proxy] = sess
                with self._session_lock:
                    self._requests_sessions[proxy] = sess
            return "requests", sess
        raise RuntimeError("Install `httpx` or `requests` to perform HTTP requests")

    def _close_proxy_session(self, proxy: Optional[str]) -> None:
        cffi_map, httpx_map, req_map = self._tl_buckets()
        for mp in (cffi_map, self._cffi_sessions):
            for key in [k for k in list(mp) if k[0] == proxy]:
                obj = mp.pop(key, None)
                if obj is not None:
                    try:
                        obj.close()
                    except Exception:
                        pass
        for mp in (httpx_map, req_map, self._httpx_clients, self._requests_sessions):
            obj = mp.pop(proxy, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def _raw_get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> HttpResponse:
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate
        for ssl_retry in range(2):
            kind, client = self._get_or_create_client(target_proxy, target_imp)
            req_headers = self.build_headers(headers, impersonate=target_imp, url=url)
            try:
                if kind == "cffi":
                    r = client.get(url, params=params, headers=req_headers)
                elif kind == "httpx":
                    r = client.get(url, params=params, headers=req_headers)
                else:
                    r = client.get(url, params=params, headers=req_headers, timeout=self.timeout)
                return HttpResponse(
                    status_code=r.status_code,
                    text=r.text,
                    content=r.content,
                    headers={k.lower(): v for k, v in r.headers.items()},
                )
            except Exception as exc:
                if ssl_retry == 0 and _is_curl_77_error(str(exc)) and self.verify is not False:
                    logger.warning("curl(77) CA bundle error detected — switching transport verify=False.")
                    self.verify = False
                    self._close_proxy_session(target_proxy)
                    continue
                raise
        raise WBNetworkError(f"Request failed for {url}")  # pragma: no cover

    def rotate_proxy(
        self,
        change_url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> bool:
        """Trigger proxy IP rotation URL, discard stale sessions/cookies, and rotate TLS."""
        target_change = (change_url or self.proxy_change_url or "").strip()
        if not target_change:
            return False
        target_proxy = self.proxy if proxy_url is None else proxy_url
        with self._session_lock:
            try:
                if httpx is not None:
                    with httpx.Client(timeout=8.0) as c:
                        status_code = c.get(target_change).status_code
                elif std_requests is not None:
                    status_code = std_requests.get(target_change, timeout=8.0).status_code
                else:
                    return False
                if status_code < 400:
                    self.ip_rotations += 1
                    self._close_proxy_session(target_proxy)
                    if self.proxy_pool is not None:
                        self.proxy_pool.reset_cooldowns()
                    self._next_impersonate()
                    self._init_clients()
                logger.info(f"Proxy IP rotation requested: HTTP {status_code}")
                time.sleep(2.0)
                return status_code < 400
            except Exception as exc:
                logger.warning(f"Proxy rotation request failed: {exc}")
                return False

    def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Fetch JSON payload with ProxyPool failover, MobileProxy rotation, and bounded direct-IP retries."""
        if self.has_proxy_pool and self.proxy_pool is not None:
            return self._get_json_with_pool(url, params=params, headers=headers)

        has_single_proxy = bool(self.proxy)
        can_rotate = bool(self.proxy_change_url)
        direct_mode = not has_single_proxy and not can_rotate
        max_attempts = 2 if direct_mode and self.max_retries > 1 else self.max_retries

        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            if direct_mode:
                wait = self._direct_wait_seconds()
                if wait > 0:
                    time.sleep(wait)
            try:
                resp = self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=self.proxy,
                    impersonate=self.impersonate,
                )
                is_blocked = resp.status_code in (403, 429, 439, 498)
                if is_blocked:
                    if can_rotate and attempt + 1 < max_attempts:
                        self.rotate_proxy(self.proxy_change_url, self.proxy)
                        time.sleep(self._backoff(attempt))
                        continue
                    if attempt + 1 < max_attempts:
                        self._close_proxy_session(self.proxy)
                        self._next_impersonate()
                        time.sleep(self._backoff(attempt))
                        continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < max_attempts:
                    logger.warning(f"HTTP {resp.status_code} for {url}, retrying ({attempt + 1}/{max_attempts})")
                    time.sleep(self._backoff(attempt))
                    continue

                self._raise_for_status(resp, url)
                return resp.json()
            except (WBNotFoundError, WBAntiBotError, WBRateLimitError):
                raise
            except WBNetworkError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    time.sleep(self._backoff(attempt))
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                logger.debug(f"Attempt {attempt + 1} failed for {url}: {exc}")
                if attempt + 1 < max_attempts:
                    self._close_proxy_session(self.proxy)
                    self._next_impersonate()
                    time.sleep(self._backoff(attempt))
                    continue
                raise WBNetworkError(f"Request failed for {url}: {exc}") from exc
        raise WBNetworkError(f"Request failed for {url}: {last_exc}")

    def _get_json_with_pool(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        assert self.proxy_pool is not None
        tried: Set[str] = set()
        attempts_budget = max(self.max_retries, len(self.proxy_pool) + 1)
        last_exc: Optional[Exception] = None

        for attempt in range(attempts_budget):
            slot = self.proxy_pool.acquire_sync(exclude=tried if tried else None)
            if slot is None:
                break
            tried.add(slot.url)
            imp = self._effective_impersonate(slot)

            try:
                resp = self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=slot.url,
                    impersonate=imp,
                )
                if resp.status_code == 404:
                    self.proxy_pool.mark_success(slot)
                    self._raise_for_status(resp, url)

                if resp.status_code in (403, 429, 439, 498):
                    self._close_proxy_session(slot.url)
                    self._next_impersonate(slot)
                    slot_change = slot.change_url or self.proxy_change_url
                    if slot_change:
                        if self.rotate_proxy(slot_change, slot.url):
                            tried.discard(slot.url)
                            continue
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}")
                    if self.proxy_pool.healthy_count() > 0:
                        continue
                    self._raise_for_status(resp, url)

                if resp.status_code >= 500:
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}", cooldown_seconds=15.0)
                    last_exc = WBNetworkError(f"Wildberries upstream server error {resp.status_code} at {url}")
                    if attempt + 1 < attempts_budget:
                        time.sleep(self._backoff(attempt))
                        continue
                    raise last_exc

                self._raise_for_status(resp, url)
                self.proxy_pool.mark_success(slot)
                return resp.json()
            except (WBNotFoundError, WBAntiBotError, WBRateLimitError):
                raise
            except Exception as exc:
                last_exc = exc
                self._close_proxy_session(slot.url)
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
                if attempt + 1 < attempts_budget and self.proxy_pool.healthy_count() > 0:
                    time.sleep(self._backoff(attempt))
                    continue
                break

        raise last_exc or WBNetworkError(f"All proxies in pool failed or cooling down for {url}")

    def _tls_name(self) -> str:
        cffi_map, httpx_map, _ = self._tl_buckets()
        if cffi_map or self._cffi_sessions or (CURL_CFFI_AVAILABLE and cffi_requests is not None):
            return "curl_cffi"
        if httpx_map or self._httpx_clients or httpx is not None:
            return "httpx"
        return "requests"

    def ping(self, url: str = "https://cdn.wbbasket.ru/api/v3/upstreams") -> Dict[str, Any]:
        """Measure latency, HTTP status, and ProxyPool health against a live WB endpoint."""
        slot: Optional[ProxySlot] = None
        target_proxy = self.proxy
        target_imp = self.impersonate
        if self.has_proxy_pool and self.proxy_pool is not None:
            slot = self.proxy_pool.acquire_sync()
            if slot is not None:
                target_proxy = slot.url
                target_imp = self._effective_impersonate(slot)

        t0 = time.perf_counter()
        try:
            resp = self._raw_get(url, proxy=target_proxy, impersonate=target_imp)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = resp.status_code in (403, 439, 498)
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            info: Dict[str, Any] = {
                "ok": resp.status_code == 200,
                "status_code": resp.status_code,
                "blocked": blocked,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
                "has_wbaas_token": bool(self.wbaas_token),
                "ip_rotations": self.ip_rotations,
            }
            if self.proxy_pool is not None:
                info["pool_total"] = len(self.proxy_pool)
                info["pool_healthy"] = self.proxy_pool.healthy_count()
            return info
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            if slot is not None and self.proxy_pool is not None:
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
            info = {
                "ok": False,
                "status_code": 0,
                "blocked": False,
                "latency_ms": ms,
                "error": str(exc),
                "tls": self._tls_name(),
                "impersonate": target_imp,
                "proxy": mask_proxy_url(target_proxy),
                "has_wbaas_token": bool(self.wbaas_token),
                "ip_rotations": self.ip_rotations,
            }
            if self.proxy_pool is not None:
                info["pool_total"] = len(self.proxy_pool)
                info["pool_healthy"] = self.proxy_pool.healthy_count()
            return info

    def close(self) -> None:
        with self._session_lock:
            for attr in ("cffi", "httpx", "req"):
                tl_map = getattr(self._thread_local, attr, None)
                if isinstance(tl_map, dict):
                    for obj in list(tl_map.values()):
                        if obj is not None:
                            try:
                                obj.close()
                            except Exception:
                                pass
                    tl_map.clear()
            for mapping in (self._cffi_sessions, self._httpx_clients, self._requests_sessions):
                for obj in list(mapping.values()):
                    if obj is not None:
                        try:
                            obj.close()
                        except Exception:
                            pass
                mapping.clear()


class AsyncWBTransport(BaseWBTransport):
    """Asynchronous transport using `curl_cffi.AsyncSession` or `httpx.AsyncClient` with ProxyPool & rotation."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self._cffi_sessions: Dict[Tuple[Optional[str], str], Any] = {}
        self._httpx_clients: Dict[Optional[str], Any] = {}

    @property
    def _cffi_session(self) -> Any:
        return self._cffi_sessions.get((self.proxy, self.impersonate))

    @property
    def _httpx_client(self) -> Any:
        return self._httpx_clients.get(self.proxy)

    async def apply_fingerprint(
        self,
        fingerprint: Optional[Dict[str, Any]] = None,
        user_agent: Optional[str] = None,
        cookies: Optional[Union[str, Dict[str, str]]] = None,
        wbaas_token: Optional[str] = None,
    ) -> None:
        if fingerprint is not None:
            self.fingerprint = dict(fingerprint) if isinstance(fingerprint, dict) else {}
        if cookies:
            parsed = cookies if isinstance(cookies, dict) else parse_cookie_header(cookies)
            self.cookies_dict.update(parsed)
        if wbaas_token is not None:
            tok = wbaas_token.strip()
            if tok.startswith("x_wbaas_token="):
                tok = tok.split("=", 1)[1].strip()
            self.wbaas_token = tok or None
            if self.wbaas_token:
                self.cookies_dict["x_wbaas_token"] = self.wbaas_token
        elif "x_wbaas_token" in self.cookies_dict:
            self.wbaas_token = self.cookies_dict["x_wbaas_token"]
        tok_ua = extract_wbaas_user_agent(self.wbaas_token, self.cookies_dict)
        if user_agent is not None:
            self.user_agent = user_agent.strip() or tok_ua
        elif tok_ua:
            self.user_agent = tok_ua
        self._sync_profile_from_fingerprint()
        await self.close()

    async def _create_async_cffi_session(self, proxy: Optional[str], impersonate: str) -> Any:
        assert cffi_requests is not None
        candidates = [impersonate] + [p for p in _FALLBACK_CFFI_PROFILES if p != impersonate]
        last_exc: Optional[Exception] = None
        for profile in candidates:
            try:
                sess = cffi_requests.AsyncSession(**self._cffi_kwargs(proxy=proxy, impersonate=profile))
                if self.cookies_dict:
                    sess.cookies.update(self.cookies_dict)
                return sess
            except Exception as exc:
                last_exc = exc
                msg = str(exc).lower()
                if "impersonat" not in msg and "browser" not in msg and "not support" not in msg:
                    raise
        raise last_exc or RuntimeError("Failed to create async curl_cffi session")

    async def _ensure_client(
        self,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> Tuple[str, Any]:
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate

        if CURL_CFFI_AVAILABLE and cffi_requests is not None:
            key = (target_proxy, target_imp)
            sess = self._cffi_sessions.get(key)
            if sess is None:
                sess = await self._create_async_cffi_session(target_proxy, target_imp)
                self._cffi_sessions[key] = sess
            return "cffi", sess
        if httpx is not None:  # pragma: no cover
            client = self._httpx_clients.get(target_proxy)
            if client is None:
                transport = httpx.AsyncHTTPTransport(local_address="0.0.0.0") if self.force_ipv4 else None
                client = httpx.AsyncClient(
                    http2=HTTP2_AVAILABLE,
                    timeout=httpx.Timeout(self.timeout),
                    proxy=target_proxy,
                    transport=transport,
                    cookies=self.cookies_dict or None,
                    verify=self.verify,
                )
                self._httpx_clients[target_proxy] = client
            return "httpx", client
        raise RuntimeError("Install `httpx` or `curl-cffi` to use AsyncWBClient")

    async def _close_proxy_session_async(self, proxy: Optional[str]) -> None:
        for key in [k for k in list(self._cffi_sessions) if k[0] == proxy]:
            obj = self._cffi_sessions.pop(key, None)
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
        obj = self._httpx_clients.pop(proxy, None)
        if obj is not None:
            try:
                await obj.aclose()
            except Exception:
                pass

    async def rotate_proxy(
        self,
        change_url: Optional[str] = None,
        proxy_url: Optional[str] = None,
    ) -> bool:
        """Async MobileProxy IP rotation with session/cookie reset and TLS rotation."""
        target_change = (change_url or self.proxy_change_url or "").strip()
        if not target_change:
            return False
        target_proxy = self.proxy if proxy_url is None else proxy_url
        try:
            if httpx is not None:
                async with httpx.AsyncClient(timeout=8.0) as c:
                    status_code = (await c.get(target_change)).status_code
            elif CURL_CFFI_AVAILABLE and cffi_requests is not None:
                async with cffi_requests.AsyncSession(timeout=8.0) as c:
                    status_code = (await c.get(target_change)).status_code
            else:
                return False
            if status_code < 400:
                self.ip_rotations += 1
                await self._close_proxy_session_async(target_proxy)
                if self.proxy_pool is not None:
                    self.proxy_pool.reset_cooldowns()
                self._next_impersonate()
            await asyncio.sleep(2.0)
            return status_code < 400
        except Exception as exc:
            logger.warning(f"Async proxy rotation failed: {exc}")
            return False

    async def _raw_get(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
        *,
        proxy: Optional[str] = None,
        impersonate: Optional[str] = None,
    ) -> HttpResponse:
        target_proxy = self.proxy if proxy is None else proxy
        target_imp = self.impersonate if impersonate is None else impersonate
        for ssl_retry in range(2):
            _, client = await self._ensure_client(proxy=target_proxy, impersonate=target_imp)
            req_headers = self.build_headers(headers, impersonate=target_imp, url=url)
            try:
                r = await client.get(url, params=params, headers=req_headers)
                return HttpResponse(
                    status_code=r.status_code,
                    text=r.text,
                    content=r.content,
                    headers={k.lower(): v for k, v in r.headers.items()},
                )
            except Exception as exc:
                if ssl_retry == 0 and _is_curl_77_error(str(exc)) and self.verify is not False:
                    logger.warning("Async curl(77) CA error detected — switching transport verify=False.")
                    self.verify = False
                    await self._close_proxy_session_async(target_proxy)
                    continue
                raise
        raise WBNetworkError(f"Async request failed for {url}")  # pragma: no cover

    async def get_json(
        self,
        url: str,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """Async fetch JSON payload with ProxyPool failover, rotation, and bounded direct-IP retries."""
        if self.has_proxy_pool and self.proxy_pool is not None:
            return await self._get_json_with_pool_async(url, params=params, headers=headers)

        has_single_proxy = bool(self.proxy)
        can_rotate = bool(self.proxy_change_url)
        direct_mode = not has_single_proxy and not can_rotate
        max_attempts = 2 if direct_mode and self.max_retries > 1 else self.max_retries

        last_exc: Optional[Exception] = None
        for attempt in range(max_attempts):
            if direct_mode:
                wait = self._direct_wait_seconds()
                if wait > 0:
                    await asyncio.sleep(wait)
            try:
                resp = await self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=self.proxy,
                    impersonate=self.impersonate,
                )
                is_blocked = resp.status_code in (403, 429, 439, 498)
                if is_blocked:
                    if can_rotate and attempt + 1 < max_attempts:
                        await self.rotate_proxy(self.proxy_change_url, self.proxy)
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                    if attempt + 1 < max_attempts:
                        await self._close_proxy_session_async(self.proxy)
                        self._next_impersonate()
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                if resp.status_code in (500, 502, 503, 504) and attempt + 1 < max_attempts:
                    await asyncio.sleep(self._backoff(attempt))
                    continue

                self._raise_for_status(resp, url)
                return resp.json()
            except (WBNotFoundError, WBAntiBotError, WBRateLimitError):
                raise
            except WBNetworkError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise
            except Exception as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    await self._close_proxy_session_async(self.proxy)
                    self._next_impersonate()
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                raise WBNetworkError(f"Async request failed for {url}: {exc}") from exc
        raise WBNetworkError(f"Async request failed for {url}: {last_exc}")

    async def _get_json_with_pool_async(
        self,
        url: str,
        *,
        params: Optional[Dict[str, Any]] = None,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        assert self.proxy_pool is not None
        tried: Set[str] = set()
        attempts_budget = max(self.max_retries, len(self.proxy_pool) + 1)
        last_exc: Optional[Exception] = None

        for attempt in range(attempts_budget):
            slot = await self.proxy_pool.acquire_async(exclude=tried if tried else None)
            if slot is None:
                break
            tried.add(slot.url)
            imp = self._effective_impersonate(slot)

            try:
                resp = await self._raw_get(
                    url,
                    params=params,
                    headers=headers,
                    proxy=slot.url,
                    impersonate=imp,
                )
                if resp.status_code == 404:
                    self.proxy_pool.mark_success(slot)
                    self._raise_for_status(resp, url)

                if resp.status_code in (403, 429, 439, 498):
                    await self._close_proxy_session_async(slot.url)
                    self._next_impersonate(slot)
                    slot_change = slot.change_url or self.proxy_change_url
                    if slot_change:
                        if await self.rotate_proxy(slot_change, slot.url):
                            tried.discard(slot.url)
                            continue
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}")
                    if self.proxy_pool.healthy_count() > 0:
                        continue
                    self._raise_for_status(resp, url)

                if resp.status_code >= 500:
                    self.proxy_pool.mark_blocked(slot, reason=f"HTTP {resp.status_code}", cooldown_seconds=15.0)
                    last_exc = WBNetworkError(f"Wildberries upstream server error {resp.status_code} at {url}")
                    if attempt + 1 < attempts_budget:
                        await asyncio.sleep(self._backoff(attempt))
                        continue
                    raise last_exc

                self._raise_for_status(resp, url)
                self.proxy_pool.mark_success(slot)
                return resp.json()
            except (WBNotFoundError, WBAntiBotError, WBRateLimitError):
                raise
            except Exception as exc:
                last_exc = exc
                await self._close_proxy_session_async(slot.url)
                self.proxy_pool.mark_blocked(slot, reason=str(exc), cooldown_seconds=30.0)
                if attempt + 1 < attempts_budget and self.proxy_pool.healthy_count() > 0:
                    await asyncio.sleep(self._backoff(attempt))
                    continue
                break

        raise last_exc or WBNetworkError(f"All proxies in pool failed or cooling down for {url}")

    async def ping(self, url: str = "https://cdn.wbbasket.ru/api/v3/upstreams") -> Dict[str, Any]:
        slot: Optional[ProxySlot] = None
        target_proxy = self.proxy
        target_imp = self.impersonate
        if self.has_proxy_pool and self.proxy_pool is not None:
            slot = await self.proxy_pool.acquire_async()
            if slot is not None:
                target_proxy = slot.url
                target_imp = self._effective_impersonate(slot)
        t0 = time.perf_counter()
        try:
            resp = await self._raw_get(url, proxy=target_proxy, impersonate=target_imp)
            ms = round((time.perf_counter() - t0) * 1000, 1)
            blocked = resp.status_code in (403, 439, 498)
            if slot is not None and self.proxy_pool is not None:
                if resp.status_code == 200:
                    self.proxy_pool.mark_success(slot)
                elif blocked or resp.status_code == 429:
                    self.proxy_pool.mark_blocked(slot, reason=f"ping HTTP {resp.status_code}")
            return {
                "ok": resp.status_code == 200,
                "status_code": resp.status_code,
                "blocked": blocked,
                "latency_ms": ms,
                "bytes": len(resp.content),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
                "has_wbaas_token": bool(self.wbaas_token),
                "ip_rotations": self.ip_rotations,
            }
        except Exception as exc:
            ms = round((time.perf_counter() - t0) * 1000, 1)
            return {
                "ok": False,
                "status_code": 0,
                "blocked": False,
                "latency_ms": ms,
                "error": str(exc),
                "proxy": mask_proxy_url(target_proxy),
                "impersonate": target_imp,
                "has_wbaas_token": bool(self.wbaas_token),
                "ip_rotations": self.ip_rotations,
            }

    async def close(self) -> None:
        for obj in list(self._cffi_sessions.values()):
            if obj is not None:
                try:
                    await obj.close()
                except Exception:
                    pass
        self._cffi_sessions.clear()
        for obj in list(self._httpx_clients.values()):
            if obj is not None:
                try:
                    await obj.aclose()
                except Exception:
                    pass
        self._httpx_clients.clear()
