"""
Wildberries SDK Pro (`wb_parser` / `wb-sdk-pro`).

Modular Python SDK, Async Client, CLI (`wb-parser` / `wb-sdk`), Native MCP Server (`wb-mcp`),
and optional 7-Tab CustomTkinter Desktop GUI (`wb-gui`) for:
- Direct `wbbasket.ru` CDN card extraction (`card.json`, `.webp` images, `basket-01..65+` upstreams)
- Sharded review extraction & analytics (`feedbacks1`/`feedbacks2` via `root_id % 100 >= 50`)
- Live WB Wallet & WB Club discount calculation (`WB Кошелёк` / `ВБ Клуб`)
- Multi-page Search Rank Tracking with SQLite history deltas
- Smart Review Analyzer & Hybrid AI Engine: Offline NLP, Free zero-key AI (`g4f` / local `Ollama`),
  Hybrid (`OpenRouter` `:free` / `Groq` / `Gemini`), and Paid APIs (`OpenAI` / `DeepSeek` / `ProxyAPI`)
- SQLite price-drop tracking, Telegram notifications, and Excel/CSV/JSON/JSONL/DataFrame exports

Supports CPython 3.8-3.16, PyPy 3.8-3.12, and Free-Threaded No-GIL (3.13t-3.16t).
"""

from __future__ import annotations

__version__ = "2.6.3"

from wb_parser.ai import (
    AI_PROVIDER_PRESETS,
    AIChatResult,
    AIClient,
    AIProviderInfo,
    AIProviderResult,
    FREE_G4F_CANDIDATES,
    fetch_g4f_provider_models,
    find_ai_provider,
    generate_completion,
    get_g4f_version,
    is_g4f_available,
    list_ai_providers,
    list_g4f_providers,
    quick_scan_ai_providers,
    test_ai_provider,
)

from wb_parser.client import AsyncWBClient, ParseWB, WBClient, filter_products
from wb_parser.config import (
    DEFAULT_DEST,
    DEST_CODES,
    DONATE_TRONSCAN_URL,
    DONATE_USDT_TRC20,
    MOBILEPROXY_FREE_TRIAL_URL,
    MOBILEPROXY_REFERRAL_URL,
    WBConfig,
    resolve_proxy_change_url,
)
from wb_parser.exceptions import (
    WBAntiBotError,
    WBError,
    WBNetworkError,
    WBNotFoundError,
    WBRateLimitError,
    WBValidationError,
)
from wb_parser.cookies import (
    build_sec_ch_ua_headers,
    extract_cookies_bundle,
    format_cookie_header,
    infer_impersonate_from_ua,
    load_own_cookies_bundle,
    parse_cookie_header,
    save_own_cookies_bundle,
)
from wb_parser.export import (
    rank_results_to_excel,
    reviews_to_excel,
    to_csv,
    to_dataframe,
    to_excel,
    to_json,
    to_jsonl,
)
from wb_parser.http import extract_wbaas_user_agent
from wb_parser.mobileproxy import MobileProxySpace
from wb_parser.models import (
    Feedback,
    FeedbackInfo,
    Item,
    Items,
    PriceRecord,
    WBProduct,
    WBSearchPage,
)
from wb_parser.proxy_pool import (
    DEFAULT_IMPERSONATE_POOL,
    SAFARI_IOS_PROFILES,
    ProxyPool,
    ProxySlot,
    has_masked_proxy_password,
    is_safari_impersonate,
    normalize_proxy_url,
    parse_proxy_list,
    pick_safari_ios_impersonate,
)
from wb_parser.rank import RankResult, WBRankTracker
from wb_parser.reviews import ReviewItem, ReviewSummary, SmartReviewAnalyzer
from wb_parser.shards import (
    DEFAULT_BASKET_RANGES,
    BasketRoute,
    BasketRouter,
    calculate_feedback_shard,
    classify_target,
    extract_nm_id,
    extract_seller_id,
    feedback_url,
)
from wb_parser.telegram import (
    BotInstanceLock,
    TelegramNotifier,
    WBTelegramBot,
    mask_proxy_url,
    normalize_tg_proxy,
    render_progress_bar,
    render_telegram_progress_bar,
)
from wb_parser.tracker import WBPriceTracker
from wb_parser.wallet import WBWalletCalculator, WalletPriceResult, WalletSettings

__all__ = [
    "__version__",
    "AI_PROVIDER_PRESETS",
    "AIChatResult",
    "AIClient",
    "AIProviderInfo",
    "AIProviderResult",
    "AsyncWBClient",
    "BasketRoute",
    "BasketRouter",
    "BotInstanceLock",
    "DEFAULT_BASKET_RANGES",
    "DEFAULT_DEST",
    "DEFAULT_IMPERSONATE_POOL",
    "DEST_CODES",
    "DONATE_TRONSCAN_URL",
    "DONATE_USDT_TRC20",
    "FREE_G4F_CANDIDATES",
    "Feedback",
    "FeedbackInfo",
    "Item",
    "Items",
    "MOBILEPROXY_FREE_TRIAL_URL",
    "MOBILEPROXY_REFERRAL_URL",
    "MobileProxySpace",
    "ParseWB",
    "PriceRecord",
    "ProxyPool",
    "ProxySlot",
    "RankResult",
    "ReviewItem",
    "ReviewSummary",
    "SAFARI_IOS_PROFILES",
    "SmartReviewAnalyzer",
    "TelegramNotifier",
    "WBAntiBotError",
    "WBClient",
    "WBConfig",
    "WBError",
    "WBNetworkError",
    "WBNotFoundError",
    "WBPriceTracker",
    "WBProduct",
    "WBRankTracker",
    "WBRateLimitError",
    "WBSearchPage",
    "WBTelegramBot",
    "WBValidationError",
    "WBWalletCalculator",
    "WalletPriceResult",
    "WalletSettings",
    "build_sec_ch_ua_headers",
    "calculate_feedback_shard",
    "classify_target",
    "extract_cookies_bundle",
    "extract_nm_id",
    "extract_seller_id",
    "extract_wbaas_user_agent",
    "feedback_url",
    "fetch_g4f_provider_models",
    "filter_products",
    "find_ai_provider",
    "format_cookie_header",
    "generate_completion",
    "get_g4f_version",
    "has_masked_proxy_password",
    "infer_impersonate_from_ua",
    "is_g4f_available",
    "is_safari_impersonate",
    "list_ai_providers",
    "list_g4f_providers",
    "load_own_cookies_bundle",
    "mask_proxy_url",
    "normalize_proxy_url",
    "normalize_tg_proxy",
    "parse_cookie_header",
    "parse_proxy_list",
    "pick_safari_ios_impersonate",
    "quick_scan_ai_providers",
    "rank_results_to_excel",
    "render_progress_bar",
    "render_telegram_progress_bar",
    "resolve_proxy_change_url",
    "reviews_to_excel",
    "save_own_cookies_bundle",
    "test_ai_provider",
    "to_csv",
    "to_dataframe",
    "to_excel",
    "to_json",
    "to_jsonl",
]
