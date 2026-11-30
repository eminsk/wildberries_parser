"""
MobileProxy.space / MobileProxy.rent integration for WB SDK Pro (`wb_parser.mobileproxy`).
Provides dynamic IP rotation, modem reconnect delays, and proxy IP checks.
"""

from __future__ import annotations

import json
import logging
import time
import urllib.parse
import urllib.request
from typing import Any, Dict, Optional

from wb_parser.config import (
    MOBILEPROXY_CHANGEIP_BASE,
    MOBILEPROXY_FREE_TRIAL_URL,
    MOBILEPROXY_REFERRAL_URL,
)

logger = logging.getLogger("wb_parser.mobileproxy")

DEFAULT_CHANGEIP_BASE = MOBILEPROXY_CHANGEIP_BASE
DEFAULT_REFERRAL_URL = MOBILEPROXY_REFERRAL_URL
DEFAULT_FREE_TRIAL_URL = MOBILEPROXY_FREE_TRIAL_URL
DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/136.0.0.0 Safari/537.36"
)


class MobileProxySpace:
    """Helper client for MobileProxy.space / MobileProxy.rent dynamic IP rotation."""

    def __init__(
        self,
        proxy_key: Optional[str] = None,
        proxy_url: Optional[str] = None,
        change_url: Optional[str] = None,
        reconnect_delay: float = 4.0,
    ) -> None:
        self.proxy_key = proxy_key or self.extract_proxy_key(change_url)
        self.proxy_url = proxy_url
        self.change_url = change_url or (self.build_change_url(self.proxy_key) if self.proxy_key else None)
        self.reconnect_delay = float(reconnect_delay)
        self.last_rotation_ts: float = 0.0
        self.last_ip: Optional[str] = None
        self.rotations_count: int = 0

    @staticmethod
    def extract_proxy_key(url_or_key: Optional[str]) -> Optional[str]:
        """Extract `proxy_key` from a full URL or return bare key string."""
        if not url_or_key:
            return None
        raw = url_or_key.strip()
        if "://" in raw or "proxy_key=" in raw:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(raw).query)
            if "proxy_key" in qs and qs["proxy_key"]:
                return qs["proxy_key"][0].strip()
        return raw or None

    @staticmethod
    def build_change_url(proxy_key: str, fmt: str = "json") -> str:
        """Construct standard MobileProxy IP rotation URL."""
        clean_key = proxy_key.strip()
        return f"{DEFAULT_CHANGEIP_BASE}?proxy_key={urllib.parse.quote(clean_key)}&format={fmt}"

    def rotate_ip(self, wait_reconnect: bool = True, timeout: int = 15) -> Dict[str, Any]:
        """Trigger modem reconnect & IP rotation via MobileProxy URL."""
        if not self.change_url:
            raise ValueError(
                "Cannot rotate IP: neither proxy_key nor change_url is configured. "
                f"Get a proxy key at {DEFAULT_REFERRAL_URL}"
            )

        logger.info("[MobileProxy] Triggering modem IP rotation...")
        req = urllib.request.Request(self.change_url, headers={"User-Agent": DEFAULT_USER_AGENT})
        result: Dict[str, Any] = {"status": "UNKNOWN", "raw": ""}
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw_text = resp.read().decode("utf-8", errors="replace").strip()
                result["raw"] = raw_text
                try:
                    data = json.loads(raw_text)
                    if isinstance(data, dict):
                        result.update(data)
                        if data.get("new_ip"):
                            self.last_ip = str(data["new_ip"])
                except Exception:
                    result["message"] = raw_text

            self.rotations_count += 1
            self.last_rotation_ts = time.monotonic()
            if wait_reconnect and self.reconnect_delay > 0:
                time.sleep(self.reconnect_delay)
            result["success"] = True
            return result
        except Exception as exc:
            logger.warning(f"[MobileProxy] IP rotation failed: {exc}")
            result["success"] = False
            result["error"] = str(exc)
            return result

    def get_current_ip(self, timeout: int = 10) -> Optional[str]:
        """Query current outbound IP address through the configured proxy."""
        opener = urllib.request.build_opener()
        if self.proxy_url:
            opener.add_handler(urllib.request.ProxyHandler({"http": self.proxy_url, "https": self.proxy_url}))
        for check_url in ("https://api.ipify.org?format=json", "https://ifconfig.me/ip"):
            try:
                req = urllib.request.Request(check_url, headers={"User-Agent": DEFAULT_USER_AGENT})
                with opener.open(req, timeout=timeout) as resp:
                    text = resp.read().decode("utf-8", errors="replace").strip()
                    if text.startswith("{"):
                        return str(json.loads(text).get("ip") or "") or None
                    return text or None
            except Exception:
                continue
        return None


__all__ = [
    "DEFAULT_CHANGEIP_BASE",
    "DEFAULT_FREE_TRIAL_URL",
    "DEFAULT_REFERRAL_URL",
    "MobileProxySpace",
]
