"""
Configuration defaults, regional destination codes, and settings helpers for WB SDK.
"""

from __future__ import annotations

import json
import urllib.parse
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Union

TELEGRAM_CHANNEL_URL = "https://t.me/avito_sdk_pro"
DOCS_URL = "https://eminsk.github.io/wb-sdk-pro.html"
ISSUES_URL = "https://github.com/eminsk/wildberries_parser/issues"
REPO_URL = "https://github.com/eminsk/wildberries_parser"
UPSTREAMS_URL = "https://cdn.wbbasket.ru/api/v3/upstreams"

MOBILEPROXY_REFERRAL_URL = "https://mobileproxy.rent/?p=279117"
MOBILEPROXY_FREE_TRIAL_URL = "https://mobileproxy.rent/user.html?free&p=279117"
MOBILEPROXY_CHANGEIP_BASE = "https://changeip.mobileproxy.space/"
ASTROPROXY_URL = "https://astroproxy.com"
ASOCKS_URL = "https://asocks.com"
DONATE_USDT_TRC20 = "TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P"
DONATE_TRONSCAN_URL = "https://tronscan.org/#/address/TDVbEdnpgNgoAhNcn1EwXxWHiR3RKLit5P"


def resolve_proxy_change_url(
    proxy_change_url: Optional[str] = None,
    mobileproxy_key: Optional[str] = None,
) -> Optional[str]:
    """Normalize a full proxy rotation URL or expand a bare `mobileproxy_key`."""
    raw = (proxy_change_url or "").strip()
    if raw:
        if "://" in raw:
            return raw
        mobileproxy_key = raw

    key = (mobileproxy_key or "").strip()
    if not key:
        return None
    if "://" in key:
        return key
    if "proxy_key=" in key:
        qs = urllib.parse.parse_qs(urllib.parse.urlparse(key).query)
        key = (qs.get("proxy_key") or [key])[0].strip()
    return f"{MOBILEPROXY_CHANGEIP_BASE}?proxy_key={urllib.parse.quote(key)}&format=json"

# Well-known Wildberries warehouse/delivery destination IDs (dest parameter)
DEST_CODES: Dict[str, int] = {
    "Москва": -1257786,
    "Санкт-Петербург": -1198055,
    "Казань": -2133464,
    "Екатеринбург": -5818883,
    "Новосибирск": -364763,
    "Краснодар": -1281648,
    "Минск": 123585857,
    "Алматы": 85,
}
DEFAULT_DEST = DEST_CODES["Москва"]


@dataclass
class WBConfig:
    """Configuration container for CLI, GUI, and programmatic WB scraping."""

    targets: List[str] = field(default_factory=list)
    dest: int = DEFAULT_DEST
    currency: str = "rub"
    lang: str = "ru"
    proxy: Optional[str] = None
    proxies: List[str] = field(default_factory=list)
    proxy_change_url: Optional[str] = None
    mobileproxy_key: Optional[str] = None
    proxy_min_interval: float = 4.0
    proxy_cooldown: float = 60.0
    direct_min_interval: float = 1.0
    impersonate: str = "auto"
    cookies: Optional[str] = None
    wbaas_token: Optional[str] = None
    user_agent: Optional[str] = None
    min_price: int = 0
    max_price: int = 999_999_999
    min_discount: int = 0
    min_rating: float = 0.0
    white_keywords: List[str] = field(default_factory=list)
    black_keywords: List[str] = field(default_factory=list)
    with_feedbacks: bool = True
    enrich_cdn: bool = True
    max_pages: int = 5
    limit: int = 200
    interval_sec: int = 60
    pause_sec: float = 1.5
    timeout: float = 12.0
    force_ipv4: bool = True
    tg_token: Optional[str] = None
    tg_chat_id: Optional[str] = None
    tg_proxy: Optional[str] = None
    tracker_db: str = "wb_prices.db"
    output_dir: Path = Path("result")

    @classmethod
    def from_file(cls, path: Union[str, Path]) -> "WBConfig":
        """Load configuration from JSON or TOML file."""
        cfg_path = Path(path)
        if not cfg_path.exists():
            raise FileNotFoundError(f"Configuration file not found: {cfg_path}")

        suffix = cfg_path.suffix.lower()
        if suffix == ".json":
            raw = json.loads(cfg_path.read_text(encoding="utf-8"))
        elif suffix == ".toml":
            try:
                import tomllib
            except ImportError:
                try:
                    import tomli as tomllib  # type: ignore[no-redef]
                except ImportError as exc:  # pragma: no cover
                    raise RuntimeError("TOML parsing on Python <3.11 requires `tomli`: uv add tomli") from exc
            raw = tomllib.loads(cfg_path.read_bytes().decode("utf-8"))
            raw = raw.get("wildberries", raw) if isinstance(raw, dict) else {}
        else:
            raise ValueError(f"Unsupported config format: {suffix}")

        cfg = cls()
        for key, value in raw.items():
            if hasattr(cfg, key):
                if key == "output_dir":
                    value = Path(value)
                elif key == "proxies":
                    if isinstance(value, str):
                        value = [ln.strip() for ln in value.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                    elif isinstance(value, (list, tuple)):
                        value = [str(v).strip() for v in value if str(v).strip()]
                    else:
                        value = []
                setattr(cfg, key, value)
        return cfg

    def to_dict(self) -> Dict[str, Any]:
        """Serialize config into a JSON-safe dictionary."""
        data = dict(self.__dict__)
        data["output_dir"] = str(self.output_dir)
        return data
