"""
Wildberries SDK Pro — Modern Dark 7-Tab Desktop GUI Application (`wb-gui`).

Modular, thread-safe CustomTkinter interface (optional `[gui]` extra) supporting:
- Parser tab: URL/nm_id/seller/search targets, price/discount/rating/keyword filters, 24/7 loop
- Catalog feed: live cards, WB Wallet checkout price, price-drop badges, Excel/CSV/JSON export
- Search Rank Tracker tab: batch `nm_id : query` checks across pages 1..N with SQLite deltas & .xlsx
- Smart Review Analyzer tab: exact-color or root_id review pros/cons/size fit (offline, free g4f, Ollama, or paid OpenAI/DeepSeek/OpenRouter/ProxyAPI + live ⚡ AI Health Check)
- Proxy & Session tab: regional `dest`, HTTP/SOCKS5 proxy, rotation URL, cookies/wbaas, CDN ping
- Decoupled Telegram alerts & live execution Logs tab
"""

from __future__ import annotations

import json
import logging
import queue
import random
import re
import sys
import threading
import webbrowser
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

try:
    from tkinter import filedialog
except ImportError:  # pragma: no cover
    filedialog = None  # type: ignore[assignment]

try:
    import customtkinter as ctk
except ImportError:  # pragma: no cover
    ctk = None

from wb_parser import __version__
from wb_parser.ai import (
    AI_PROVIDER_PRESETS,
    get_g4f_version,
    quick_scan_ai_providers,
    test_ai_provider,
)
from wb_parser.browser import (
    harvest_wb_session,
    is_browser_available,
    is_session_capture_available,
)
from wb_parser.client import WBClient, filter_products
from wb_parser.config import (
    DEFAULT_DEST,
    DEST_CODES,
    DONATE_TRONSCAN_URL,
    DONATE_USDT_TRC20,
    ISSUES_URL,
    MOBILEPROXY_FREE_TRIAL_URL,
    MOBILEPROXY_REFERRAL_URL,
    REPO_URL,
    TELEGRAM_CHANNEL_URL,
    resolve_proxy_change_url,
)
from wb_parser.cookies import load_own_cookies_bundle, save_own_cookies_bundle
from wb_parser.exceptions import WBAntiBotError, WBRateLimitError
from wb_parser.export import rank_results_to_excel, reviews_to_excel, to_csv, to_excel, to_json
from wb_parser.http import CURL_CFFI_AVAILABLE
from wb_parser.models import WBProduct
from wb_parser.proxy_pool import (
    has_masked_proxy_password,
    mask_proxy_url,
    normalize_proxy_url,
    parse_proxy_list,
)
from wb_parser.rank import RankResult, WBRankTracker
from wb_parser.reviews import ReviewSummary, SmartReviewAnalyzer
from wb_parser.telegram import TelegramNotifier, WBTelegramBot

logger = logging.getLogger("wb_parser.gui")


def _get_base_dir() -> Path:
    """Resolve base application directory safely for both normal and PyInstaller execution."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent.parent.parent


def _resolve_asset(filename: str) -> Optional[Path]:
    """Locate a bundled GUI asset cleanly across PyInstaller, wheel install, and source tree."""
    candidates: List[Path] = []
    if hasattr(sys, "_MEIPASS"):
        candidates.append(Path(getattr(sys, "_MEIPASS")) / "assets" / filename)
    candidates.extend([
        _get_base_dir() / "assets" / filename,
        Path(__file__).resolve().parent / "assets" / filename,
    ])
    for candidate in candidates:
        if candidate.exists():
            return candidate
    return None


def resolve_gui_proxy_context(
    proxy_string: str = "",
    proxies_text: str = "",
    proxy_change_url: str = "",
) -> Dict[str, Any]:
    """Validate and normalize GUI proxy fields into client-ready arguments."""
    raw_single = (proxy_string or "").strip()
    raw_pool = (proxies_text or "").strip()
    if raw_single and has_masked_proxy_password(raw_single):
        raise ValueError("Пароль одиночного прокси замаскирован ('***'). Введите реальный пароль.")
    if raw_pool and has_masked_proxy_password(raw_pool):
        raise ValueError("В списке пула прокси найден замаскированный пароль ('***'). Введите реальные данные.")

    pool_list = parse_proxy_list(raw_pool) if raw_pool else []
    norm_single = normalize_proxy_url(raw_single) if raw_single else None
    change_url = resolve_proxy_change_url(proxy_change_url)

    mode = "pool" if pool_list else ("mobile" if (norm_single and change_url) else ("proxy" if norm_single else "direct"))
    return {
        "proxy": norm_single,
        "proxies": pool_list,
        "proxy_change_url": change_url,
        "mode": mode,
        "has_proxy": bool(pool_list or norm_single),
    }


def _parse_int(raw: Any, default: int, *, minimum: int = 1) -> int:
    """Safely parse integer GUI entry values with bounds clamping."""
    try:
        val = int(str(raw).strip())
        return max(minimum, val)
    except (TypeError, ValueError):
        return max(minimum, default)


def _split_rank_pair_line(line: str) -> Optional[Tuple[str, str]]:
    """Split `<nm_id_or_url> : <keyword>` or `<nm_id_or_url> <keyword>` cleanly."""
    text = (line or "").strip()
    if not text:
        return None
    for sep in (" : ", "|", "\t", ";"):
        if sep in text:
            left, right = text.split(sep, 1)
            if left.strip() and right.strip():
                return left.strip(), right.strip()
    for dash_sep in (" — ", " - "):
        if dash_sep in text:
            left, right = text.split(dash_sep, 1)
            l_clean, r_clean = left.strip(), right.strip()
            if r_clean and (l_clean.isdigit() or l_clean.startswith(("http://", "https://"))):
                return l_clean, r_clean
    scheme_pos = text.find("://")
    search_from = scheme_pos + 3 if scheme_pos != -1 else 0
    sep = text.find(":", search_from)
    if sep != -1:
        left_clean, right_clean = text[:sep].strip(), text[sep + 1 :].strip()
        if left_clean and right_clean:
            return left_clean, right_clean
    match = re.match(r"^\s*(https?://\S+|\d+)\s+(.+?)\s*$", text)
    if match:
        return match.group(1).strip(), match.group(2).strip()
    return None


def compute_gui_url_pause(
    target_idx: int,
    *,
    total_targets: int = 1,
    has_proxy: bool = False,
) -> float:
    """Compute gentle randomized delay between consecutive GUI targets to avoid burst throttling."""
    if total_targets <= 1 or target_idx >= total_targets:
        return 0.0
    if has_proxy:
        return round(random.uniform(0.4, 1.1), 2)
    return round(random.uniform(1.2, 2.6), 2)


def classify_proxy_error(
    status_code: int = 0,
    blocked: bool = False,
    error: Optional[str] = None,
    *,
    has_proxy: bool = False,
    has_wbaas: bool = False,
) -> Tuple[str, str]:
    """Return user-friendly diagnostic message & badge color for GUI proxy/CDN ping."""
    err_low = (error or "").lower()
    if "замаскирован" in err_low or "masked" in err_low or "***" in err_low or "**" in err_low:
        return ("❌ Пароль прокси скрыт ('***') — введите реальный пароль", "#ef4444")
    if "curl: (77)" in err_low or "cafile" in err_low or "certificate verify failed" in err_low:
        return ("❌ Ошибка SSL-сертификата Windows (curl 77) — проверьте curl_cffi / сертификаты", "#ef4444")
    if status_code in (403, 439, 498) or blocked:
        hint = (
            "обновите Cookies / x-wbaas-token через браузер или смените RU IP"
            if (has_proxy or has_wbaas)
            else "подключите RU 4G прокси или x-wbaas-token"
        )
        return (
            f"❌ HTTP {status_code or 498} (WBAAS Anti-Bot) — {hint}",
            "#ef4444",
        )
    if status_code == 429:
        return ("⚠️ HTTP 429 (Лимит запросов) — включите ротацию IP или пул прокси", "#f59e0b")
    if any(tok in err_low for tok in ("407", "proxy authentication", "auth")):
        return ("❌ HTTP 407: неверный логин или пароль прокси", "#ef4444")
    if any(tok in err_low for tok in ("timeout", "timed out")):
        return ("❌ Таймаут соединения через прокси (проверьте IP:PORT и доступность)", "#ef4444")
    if any(tok in err_low for tok in ("connection refused", "cannot connect", "resolve", "proxy")):
        return (f"❌ Ошибка сети/прокси: {error}", "#ef4444")
    return (f"❌ HTTP {status_code} ({error or 'Ошибка подключения'})", "#ef4444")


class WBGUIConfig:
    """Persistent GUI settings stored in `storage/gui_config.json`."""

    CONFIG_PATH = _get_base_dir() / "storage" / "gui_config.json"

    def __init__(self) -> None:
        self.targets: List[str] = [
            "https://www.wildberries.ru/catalog/141217830/detail.aspx",
            "181851928",
        ]
        self.dest_name: str = "Москва"
        self.max_pages: int = 3
        self.limit: int = 100
        self.interval_sec: int = 60
        self.min_price: str = ""
        self.max_price: str = ""
        self.min_discount: str = ""
        self.min_rating: str = ""
        self.white_keywords: str = ""
        self.black_keywords: str = ""
        self.with_feedbacks: bool = True
        self.enrich_cdn: bool = True
        self.continuous_monitor: bool = False
        self.proxy_string: str = ""
        self.proxies_text: str = ""
        self.proxy_change_url: str = ""
        self.cookies: str = ""
        self.wbaas_token: str = ""
        self.user_agent: str = ""
        self.tg_token: str = ""
        self.tg_chat_id: str = ""
        self.tg_proxy: str = ""
        self.tg_notify: bool = False
        self.rank_pairs: List[str] = [
            "141217830 : кроссовки sb dunk",
            "339182812 : кеды мужские",
        ]
        self.rank_pages: int = 3
        self.rank_sort: str = "popular"
        self.review_target: str = "141217830"
        self.review_only_color: bool = True
        self.review_ai_mode: str = "auto"
        self.review_ai_provider: str = "Auto Free Pool (g4f)"
        self.review_ai_model: str = ""
        self.review_ai_key: str = ""
        self.review_ai_url: str = ""

    @classmethod
    def load(cls) -> "WBGUIConfig":
        cfg = cls()
        if cls.CONFIG_PATH.exists():
            try:
                data = json.loads(cls.CONFIG_PATH.read_text(encoding="utf-8"))
                for key, val in data.items():
                    if hasattr(cfg, key):
                        setattr(cfg, key, val)
            except Exception as exc:
                logger.warning(f"Could not load gui_config.json: {exc}")
        return cfg

    def save(self) -> None:
        try:
            self.CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
            self.CONFIG_PATH.write_text(
                json.dumps(self.__dict__, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        except Exception as exc:
            logger.warning(f"Could not save gui_config.json: {exc}")


class _QueueLogHandler(logging.Handler):
    """Forwards SDK log records into the GUI thread-safe queue."""

    def __init__(self, target_queue: "queue.Queue[str]") -> None:
        super().__init__()
        self.target_queue = target_queue

    def emit(self, record: logging.LogRecord) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.target_queue.put(f"[{ts}] [{record.levelname}] {record.getMessage()}")


class WBGUIApp:
    """Main dark-themed desktop interface built on CustomTkinter."""

    def __init__(self) -> None:
        if ctk is None:  # pragma: no cover
            raise RuntimeError('customtkinter is required for GUI. Run: uv add "wb-sdk-pro[gui]"')

        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")

        self.root = ctk.CTk()
        self.root.title("WB SDK Pro — Парсер & Мониторинг Wildberries")
        self.root.geometry("1160x780")
        self.root.minsize(980, 660)

        if sys.platform.startswith("win"):
            try:
                import ctypes

                ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                    f"eminsk.wbsdkpro.desktop.{__version__}"
                )
            except Exception:
                pass

        self._app_photo_icon = None
        ico_path = _resolve_asset("icon.ico")
        if ico_path:
            try:
                self.root.iconbitmap(str(ico_path))
            except Exception:
                pass
        png_path = _resolve_asset("icon.png")
        if png_path:
            try:
                from PIL import Image, ImageTk

                self._app_photo_icon = ImageTk.PhotoImage(Image.open(png_path))
                self.root.iconphoto(True, self._app_photo_icon)
            except Exception:
                pass

        self.config = WBGUIConfig.load()
        self.worker_thread: Optional[threading.Thread] = None
        self.stop_event = threading.Event()
        self.is_running = False

        self.log_queue: queue.Queue[str] = queue.Queue()
        self.item_queue: queue.Queue[WBProduct] = queue.Queue()
        self.status_queue: queue.Queue[tuple[str, str, str]] = queue.Queue()

        self.seen_ids: Set[int] = set()
        self.discovered_items: List[WBProduct] = []
        self.rank_results: List[RankResult] = []
        self.last_review_summary: Optional[ReviewSummary] = None
        self._tg_bot: Optional[WBTelegramBot] = None
        self._tg_bot_thread: Optional[threading.Thread] = None
        self.stats_found = 0
        self.stats_discounts = 0
        self.stats_checks = 0
        self.stats_tg = 0

        self._attach_logger()
        self._build_ui()
        self._load_config_into_ui()
        self._start_pollers()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)

    def _attach_logger(self) -> None:
        handler = _QueueLogHandler(self.log_queue)
        root_logger = logging.getLogger("wb_parser")
        root_logger.setLevel(logging.INFO)
        if not any(isinstance(h, _QueueLogHandler) for h in root_logger.handlers):
            root_logger.addHandler(handler)

    def _make_link_button(self, parent: Any, text: str, url: str, **kwargs: Any) -> Any:
        return ctk.CTkButton(parent, text=text, command=lambda: webbrowser.open(url), **kwargs)

    def _make_labeled_entry(
        self,
        parent: Any,
        label: str,
        placeholder: str,
        width: Optional[int] = None,
        expand: bool = False,
    ) -> Any:
        box = ctk.CTkFrame(parent, fg_color="transparent")
        box.pack(side="left", fill="x" if expand else "none", expand=expand, padx=4)
        ctk.CTkLabel(
            box, text=label, font=ctk.CTkFont(size=11), text_color="#94a3b8"
        ).pack(anchor="w", padx=2, pady=(0, 2))
        kw: Dict[str, Any] = {"placeholder_text": placeholder}
        if width is not None:
            kw["width"] = width
        entry = ctk.CTkEntry(box, **kw)
        entry.pack(fill="x" if expand else "none")
        return entry

    def _build_ui(self) -> None:
        # Top Header Bar
        header = ctk.CTkFrame(self.root, corner_radius=0, height=64, fg_color="#1a1625")
        header.pack(fill="x", side="top")

        self.header_logo = None
        logo_path = _resolve_asset("icon.png")
        if logo_path:
            try:
                from PIL import Image

                self.header_logo = ctk.CTkImage(
                    light_image=Image.open(logo_path),
                    dark_image=Image.open(logo_path),
                    size=(38, 38),
                )
            except Exception:
                pass

        if self.header_logo:
            ctk.CTkLabel(header, image=self.header_logo, text="").pack(side="left", padx=(16, 8), pady=12)

        ctk.CTkLabel(
            header,
            text="WB SDK PRO",
            font=ctk.CTkFont(size=20, weight="bold"),
            text_color="#c084fc",
        ).pack(side="left", padx=(0 if self.header_logo else 20, 8), pady=14)

        tls_label = "Safari iOS / Chrome TLS (curl_cffi)" if CURL_CFFI_AVAILABLE else "Standard HTTP/2"
        if is_session_capture_available():
            tls_label += " + Browser"
        ctk.CTkLabel(
            header,
            text=f"v{__version__} • ProxyPool • {tls_label} • basket-01..65+",
            font=ctk.CTkFont(size=11),
            text_color="#cbd5e1",
            fg_color="#312e81",
            corner_radius=6,
            padx=10,
            pady=3,
        ).pack(side="left", padx=6, pady=18)

        self._make_link_button(
            header,
            text="🐛 Баги / GitHub",
            url=ISSUES_URL,
            width=120,
            height=28,
            fg_color="#334155",
            hover_color="#475569",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="right", padx=(6, 16), pady=16)

        self._make_link_button(
            header,
            text="✈️ Telegram",
            url=TELEGRAM_CHANNEL_URL,
            width=105,
            height=28,
            fg_color="#0284c7",
            hover_color="#0369a1",
            font=ctk.CTkFont(size=12, weight="bold"),
        ).pack(side="right", padx=(6, 0), pady=16)

        ctk.CTkButton(
            header,
            text="☕ Донат",
            width=95,
            height=28,
            fg_color="#ca8a04",
            hover_color="#a16207",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._show_donate_dialog,
        ).pack(side="right", padx=(6, 0), pady=16)

        self.status_pill = ctk.CTkLabel(
            header,
            text="● ГОТОВ К РАБОТЕ",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#22c55e",
            fg_color="#064e3b",
            corner_radius=12,
            padx=14,
            pady=4,
        )
        self.status_pill.pack(side="right", padx=(10, 6), pady=15)

        # Stats strip
        stats = ctk.CTkFrame(self.root, height=34, fg_color="#0f172a", corner_radius=0)
        stats.pack(fill="x", side="top")

        self.lbl_stats_found = ctk.CTkLabel(stats, text="📦 Найдено товаров: 0", text_color="#cbd5e1")
        self.lbl_stats_found.pack(side="left", padx=20, pady=4)

        self.lbl_stats_discounts = ctk.CTkLabel(stats, text="📉 Со скидкой / падением: 0", text_color="#cbd5e1")
        self.lbl_stats_discounts.pack(side="left", padx=20, pady=4)

        self.lbl_stats_checks = ctk.CTkLabel(stats, text="⏱️ Запусков: 0", text_color="#cbd5e1")
        self.lbl_stats_checks.pack(side="left", padx=20, pady=4)

        self.lbl_stats_tg = ctk.CTkLabel(stats, text="✈️ Отправлено в TG: 0", text_color="#cbd5e1")
        self.lbl_stats_tg.pack(side="left", padx=20, pady=4)

        # Tabs
        self.tabview = ctk.CTkTabview(self.root, corner_radius=10, fg_color="#1e293b")
        self.tabview.pack(fill="both", expand=True, padx=16, pady=12)

        self.tab_parse = self.tabview.add("🔍 Парсер")
        self.tab_feed = self.tabview.add("📦 Каталог товаров")
        self.tab_rank = self.tabview.add("📈 Позиции (Rank)")
        self.tab_reviews = self.tabview.add("💬 Умные отзывы")
        self.tab_proxy = self.tabview.add("🌐 Прокси и Сессия")
        self.tab_tg = self.tabview.add("✈️ Telegram")
        self.tab_logs = self.tabview.add("📋 Журнал")

        self._build_parse_tab()
        self._build_feed_tab()
        self._build_rank_tab()
        self._build_reviews_tab()
        self._build_proxy_tab()
        self._build_tg_tab()
        self._build_logs_tab()

    def _build_parse_tab(self) -> None:
        left = ctk.CTkFrame(self.tab_parse, fg_color="transparent")
        left.pack(side="left", fill="both", expand=True, padx=10, pady=10)

        ctk.CTkLabel(
            left,
            text="Ссылки WB (товар, /seller/..., ?search=...), артикулы (nm_id) или запросы (по 1 на строке):",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(anchor="w", padx=4, pady=(0, 4))

        self.txt_targets = ctk.CTkTextbox(left, height=190, font=ctk.CTkFont(size=12))
        self.txt_targets.pack(fill="x", padx=4, pady=(0, 10))

        filter_card = ctk.CTkFrame(left, fg_color="#0f172a", corner_radius=8)
        filter_card.pack(fill="x", padx=4, pady=4)

        ctk.CTkLabel(
            filter_card, text="Фильтры цен, скидок и ключевых слов:", font=ctk.CTkFont(size=12, weight="bold")
        ).pack(anchor="w", padx=12, pady=(8, 4))

        row1 = ctk.CTkFrame(filter_card, fg_color="transparent")
        row1.pack(fill="x", padx=8, pady=4)
        self.entry_min_price = self._make_labeled_entry(row1, "Мин. цена (₽)", "0", width=115)
        self.entry_max_price = self._make_labeled_entry(row1, "Макс. цена (₽)", "50000", width=115)
        self.entry_min_discount = self._make_labeled_entry(row1, "Мин. скидка (%)", "0", width=115)
        self.entry_min_rating = self._make_labeled_entry(row1, "Мин. рейтинг", "4.5", width=115)

        row2 = ctk.CTkFrame(filter_card, fg_color="transparent")
        row2.pack(fill="x", padx=8, pady=(4, 10))
        self.entry_white = self._make_labeled_entry(row2, "Белый список (через запятую)", "nike, кожа", expand=True)
        self.entry_black = self._make_labeled_entry(row2, "Минус-слова (чёрный список)", "б/у, уценка", expand=True)

        # Right panel: execution settings & start/stop
        right = ctk.CTkFrame(self.tab_parse, width=290, fg_color="#0f172a", corner_radius=8)
        right.pack(side="right", fill="y", padx=10, pady=10)
        right.pack_propagate(False)

        ctk.CTkLabel(right, text="Параметры сбора", font=ctk.CTkFont(size=14, weight="bold")).pack(
            anchor="w", padx=14, pady=(14, 10)
        )

        row_lim = ctk.CTkFrame(right, fg_color="transparent")
        row_lim.pack(fill="x", padx=14, pady=4)
        ctk.CTkLabel(row_lim, text="Макс. страниц:", font=ctk.CTkFont(size=12)).pack(side="left")
        self.entry_pages = ctk.CTkEntry(row_lim, width=70)
        self.entry_pages.pack(side="right")

        row_cnt = ctk.CTkFrame(right, fg_color="transparent")
        row_cnt.pack(fill="x", padx=14, pady=4)
        ctk.CTkLabel(row_cnt, text="Лимит товаров:", font=ctk.CTkFont(size=12)).pack(side="left")
        self.entry_limit = ctk.CTkEntry(row_cnt, width=70)
        self.entry_limit.pack(side="right")

        row_int = ctk.CTkFrame(right, fg_color="transparent")
        row_int.pack(fill="x", padx=14, pady=4)
        ctk.CTkLabel(row_int, text="Интервал монитор. (сек):", font=ctk.CTkFont(size=12)).pack(side="left")
        self.entry_interval = ctk.CTkEntry(row_int, width=70)
        self.entry_interval.pack(side="right")

        self.var_feedbacks = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(right, text="Собирать отзывы (feedbacks1/2)", variable=self.var_feedbacks).pack(
            anchor="w", padx=14, pady=(10, 4)
        )

        self.var_cdn = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(right, text="Догружать card.json & .webp", variable=self.var_cdn).pack(
            anchor="w", padx=14, pady=4
        )

        self.var_continuous = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(right, text="Цикличный мониторинг 24/7", variable=self.var_continuous).pack(
            anchor="w", padx=14, pady=4
        )

        self.btn_start = ctk.CTkButton(
            right,
            text="▶ ЗАПУСТИТЬ ПАРСЕР",
            height=42,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            font=ctk.CTkFont(size=14, weight="bold"),
            command=self._start_scrape,
        )
        self.btn_start.pack(fill="x", padx=14, pady=(18, 6))

        self.btn_stop = ctk.CTkButton(
            right,
            text="⏹ ОСТАНОВИТЬ",
            height=36,
            fg_color="#dc2626",
            hover_color="#b91c1c",
            state="disabled",
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._stop_scrape,
        )
        self.btn_stop.pack(fill="x", padx=14, pady=4)

        ctk.CTkLabel(
            right,
            text="💡 Подсказка: Артикулы и ссылки на\nтовары загружаются напрямую с CDN\nwbbasket.ru без прокси и банов!",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            justify="left",
        ).pack(anchor="w", padx=14, pady=(14, 6))

    def _build_feed_tab(self) -> None:
        bar = ctk.CTkFrame(self.tab_feed, fg_color="#0f172a", height=46, corner_radius=8)
        bar.pack(fill="x", padx=10, pady=(10, 6))

        ctk.CTkButton(
            bar,
            text="📊 Экспорт Excel (.xlsx)",
            width=165,
            fg_color="#16a34a",
            hover_color="#15803d",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._export_excel,
        ).pack(side="left", padx=8, pady=8)

        ctk.CTkButton(
            bar,
            text="✈ Excel → TG",
            width=125,
            fg_color="#0284c7",
            hover_color="#0369a1",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._send_catalog_excel_tg,
        ).pack(side="left", padx=4, pady=8)

        ctk.CTkButton(
            bar,
            text="📄 Экспорт CSV",
            width=120,
            fg_color="#2563eb",
            hover_color="#1d4ed8",
            command=self._export_csv,
        ).pack(side="left", padx=4, pady=8)

        ctk.CTkButton(
            bar,
            text="{} JSON",
            width=90,
            fg_color="#475569",
            hover_color="#334155",
            command=self._export_json,
        ).pack(side="left", padx=4, pady=8)

        ctk.CTkButton(
            bar,
            text="🗑 Очистить",
            width=90,
            fg_color="#7f1d1d",
            hover_color="#991b1b",
            command=self._clear_feed,
        ).pack(side="right", padx=8, pady=8)

        self.feed_scroll = ctk.CTkScrollableFrame(self.tab_feed, fg_color="#0f172a", corner_radius=8)
        self.feed_scroll.pack(fill="both", expand=True, padx=10, pady=(4, 10))

        self.lbl_empty_feed = ctk.CTkLabel(
            self.feed_scroll,
            text="Собранные товары появятся здесь. Введите артикулы или ссылки во вкладке «Парсер» и нажмите Старт.",
            text_color="#94a3b8",
            font=ctk.CTkFont(size=13),
        )
        self.lbl_empty_feed.pack(pady=40)

    def _build_rank_tab(self) -> None:
        left = ctk.CTkFrame(self.tab_rank, width=370, fg_color="#0f172a", corner_radius=8)
        left.pack(side="left", fill="y", padx=(10, 6), pady=10)
        left.pack_propagate(False)

        ctk.CTkLabel(
            left,
            text="Проверка позиций в выдаче (артикул : запрос):",
            font=ctk.CTkFont(size=13, weight="bold"),
        ).pack(anchor="w", padx=12, pady=(12, 4))

        self.txt_rank_pairs = ctk.CTkTextbox(left, height=220, font=ctk.CTkFont(size=12))
        self.txt_rank_pairs.pack(fill="x", padx=12, pady=(0, 10))

        row_opts = ctk.CTkFrame(left, fg_color="transparent")
        row_opts.pack(fill="x", padx=12, pady=4)
        ctk.CTkLabel(row_opts, text="Глубина (страниц):", font=ctk.CTkFont(size=12)).pack(side="left")
        self.entry_rank_pages = ctk.CTkEntry(row_opts, width=65)
        self.entry_rank_pages.pack(side="right")

        row_sort = ctk.CTkFrame(left, fg_color="transparent")
        row_sort.pack(fill="x", padx=12, pady=4)
        ctk.CTkLabel(row_sort, text="Сортировка:", font=ctk.CTkFont(size=12)).pack(side="left")
        self.opt_rank_sort = ctk.CTkOptionMenu(
            row_sort, values=["popular", "pricedown", "priceup", "rate", "newly"], width=150
        )
        self.opt_rank_sort.pack(side="right")

        self.btn_rank_check = ctk.CTkButton(
            left,
            text="📈 Проверить позиции",
            height=40,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._run_rank_check,
        )
        self.btn_rank_check.pack(fill="x", padx=12, pady=(14, 6))

        ctk.CTkButton(
            left,
            text="📊 Экспорт позиций (.xlsx)",
            height=34,
            fg_color="#16a34a",
            hover_color="#15803d",
            command=self._export_rank_excel,
        ).pack(fill="x", padx=12, pady=4)

        ctk.CTkButton(
            left,
            text="✈ Позиции (.xlsx) → TG",
            height=34,
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._send_rank_excel_tg,
        ).pack(fill="x", padx=12, pady=(2, 4))

        ctk.CTkLabel(
            left,
            text="Формат строк: 401385455 : джинсы женские\nИстория позиций сохраняется в SQLite\nи показывает динамику ▲/▼.",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            justify="left",
        ).pack(anchor="w", padx=12, pady=(12, 6))

        self.rank_scroll = ctk.CTkScrollableFrame(self.tab_rank, fg_color="#0f172a", corner_radius=8)
        self.rank_scroll.pack(side="right", fill="both", expand=True, padx=(6, 10), pady=10)
        self.lbl_rank_placeholder = ctk.CTkLabel(
            self.rank_scroll,
            text="Результаты позиций по ключевым запросам появятся здесь.",
            text_color="#94a3b8",
        )
        self.lbl_rank_placeholder.pack(pady=40)

    def _build_reviews_tab(self) -> None:
        top = ctk.CTkFrame(self.tab_reviews, fg_color="#0f172a", corner_radius=8)
        top.pack(fill="x", padx=10, pady=(10, 6))

        row1 = ctk.CTkFrame(top, fg_color="transparent")
        row1.pack(fill="x", padx=12, pady=(10, 6))

        self.entry_review_target = self._make_labeled_entry(
            row1, "Ссылка WB или артикул (nm_id)", "141217830 или https://www.wildberries.ru/catalog/...", expand=True
        )
        self.var_review_color = ctk.BooleanVar(value=True)
        ctk.CTkCheckBox(
            row1, text="Только этот цвет (nm_id)", variable=self.var_review_color
        ).pack(side="left", padx=(10, 8), pady=(14, 0))

        self.btn_review_run = ctk.CTkButton(
            row1,
            text="🧠 Анализировать отзывы",
            width=200,
            height=36,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            font=ctk.CTkFont(size=13, weight="bold"),
            command=self._run_review_analysis,
        )
        self.btn_review_run.pack(side="right", pady=(12, 0))

        row2 = ctk.CTkFrame(top, fg_color="transparent")
        row2.pack(fill="x", padx=12, pady=(0, 6))

        mode_box = ctk.CTkFrame(row2, fg_color="transparent")
        mode_box.pack(side="left", padx=4)
        ctk.CTkLabel(mode_box, text="Режим AI", font=ctk.CTkFont(size=11), text_color="#94a3b8").pack(anchor="w")
        self._ai_mode_labels = {
            "Авто (Ключ → Free → Оффлайн)": "auto",
            "Бесплатно (g4f)": "free",
            "Платный API (Key)": "paid",
            "Локальный (Ollama)": "local",
            "Оффлайн (Без AI)": "offline",
        }
        self._ai_mode_by_code = {v: k for k, v in self._ai_mode_labels.items()}
        self.opt_review_ai_mode = ctk.CTkOptionMenu(
            mode_box,
            values=list(self._ai_mode_labels.keys()),
            width=215,
            command=self._on_ai_mode_selected,
        )
        self.opt_review_ai_mode.pack()

        prov_box = ctk.CTkFrame(row2, fg_color="transparent")
        prov_box.pack(side="left", padx=4)
        ctk.CTkLabel(prov_box, text="Провайдер (Free / Paid)", font=ctk.CTkFont(size=11), text_color="#94a3b8").pack(anchor="w")
        self._ai_provider_map = {
            "Auto Free Pool (g4f)": "g4f",
            "g4f: Yqcloud": "Yqcloud",
            "g4f: Cloudflare": "Cloudflare",
            "g4f: GLM": "GLM",
            "g4f: DeepInfra": "DeepInfra",
            "g4f: G4FSpace": "G4FSpace",
            "g4f: KiloCode": "KiloCode",
            "g4f: Airforce": "Airforce",
            "g4f: Pollinations": "Pollinations",
            "OpenAI (Official API)": "openai",
            "Anthropic Claude (Official API)": "anthropic",
            "Google Gemini (Official API)": "gemini",
            "DeepSeek (Official API)": "deepseek",
            "Mistral AI (Official API)": "mistral",
            "xAI Grok (Official API)": "xai",
            "OpenRouter (Free + Paid)": "openrouter",
            "Groq (Free Tier + Official)": "groq",
            "ProxyAPI (RU Paid)": "proxyapi",
            "Custom Official API (OpenAI-Compat)": "custom",
            "Ollama (Local Free)": "ollama",
            "LM Studio (Local Free)": "lmstudio",
        }
        self.opt_review_ai_provider = ctk.CTkOptionMenu(
            prov_box,
            values=list(self._ai_provider_map.keys()),
            width=230,
            command=self._on_ai_provider_selected,
        )
        self.opt_review_ai_provider.pack()

        self.entry_review_ai_model = self._make_labeled_entry(
            row2, "Модель (опц. / авто)", "авто по провайдеру (gpt-4o-mini, deepseek-chat...)", expand=True
        )

        self.btn_review_ai_test = ctk.CTkButton(
            row2,
            text="⚡ Проверить AI",
            width=130,
            height=30,
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._test_review_ai,
        )
        self.btn_review_ai_test.pack(side="right", padx=(6, 4), pady=(14, 0))

        self.btn_review_ai_scan = ctk.CTkButton(
            row2,
            text="🔍 Скан g4f",
            width=110,
            height=30,
            fg_color="#6366f1",
            hover_color="#4f46e5",
            command=self._scan_g4f_models,
        )
        self.btn_review_ai_scan.pack(side="right", padx=(6, 0), pady=(14, 0))

        row3 = ctk.CTkFrame(top, fg_color="transparent")
        row3.pack(fill="x", padx=12, pady=(0, 8))
        self.entry_review_ai_key = self._make_labeled_entry(
            row3, "API Key (для официальных API — для Free g4f / Ollama оставьте пустым)", "sk-... / sk-ant-... или пусто для Free", expand=True
        )
        self.entry_review_ai_url = self._make_labeled_entry(
            row3, "API Base URL (автоподстановка для пресетов)", "https://api.openai.com/v1 или http://localhost:11434/v1", width=270
        )
        ctk.CTkButton(
            row3, text="📊 Excel", width=90, height=30, fg_color="#16a34a", hover_color="#15803d",
            command=self._export_reviews_excel,
        ).pack(side="right", padx=(6, 0), pady=(14, 0))
        ctk.CTkButton(
            row3, text="✈ В TG", width=85, height=30, fg_color="#0284c7", hover_color="#0369a1",
            command=self._send_reviews_tg,
        ).pack(side="right", padx=(6, 0), pady=(14, 0))

        g4f_ver = get_g4f_version()
        g4f_tag = f"g4f v{g4f_ver}" if g4f_ver else "g4f не установлен"
        self.lbl_review_ai_status = ctk.CTkLabel(
            top,
            text=f"💡 Поддерживаются бесплатные модели ({g4f_tag}), локальный Ollama и официальные API (OpenAI, Claude, Gemini, DeepSeek, Mistral, xAI, Custom).",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
        )
        self.lbl_review_ai_status.pack(anchor="w", padx=16, pady=(0, 8))

        # KPI & Pros/Cons Split
        self.lbl_review_kpi = ctk.CTkLabel(
            self.tab_reviews,
            text="Введите артикул и нажмите «Анализировать отзывы» (работает напрямую через CDN + feedbacks1/2 без прокси)",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#cbd5e1",
            anchor="w",
            justify="left",
            wraplength=1080,
        )
        self.lbl_review_kpi.pack(anchor="w", fill="x", padx=14, pady=(2, 4))

        split = ctk.CTkFrame(self.tab_reviews, fg_color="transparent", height=185)
        split.pack(fill="x", padx=10, pady=4)
        split.pack_propagate(False)

        pros_card = ctk.CTkFrame(split, fg_color="#052e16", corner_radius=8)
        pros_card.pack(side="left", fill="both", expand=True, padx=(0, 5))
        ctk.CTkLabel(
            pros_card, text="✅ Главные плюсы", font=ctk.CTkFont(size=13, weight="bold"), text_color="#4ade80"
        ).pack(anchor="w", padx=12, pady=(8, 4))
        self.txt_review_pros = ctk.CTkTextbox(pros_card, fg_color="#052e16", font=ctk.CTkFont(size=12))
        self.txt_review_pros.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        cons_card = ctk.CTkFrame(split, fg_color="#450a0a", corner_radius=8)
        cons_card.pack(side="right", fill="both", expand=True, padx=(5, 0))
        ctk.CTkLabel(
            cons_card, text="❌ Главные минусы", font=ctk.CTkFont(size=13, weight="bold"), text_color="#f87171"
        ).pack(anchor="w", padx=12, pady=(8, 4))
        self.txt_review_cons = ctk.CTkTextbox(cons_card, fg_color="#450a0a", font=ctk.CTkFont(size=12))
        self.txt_review_cons.pack(fill="both", expand=True, padx=8, pady=(0, 8))

        self.reviews_scroll = ctk.CTkScrollableFrame(self.tab_reviews, fg_color="#0f172a", corner_radius=8)
        self.reviews_scroll.pack(fill="both", expand=True, padx=10, pady=(4, 10))

    def _build_proxy_tab(self) -> None:
        frame = ctk.CTkFrame(self.tab_proxy, fg_color="#0f172a", corner_radius=8)
        frame.pack(fill="both", expand=True, padx=12, pady=12)

        ctk.CTkLabel(
            frame,
            text="Настройка прокси, региона (dest) и опциональной браузерной сессии:",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(anchor="w", padx=16, pady=(14, 4))

        ctk.CTkLabel(
            frame,
            text="Поддерживаются: Серверные IPv4/SOCKS5, AstroProxy, Asocks, MobileProxy.rent (4G/LTE модемы с ротацией) или прямой CDN-режим.",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
        ).pack(anchor="w", padx=16, pady=(0, 8))

        promo_frame = ctk.CTkFrame(frame, fg_color="#1e293b", corner_radius=8)
        promo_frame.pack(fill="x", padx=16, pady=(0, 10))
        ctk.CTkLabel(
            promo_frame,
            text="🌐 Нужен надёжный мобильный 4G прокси с ротацией IP без 498/429 банов?",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#f8fafc",
        ).pack(side="left", padx=12, pady=8)
        self._make_link_button(
            promo_frame,
            text="MobileProxy.rent ↗",
            url=MOBILEPROXY_REFERRAL_URL,
            width=155,
            height=28,
            fg_color="#e11d48",
            hover_color="#be123c",
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(side="right", padx=(6, 12), pady=8)
        self._make_link_button(
            promo_frame,
            text="🎁 Тест 3ч бесплатно",
            url=MOBILEPROXY_FREE_TRIAL_URL,
            width=150,
            height=28,
            fg_color="#0f766e",
            hover_color="#115e59",
            font=ctk.CTkFont(size=11, weight="bold"),
        ).pack(side="right", padx=(6, 0), pady=8)

        # Region dropdown
        reg_row = ctk.CTkFrame(frame, fg_color="transparent")
        reg_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(reg_row, text="Регион доставки (dest):", width=200, anchor="w").pack(side="left")
        self.opt_dest = ctk.CTkOptionMenu(reg_row, values=list(DEST_CODES.keys()), width=220)
        self.opt_dest.pack(side="left", padx=6)

        # Proxy URL
        prx_row = ctk.CTkFrame(frame, fg_color="transparent")
        prx_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(prx_row, text="HTTP / SOCKS5 прокси:", width=200, anchor="w").pack(side="left")
        self.entry_proxy = ctk.CTkEntry(prx_row, placeholder_text="http://user:pass@ip:port или socks5://...", width=420)
        self.entry_proxy.pack(side="left", padx=6)

        pool_row = ctk.CTkFrame(frame, fg_color="transparent")
        pool_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(
            pool_row,
            text="Пул прокси (ProxyPool,\nдо 6 форматов по строке):",
            width=200,
            anchor="nw",
            justify="left",
        ).pack(side="left", pady=(4, 0))
        self.txt_proxies = ctk.CTkTextbox(
            pool_row, height=72, width=420, font=ctk.CTkFont(family="Consolas", size=12)
        )
        self.txt_proxies.pack(side="left", padx=6)

        # Rotation URL / key
        rot_row = ctk.CTkFrame(frame, fg_color="transparent")
        rot_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(rot_row, text="URL или ключ MobileProxy:", width=200, anchor="w").pack(side="left")
        self.entry_proxy_rotate = ctk.CTkEntry(
            rot_row, placeholder_text="https://changeip.mobileproxy.space/?proxy_key=... или сам proxy_key", width=420
        )
        self.entry_proxy_rotate.pack(side="left", padx=6)

        # Cookies & x-wbaas-token
        ck_row = ctk.CTkFrame(frame, fg_color="transparent")
        ck_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(ck_row, text="Cookie строка (опц.):", width=200, anchor="w").pack(side="left")
        self.entry_cookies = ctk.CTkEntry(ck_row, placeholder_text="Для обхода WBAAS 498 на поиске / каталоге", width=420)
        self.entry_cookies.pack(side="left", padx=6)

        tok_row = ctk.CTkFrame(frame, fg_color="transparent")
        tok_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(tok_row, text="x-wbaas-token (опц.):", width=200, anchor="w").pack(side="left")
        self.entry_wbaas = ctk.CTkEntry(tok_row, placeholder_text="Токен из браузера (если требуется WBAAS)", width=420)
        self.entry_wbaas.pack(side="left", padx=6)

        ua_row = ctk.CTkFrame(frame, fg_color="transparent")
        ua_row.pack(fill="x", padx=16, pady=6)
        ctk.CTkLabel(ua_row, text="User-Agent (опц.):", width=200, anchor="w").pack(side="left")
        self.entry_ua = ctk.CTkEntry(
            ua_row, placeholder_text="Заполняется автоматически при захвате сессии браузера", width=420
        )
        self.entry_ua.pack(side="left", padx=6)

        btn_row = ctk.CTkFrame(frame, fg_color="transparent")
        btn_row.pack(fill="x", padx=16, pady=(16, 8))

        ctk.CTkButton(
            btn_row,
            text="🔌 Проверить CDN и поиск (Ping)",
            width=250,
            fg_color="#0284c7",
            hover_color="#0369a1",
            command=self._test_proxy_connectivity,
        ).pack(side="left")

        self.btn_capture_cookies = ctk.CTkButton(
            btn_row,
            text="🍪 Захватить Cookies / WBAAS (Chrome)",
            width=265,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            command=self._capture_cookies_browser,
        )
        self.btn_capture_cookies.pack(side="left", padx=(10, 0))

        ctk.CTkButton(
            btn_row,
            text="🧹 Очистить сессию",
            width=155,
            fg_color="#334155",
            hover_color="#475569",
            command=self._clear_session_credentials,
        ).pack(side="left", padx=(10, 0))

        status_row = ctk.CTkFrame(frame, fg_color="transparent")
        status_row.pack(fill="x", padx=16, pady=(2, 8))
        self.lbl_proxy_status = ctk.CTkLabel(
            status_row,
            text="",
            text_color="#cbd5e1",
            font=ctk.CTkFont(size=12),
            anchor="w",
            justify="left",
            wraplength=920,
        )
        self.lbl_proxy_status.pack(fill="x", anchor="w")

    def _build_tg_tab(self) -> None:
        frame = ctk.CTkFrame(self.tab_tg, fg_color="#0f172a", corner_radius=8)
        frame.pack(fill="both", expand=True, padx=12, pady=12)

        ctk.CTkLabel(
            frame,
            text="Уведомления в Telegram (поддержка отдельного SOCKS5/HTTP прокси для TG):",
            font=ctk.CTkFont(size=14, weight="bold"),
        ).pack(anchor="w", padx=16, pady=(14, 10))

        for label, attr, ph in [
            ("Bot Token:", "entry_tg_token", "123456789:AAF..."),
            ("Chat / Channel ID:", "entry_tg_chat", "@channel или -100..."),
            ("Telegram Proxy (опц.):", "entry_tg_proxy", "socks5://127.0.0.1:1080 (независим от WB прокси)"),
        ]:
            row = ctk.CTkFrame(frame, fg_color="transparent")
            row.pack(fill="x", padx=16, pady=6)
            ctk.CTkLabel(row, text=label, width=200, anchor="w").pack(side="left")
            entry = ctk.CTkEntry(row, placeholder_text=ph, width=420)
            entry.pack(side="left", padx=6)
            setattr(self, attr, entry)

        self.var_tg_notify = ctk.BooleanVar(value=False)
        ctk.CTkCheckBox(frame, text="Отправлять новые найденные товары в Telegram", variable=self.var_tg_notify).pack(
            anchor="w", padx=16, pady=10
        )

        btn_row = ctk.CTkFrame(frame, fg_color="transparent")
        btn_row.pack(fill="x", padx=16, pady=(2, 12))
        ctk.CTkButton(
            btn_row,
            text="✈ Отправить тестовое сообщение",
            width=240,
            fg_color="#0284c7",
            command=self._test_telegram,
        ).pack(side="left")
        self._make_link_button(
            btn_row,
            text="📢 Канал @avito_sdk_pro",
            url=TELEGRAM_CHANNEL_URL,
            width=190,
            fg_color="#1e293b",
            hover_color="#334155",
        ).pack(side="left", padx=10)

        bot_box = ctk.CTkFrame(frame, fg_color="#111c33", corner_radius=8)
        bot_box.pack(fill="x", padx=16, pady=(8, 12))
        ctk.CTkLabel(
            bot_box,
            text="🤖 Интерактивный Telegram-бот (WBTelegramBot Polling + живой прогресс-бар + Excel .xlsx в чат):",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#38bdf8",
        ).pack(anchor="w", padx=14, pady=(12, 4))
        ctk.CTkLabel(
            bot_box,
            text="Команды: /start, /search <запрос или URL>, /drops, /wallet <цена>, /rank <артикул> <запрос>, /reviews <артикул>, /workers, /limit, /proxy",
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
            wraplength=980,
            justify="left",
        ).pack(anchor="w", padx=14, pady=(0, 8))

        bot_ctrl = ctk.CTkFrame(bot_box, fg_color="transparent")
        bot_ctrl.pack(fill="x", padx=14, pady=(0, 12))
        self.btn_tg_bot = ctk.CTkButton(
            bot_ctrl,
            text="🤖 Запустить Telegram-бота",
            width=220,
            fg_color="#16a34a",
            hover_color="#15803d",
            font=ctk.CTkFont(size=12, weight="bold"),
            command=self._toggle_telegram_bot,
        )
        self.btn_tg_bot.pack(side="left")
        self.lbl_tg_bot_status = ctk.CTkLabel(
            bot_ctrl,
            text="● Остановлен",
            font=ctk.CTkFont(size=12, weight="bold"),
            text_color="#94a3b8",
        )
        self.lbl_tg_bot_status.pack(side="left", padx=14)

    def _build_logs_tab(self) -> None:
        self.txt_logs = ctk.CTkTextbox(self.tab_logs, font=ctk.CTkFont(family="Consolas", size=12), fg_color="#0f172a")
        self.txt_logs.pack(fill="both", expand=True, padx=10, pady=10)

    def _load_config_into_ui(self) -> None:
        cfg = self.config
        self.txt_targets.delete("1.0", "end")
        self.txt_targets.insert("1.0", "\n".join(cfg.targets))
        self.entry_min_price.insert(0, cfg.min_price)
        self.entry_max_price.insert(0, cfg.max_price)
        self.entry_min_discount.insert(0, cfg.min_discount)
        self.entry_min_rating.insert(0, cfg.min_rating)
        self.entry_white.insert(0, cfg.white_keywords)
        self.entry_black.insert(0, cfg.black_keywords)
        self.entry_pages.insert(0, str(cfg.max_pages))
        self.entry_limit.insert(0, str(cfg.limit))
        self.entry_interval.insert(0, str(cfg.interval_sec))
        self.var_feedbacks.set(cfg.with_feedbacks)
        self.var_cdn.set(cfg.enrich_cdn)
        self.var_continuous.set(cfg.continuous_monitor)

        if cfg.dest_name in DEST_CODES:
            self.opt_dest.set(cfg.dest_name)
        self.entry_proxy.insert(0, cfg.proxy_string)
        self.txt_proxies.delete("1.0", "end")
        if cfg.proxies_text:
            self.txt_proxies.insert("1.0", cfg.proxies_text)
        self.entry_proxy_rotate.insert(0, cfg.proxy_change_url)
        self.entry_cookies.insert(0, cfg.cookies)
        self.entry_wbaas.insert(0, cfg.wbaas_token)
        self.entry_ua.insert(0, cfg.user_agent)
        self.entry_tg_token.insert(0, cfg.tg_token)
        self.entry_tg_chat.insert(0, cfg.tg_chat_id)
        self.entry_tg_proxy.insert(0, cfg.tg_proxy)
        self.var_tg_notify.set(cfg.tg_notify)

        self.txt_rank_pairs.delete("1.0", "end")
        self.txt_rank_pairs.insert("1.0", "\n".join(cfg.rank_pairs))
        self.entry_rank_pages.insert(0, str(cfg.rank_pages))
        if cfg.rank_sort in ("popular", "pricedown", "priceup", "rate", "newly"):
            self.opt_rank_sort.set(cfg.rank_sort)
        self.entry_review_target.insert(0, cfg.review_target)
        self.var_review_color.set(cfg.review_only_color)
        mode_label = self._ai_mode_by_code.get(cfg.review_ai_mode, "Авто (Ключ → Free → Оффлайн)")
        self.opt_review_ai_mode.set(mode_label)
        legacy_provider_aliases = {
            "OpenAI (Paid)": "OpenAI (Official API)",
            "DeepSeek (Paid)": "DeepSeek (Official API)",
            "Groq (Free/Paid)": "Groq (Free Tier + Official)",
            "Google Gemini": "Google Gemini (Official API)",
            "g4f: Cerebras": "Auto Free Pool (g4f)",
        }
        prov_val = legacy_provider_aliases.get(cfg.review_ai_provider, cfg.review_ai_provider)
        if prov_val in self._ai_provider_map:
            self.opt_review_ai_provider.set(prov_val)
        self.entry_review_ai_model.insert(0, cfg.review_ai_model)
        self.entry_review_ai_key.insert(0, cfg.review_ai_key)
        self.entry_review_ai_url.insert(0, cfg.review_ai_url)

    def _save_ui_to_config(self) -> WBGUIConfig:
        cfg = self.config
        raw_targets = self.txt_targets.get("1.0", "end").splitlines()
        cfg.targets = [line.strip() for line in raw_targets if line.strip()]
        cfg.min_price = self.entry_min_price.get().strip()
        cfg.max_price = self.entry_max_price.get().strip()
        cfg.min_discount = self.entry_min_discount.get().strip()
        cfg.min_rating = self.entry_min_rating.get().strip()
        cfg.white_keywords = self.entry_white.get().strip()
        cfg.black_keywords = self.entry_black.get().strip()
        cfg.max_pages = _parse_int(self.entry_pages.get(), 3, minimum=1)
        cfg.limit = _parse_int(self.entry_limit.get(), 100, minimum=1)
        cfg.interval_sec = _parse_int(self.entry_interval.get(), 60, minimum=5)
        cfg.with_feedbacks = bool(self.var_feedbacks.get())
        cfg.enrich_cdn = bool(self.var_cdn.get())
        cfg.continuous_monitor = bool(self.var_continuous.get())
        cfg.dest_name = self.opt_dest.get()
        cfg.proxy_string = self.entry_proxy.get().strip()
        cfg.proxies_text = self.txt_proxies.get("1.0", "end").strip()
        cfg.proxy_change_url = self.entry_proxy_rotate.get().strip()
        cfg.cookies = self.entry_cookies.get().strip()
        cfg.wbaas_token = self.entry_wbaas.get().strip()
        cfg.user_agent = self.entry_ua.get().strip()
        cfg.tg_token = self.entry_tg_token.get().strip()
        cfg.tg_chat_id = self.entry_tg_chat.get().strip()
        cfg.tg_proxy = self.entry_tg_proxy.get().strip()
        cfg.tg_notify = bool(self.var_tg_notify.get())
        raw_ranks = self.txt_rank_pairs.get("1.0", "end").splitlines()
        cfg.rank_pairs = [line.strip() for line in raw_ranks if line.strip()]
        cfg.rank_pages = _parse_int(self.entry_rank_pages.get(), 3, minimum=1)
        cfg.rank_sort = self.opt_rank_sort.get()
        cfg.review_target = self.entry_review_target.get().strip()
        cfg.review_only_color = bool(self.var_review_color.get())
        cfg.review_ai_mode = self._ai_mode_labels.get(self.opt_review_ai_mode.get(), "auto")
        cfg.review_ai_provider = self.opt_review_ai_provider.get()
        cfg.review_ai_model = self.entry_review_ai_model.get().strip()
        cfg.review_ai_key = self.entry_review_ai_key.get().strip()
        cfg.review_ai_url = self.entry_review_ai_url.get().strip()
        cfg.save()
        return cfg

    def _log(self, text: str) -> None:
        ts = datetime.now().strftime("%H:%M:%S")
        self.log_queue.put(f"[{ts}] {text}")

    def _start_pollers(self) -> None:
        self._poll_queues()

    def _poll_queues(self) -> None:
        # 1. Flush logs
        while not self.log_queue.empty():
            line = self.log_queue.get_nowait()
            self.txt_logs.insert("end", line + "\n")
            self.txt_logs.see("end")

        # 2. Flush status pill updates
        while not self.status_queue.empty():
            txt, fg, bg = self.status_queue.get_nowait()
            self.status_pill.configure(text=txt, text_color=fg, fg_color=bg)

        # 3. Flush new product cards
        added = 0
        while not self.item_queue.empty() and added < 20:
            item = self.item_queue.get_nowait()
            self._render_product_card(item)
            added += 1

        self._update_stats_strip()
        self.root.after(150, self._poll_queues)

    def _update_stats_strip(self) -> None:
        self.lbl_stats_found.configure(text=f"📦 Найдено товаров: {self.stats_found}")
        self.lbl_stats_discounts.configure(text=f"📉 Со скидкой / падением: {self.stats_discounts}")
        self.lbl_stats_checks.configure(text=f"⏱️ Запусков: {self.stats_checks}")
        self.lbl_stats_tg.configure(text=f"✈️ Отправлено в TG: {self.stats_tg}")

    def _render_product_card(self, product: WBProduct) -> None:
        if self.lbl_empty_feed.winfo_exists():
            self.lbl_empty_feed.destroy()

        card = ctk.CTkFrame(self.feed_scroll, fg_color="#1e293b", corner_radius=8)
        card.pack(fill="x", padx=6, pady=5)

        top = ctk.CTkFrame(card, fg_color="transparent")
        top.pack(fill="x", padx=12, pady=(8, 4))

        price_str = f"{product.price:,.0f} ₽" if product.price > 0 else "CDN Карточка"
        if product.wallet_price:
            price_str += f" (💳 {product.wallet_price:,.0f} ₽)"
        if product.discount > 0:
            price_str += f" (-{product.discount}%)"
        if product.price_drop:
            price_str += f" (📉 -{product.price_drop:,.0f} ₽)"

        ctk.CTkLabel(
            top,
            text=product.name or f"Товар {product.id}",
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#f8fafc",
            anchor="w",
        ).pack(side="left", fill="x", expand=True)

        ctk.CTkLabel(
            top,
            text=price_str,
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color="#a78bfa",
        ).pack(side="right", padx=6)

        meta = ctk.CTkFrame(card, fg_color="transparent")
        meta.pack(fill="x", padx=12, pady=(0, 8))

        shard_note = f"feedbacks{product.feedback_shard}" if product.feedback_shard else "feedbacks"
        info_text = (
            f"🆔 nm={product.id} | root={product.root} ({shard_note}) | "
            f"🏷 {product.brand or '—'} | ⭐ {product.valuation or product.rating or '—'} "
            f"({product.feedback_count} отз.) | Фото: {len(product.image_links)} .webp"
        )
        ctk.CTkLabel(
            meta,
            text=info_text,
            font=ctk.CTkFont(size=11),
            text_color="#94a3b8",
        ).pack(side="left")

        if product.card_json_url:
            ctk.CTkButton(
                meta,
                text="CDN JSON",
                width=85,
                height=24,
                fg_color="#334155",
                hover_color="#475569",
                font=ctk.CTkFont(size=11),
                command=lambda u=product.card_json_url: webbrowser.open(u),
            ).pack(side="right", padx=4)

        ctk.CTkButton(
            meta,
            text="Открыть на WB ↗",
            width=125,
            height=24,
            fg_color="#7c3aed",
            hover_color="#6d28d9",
            font=ctk.CTkFont(size=11, weight="bold"),
            command=lambda u=product.url: webbrowser.open(u),
        ).pack(side="right", padx=4)

    def _start_scrape(self) -> None:
        if self.is_running:
            return
        cfg = self._save_ui_to_config()
        if not cfg.targets:
            self._log("[!] Укажите хотя бы одну ссылку, артикул (nm_id) или запрос.")
            return

        self.is_running = True
        self.stop_event.clear()
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.status_queue.put(("● РАБОТАЕТ", "#38bdf8", "#0c4a6e"))

        self.worker_thread = threading.Thread(target=self._worker_loop, args=(cfg,), daemon=True)
        self.worker_thread.start()

    def _stop_scrape(self) -> None:
        self.stop_event.set()
        self._log("Остановка запрошена пользователем...")
        self.status_queue.put(("● ОСТАНОВКА...", "#f59e0b", "#451a03"))

    def _worker_loop(self, cfg: WBGUIConfig) -> None:
        try:
            with self._build_client_from_cfg(cfg) as client:
                try:
                    routes = client.sync_upstreams()
                    self._log(f"Синхронизировано {routes} живых CDN-баскетов с cdn.wbbasket.ru")
                except Exception as exc:
                    self._log(f"Используется встроенная таблица basket-01..65 ({exc})")

                notifier = (
                    TelegramNotifier(cfg.tg_token, cfg.tg_chat_id, proxy=cfg.tg_proxy or None)
                    if (cfg.tg_notify and cfg.tg_token and cfg.tg_chat_id)
                    else None
                )

                while not self.stop_event.is_set():
                    self.stats_checks += 1
                    self._log(f"Запуск #{self.stats_checks}: обработка {len(cfg.targets)} целей...")
                    has_proxy = bool(
                        cfg.proxy_string.strip() or cfg.proxies_text.strip() or cfg.proxy_change_url.strip()
                    )
                    try:
                        min_p = int(cfg.min_price) if cfg.min_price.isdigit() else 0
                        max_p = int(cfg.max_price) if cfg.max_price.isdigit() else 999_999_999
                        min_d = int(cfg.min_discount) if cfg.min_discount.isdigit() else 0
                        try:
                            min_r = float(cfg.min_rating.replace(",", ".")) if cfg.min_rating else 0.0
                        except ValueError:
                            min_r = 0.0

                        whites = [x.strip() for x in cfg.white_keywords.split(",") if x.strip()]
                        blacks = [x.strip() for x in cfg.black_keywords.split(",") if x.strip()]

                        total_filtered = 0
                        new_count = 0
                        total_targets = len(cfg.targets)
                        for idx, tgt in enumerate(cfg.targets, start=1):
                            if self.stop_event.is_set():
                                break
                            raw = client.scrape_targets(
                                [tgt],
                                max_pages=cfg.max_pages,
                                limit_per_target=cfg.limit,
                                enrich_cdn=cfg.enrich_cdn,
                                with_feedbacks=cfg.with_feedbacks,
                            )
                            filtered = filter_products(
                                raw,
                                min_price=min_p,
                                max_price=max_p,
                                min_discount=min_d,
                                min_rating=min_r,
                                white_keywords=whites,
                                black_keywords=blacks,
                            )
                            total_filtered += len(filtered)
                            for item in filtered:
                                if item.id not in self.seen_ids:
                                    self.seen_ids.add(item.id)
                                    self.discovered_items.append(item)
                                    self.stats_found += 1
                                    if item.discount > 0 or item.price_drop:
                                        self.stats_discounts += 1
                                    self.item_queue.put(item)
                                    new_count += 1
                                    if notifier and notifier.send_product(item):
                                        self.stats_tg += 1
                            pause = compute_gui_url_pause(idx, total_targets=total_targets, has_proxy=has_proxy)
                            if pause > 0:
                                self.stop_event.wait(pause)

                        self._log(f"Цикл завершён: получено {total_filtered}, новых в ленте: {new_count}.")
                    except (WBAntiBotError, WBRateLimitError) as exc:
                        self._log(f"[WBAAS/Limit Protection] {exc}")
                        cooldown = 12.0 if has_proxy else 45.0
                        if cfg.continuous_monitor:
                            self._log(f"Пауза охлаждения {int(cooldown)} сек...")
                            self.stop_event.wait(cooldown)
                    except Exception as exc:
                        self._log(f"[Ошибка цикла] {exc}")

                    if not cfg.continuous_monitor:
                        break
                    min_wait = 5 if has_proxy else 15
                    self.stop_event.wait(max(min_wait, cfg.interval_sec))
        finally:
            self.is_running = False
            self.root.after(0, lambda: self.btn_start.configure(state="normal"))
            self.root.after(0, lambda: self.btn_stop.configure(state="disabled"))
            self.status_queue.put(("● ГОТОВ К РАБОТЕ", "#22c55e", "#064e3b"))

    def _build_client_from_cfg(self, cfg: WBGUIConfig) -> WBClient:
        ctx = resolve_gui_proxy_context(cfg.proxy_string, cfg.proxies_text, cfg.proxy_change_url)
        bundle_cookies, bundle_ua, bundle_fp, bundle_wbaas = load_own_cookies_bundle(
            _get_base_dir() / "storage" / "own_cookies.json"
        )
        manual_cookies = cfg.cookies.strip()
        manual_wbaas = cfg.wbaas_token.strip()
        manual_ua = cfg.user_agent.strip()

        cookies_arg: Any = manual_cookies or bundle_cookies or None
        wbaas_arg = manual_wbaas or (None if manual_cookies else bundle_wbaas)
        ua_arg = manual_ua or (None if manual_cookies else bundle_ua)
        fp_arg = None if (manual_cookies or manual_ua) else bundle_fp

        return WBClient(
            dest=DEST_CODES.get(cfg.dest_name, DEFAULT_DEST),
            proxy=ctx["proxy"],
            proxies=ctx["proxies"] or None,
            proxy_change_url=ctx["proxy_change_url"],
            cookies=cookies_arg,
            wbaas_token=wbaas_arg,
            user_agent=ua_arg,
            fingerprint=fp_arg,
            tracker_db=str(_get_base_dir() / "storage" / "wb_prices.db"),
        )

    def _render_rank_status(
        self,
        title: str,
        hint: str = "",
        detail: str = "",
        *,
        color: str = "#cbd5e1",
        bg: str = "#1e293b",
    ) -> None:
        for child in self.rank_scroll.winfo_children():
            child.destroy()
        card = ctk.CTkFrame(self.rank_scroll, fg_color=bg, corner_radius=8)
        card.pack(fill="x", padx=8, pady=10)
        ctk.CTkLabel(
            card,
            text=title,
            font=ctk.CTkFont(size=13, weight="bold"),
            text_color=color,
            anchor="w",
            justify="left",
            wraplength=680,
        ).pack(fill="x", padx=14, pady=(12, 4))
        if hint:
            ctk.CTkLabel(
                card,
                text=hint,
                font=ctk.CTkFont(size=12),
                text_color="#e2e8f0",
                anchor="w",
                justify="left",
                wraplength=680,
            ).pack(fill="x", padx=14, pady=(0, 6))
        if detail:
            ctk.CTkLabel(
                card,
                text=detail[:420],
                font=ctk.CTkFont(family="Consolas", size=11),
                text_color="#94a3b8",
                anchor="w",
                justify="left",
                wraplength=680,
            ).pack(fill="x", padx=14, pady=(0, 12))

    def _run_rank_check(self) -> None:
        cfg = self._save_ui_to_config()
        pairs: List[Tuple[str, str]] = []
        for line in cfg.rank_pairs:
            parsed = _split_rank_pair_line(line)
            if parsed is not None:
                pairs.append(parsed)
        if not pairs:
            msg = "Укажите пары вида `141217830 : кроссовки sb dunk` (или URL : запрос)."
            self._log(f"[!] {msg}")
            self._render_rank_status(
                "⚠️ Нет корректных пар артикул : запрос",
                msg,
                color="#f59e0b",
            )
            return

        self.btn_rank_check.configure(state="disabled")
        sort_mode = self.opt_rank_sort.get()
        self._render_rank_status(
            "⏳ Поиск позиций Wildberries...",
            f"Пар в очереди: {len(pairs)} • глубина: {cfg.rank_pages} стр. • сорт: {sort_mode}",
            color="#facc15",
        )
        self._log(f"[Rank] Старт проверки {len(pairs)} пар (глубина {cfg.rank_pages} стр., sort={sort_mode})...")

        def worker() -> None:
            has_proxy = bool(cfg.proxy_string.strip() or cfg.proxies_text.strip() or cfg.proxy_change_url.strip())
            try:
                with self._build_client_from_cfg(cfg) as c:
                    tracker = WBRankTracker(c, db_path=str(_get_base_dir() / "storage" / "wb_prices.db"))
                    res = tracker.check_batch(pairs, max_pages=cfg.rank_pages, sort=sort_mode)
                self.rank_results = res
                self._log(f"[Rank] Завершено: обработано {len(res)} пар.")
                self.root.after(0, lambda data=res: self._render_rank_results(data))
            except WBAntiBotError as exc:
                err_txt = str(exc)
                self._log(f"[Rank WBAAS 498/403] {err_txt}")
                hint = (
                    "Поиск WB требует подтверждённой сессии WBAAS или RU-IP.\n"
                    "Откройте вкладку «Прокси и Сессия» → нажмите «🍪 Захватить Cookies / WBAAS (Chrome)» "
                    "(или подключите RU 4G прокси / MobileProxy) и повторите проверку."
                )
                self.root.after(
                    0,
                    lambda msg=err_txt, h=hint: self._render_rank_status(
                        "❌ WBAAS 498/403 — поиск WB временно заблокирован",
                        h,
                        detail=msg,
                        color="#ef4444",
                        bg="#2a1215",
                    ),
                )
            except WBRateLimitError as exc:
                err_txt = str(exc)
                self._log(f"[Rank HTTP 429] {err_txt}")
                self.root.after(
                    0,
                    lambda msg=err_txt: self._render_rank_status(
                        "⚠️ HTTP 429 — слишком частые запросы поиска WB",
                        "Уменьшите глубину страниц, включите ProxyPool или смените IP в MobileProxy.",
                        detail=msg,
                        color="#f59e0b",
                        bg="#2b2111",
                    ),
                )
            except Exception as exc:
                err_txt = str(exc)
                self._log(f"[Ошибка Rank] {err_txt}")
                hint = (
                    "Проверьте прокси/сеть во вкладке «Прокси и Сессия» и повторите попытку."
                    if has_proxy
                    else "Проверьте подключение к сети или настройте RU прокси / Browser Cookies во вкладке «Прокси и Сессия»."
                )
                self.root.after(
                    0,
                    lambda msg=err_txt, h=hint: self._render_rank_status(
                        "❌ Не удалось получить позиции WB",
                        h,
                        detail=msg,
                        color="#ef4444",
                        bg="#2a1215",
                    ),
                )
            finally:
                self.root.after(0, lambda: self.btn_rank_check.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _render_rank_results(self, results: List[RankResult]) -> None:
        for child in self.rank_scroll.winfo_children():
            child.destroy()
        if not results:
            ctk.CTkLabel(self.rank_scroll, text="Совпадений не найдено.", text_color="#94a3b8").pack(pady=30)
            return

        for r in results:
            card = ctk.CTkFrame(self.rank_scroll, fg_color="#1e293b", corner_radius=8)
            card.pack(fill="x", padx=6, pady=4)
            pos_str = f"#{r.position} (стр. {r.page}, слот {r.page_position})" if r.position else f"Не найден (проверено {r.total_scanned})"
            delta_str = ""
            pos_color = "#a78bfa" if r.position else "#ef4444"
            if r.rank_delta is not None:
                if r.rank_delta > 0:
                    delta_str = f"  ▲ +{r.rank_delta}"
                elif r.rank_delta < 0:
                    delta_str = f"  ▼ {r.rank_delta}"
                else:
                    delta_str = "  = 0"

            ctk.CTkLabel(
                card,
                text=f"🔎 «{r.query}» • nm={r.nm_id}",
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color="#f8fafc",
            ).pack(side="left", padx=12, pady=8)

            ctk.CTkLabel(
                card,
                text=f"{pos_str}{delta_str}",
                font=ctk.CTkFont(size=12, weight="bold"),
                text_color=pos_color,
            ).pack(side="right", padx=12, pady=8)

    def _export_rank_excel(self) -> None:
        if not self.rank_results:
            self._log("Нет результатов позиций для экспорта.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")])
        if path:
            rank_results_to_excel(self.rank_results, path)
            self._log(f"Позиции экспортированы в Excel: {path}")

    def _on_ai_mode_selected(self, label: str) -> None:
        code = self._ai_mode_labels.get(label, "auto")
        cur_slug = self._ai_provider_map.get(self.opt_review_ai_provider.get(), "")
        if code == "local":
            self.opt_review_ai_provider.set("Ollama (Local Free)")
            self._on_ai_provider_selected("Ollama (Local Free)")
        elif code == "free" and cur_slug in ("openai", "anthropic", "deepseek", "mistral", "xai", "proxyapi", "custom"):
            self.opt_review_ai_provider.set("Auto Free Pool (g4f)")

    def _on_ai_provider_selected(self, label: str) -> None:
        slug = self._ai_provider_map.get(label, "")
        preset = AI_PROVIDER_PRESETS.get(slug)
        self.entry_review_ai_url.delete(0, "end")
        if preset:
            self.entry_review_ai_url.insert(0, str(preset["base_url"]))
            if not self.entry_review_ai_model.get().strip():
                self.entry_review_ai_model.configure(placeholder_text=f"по умолч.: {preset['default_model']}")
        else:
            self.entry_review_ai_model.configure(placeholder_text="авто по g4f-провайдеру")

    def _scan_g4f_models(self) -> None:
        self.btn_review_ai_scan.configure(state="disabled")
        self.btn_review_ai_test.configure(state="disabled")
        ver = get_g4f_version()
        self.lbl_review_ai_status.configure(
            text=f"⏳ Сканирование живых g4f моделей (g4f v{ver or '-'})...", text_color="#facc15"
        )

        def worker() -> None:
            results = quick_scan_ai_providers(timeout=12.0)
            working = [r for r in results if r.success]
            for r in results:
                tag = "LIVE" if r.success else "DEAD"
                detail = r.response_text[:40] if r.success else f"{r.error_type}"
                self._log(f"[AI Скан] {tag} {r.provider} ({r.tier}/{r.model or 'auto'}) {r.latency_seconds}s: {detail}")

            def _apply() -> None:
                if working:
                    best = next((r for r in working if r.backend == "g4f"), working[0])
                    if best.backend == "g4f":
                        label = f"g4f: {best.provider}"
                        if label not in self._ai_provider_map:
                            self._ai_provider_map[label] = best.provider
                            self.opt_review_ai_provider.configure(values=list(self._ai_provider_map.keys()))
                        self.opt_review_ai_provider.set(label)
                        self.entry_review_ai_url.delete(0, "end")
                        if best.model and best.model != "(default)":
                            self.entry_review_ai_model.delete(0, "end")
                            self.entry_review_ai_model.insert(0, best.model)
                    summary_txt = ", ".join(f"{r.provider}/{r.model or 'auto'} ({r.latency_seconds}s)" for r in working[:3])
                    self.lbl_review_ai_status.configure(
                        text=f"✅ Живые ({len(working)}/{len(results)}, g4f v{ver or '-'}): {summary_txt}",
                        text_color="#4ade80",
                    )
                else:
                    self.lbl_review_ai_status.configure(
                        text=f"❌ Не найдено рабочих бесплатных моделей g4f (g4f v{ver or '-'}). Укажите официальный API ключ или Ollama.",
                        text_color="#f87171",
                    )
                self.btn_review_ai_scan.configure(state="normal")
                self.btn_review_ai_test.configure(state="normal")

            self.root.after(0, _apply)

        threading.Thread(target=worker, daemon=True).start()

    def _test_review_ai(self) -> None:
        cfg = self._save_ui_to_config()
        provider_id = self._ai_provider_map.get(cfg.review_ai_provider, cfg.review_ai_provider)
        self.btn_review_ai_test.configure(state="disabled")
        self.lbl_review_ai_status.configure(text="⏳ Проверка AI-провайдера...", text_color="#facc15")

        def worker() -> None:
            res = test_ai_provider(
                provider_id,
                mode=cfg.review_ai_mode,
                model=cfg.review_ai_model or None,
                api_key=cfg.review_ai_key or None,
                base_url=cfg.review_ai_url or None,
                timeout=12.0,
            )
            if res.success:
                msg = f"✅ {res.provider} ({res.tier}/{res.model or 'default'}) • {res.latency_seconds}s: {res.response_text[:70]}"
                color = "#4ade80"
            else:
                hint = f" — {res.hint}" if res.hint else ""
                msg = f"❌ {res.provider} [{res.error_type}]: {res.error_message[:75]}{hint}"
                color = "#f87171"
            self.root.after(0, lambda: self.lbl_review_ai_status.configure(text=msg, text_color=color))
            self.root.after(0, lambda: self.btn_review_ai_test.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _run_review_analysis(self) -> None:
        cfg = self._save_ui_to_config()
        if not cfg.review_target:
            self._log("[!] Введите артикул или ссылку во вкладке «Умные отзывы».")
            return

        provider_id = self._ai_provider_map.get(cfg.review_ai_provider, cfg.review_ai_provider)
        base_url_arg = cfg.review_ai_url.strip() or None

        self.btn_review_run.configure(state="disabled")
        self.lbl_review_kpi.configure(text="⏳ Загрузка карточки с CDN и отзывов с feedbacks1/2...")

        def worker() -> None:
            try:
                with self._build_client_from_cfg(cfg) as c:
                    summary = c.analyze_reviews(
                        cfg.review_target,
                        only_this_color=cfg.review_only_color,
                        limit=120,
                        ai_key=cfg.review_ai_key or None,
                        ai_base_url=base_url_arg,
                        ai_model=cfg.review_ai_model or None,
                        ai_mode=cfg.review_ai_mode,
                        ai_provider=provider_id,
                    )
                self.root.after(0, lambda: self._render_review_summary(summary))
            except Exception as exc:
                err_txt = str(exc)
                self._log(f"[Ошибка Smart Review] {err_txt}")
                self.root.after(0, lambda msg=err_txt: self.lbl_review_kpi.configure(text=f"❌ Ошибка: {msg}"))
            finally:
                self.root.after(0, lambda: self.btn_review_run.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _render_review_summary(self, s: ReviewSummary) -> None:
        self.last_review_summary = s
        fit_str = ", ".join(f"{k}: {v}" for k, v in s.size_fit.items()) if s.size_fit else "н/д"
        scope = "цвет nm_id" if s.filtered_by_nm else "вся карточка root_id"
        self.lbl_review_kpi.configure(
            text=(
                f"🛍 {s.product_name[:55]} | ⭐ {s.avg_rating} | Отзывов: {s.total_analyzed}/{s.total_available} "
                f"| Шард: feedbacks{s.shard} ({scope}) | Размер: {fit_str} | [{s.summary_mode}]"
            )
        )
        self.txt_review_pros.delete("1.0", "end")
        self.txt_review_pros.insert("1.0", "\n".join(f"• {x}" for x in s.top_pros) or "Нет выделенных плюсов")

        self.txt_review_cons.delete("1.0", "end")
        self.txt_review_cons.insert("1.0", "\n".join(f"• {x}" for x in s.top_cons) or "Существенных минусов не найдено")

        for child in self.reviews_scroll.winfo_children():
            child.destroy()
        for rev in s.reviews[:40]:
            box = ctk.CTkFrame(self.reviews_scroll, fg_color="#1e293b", corner_radius=6)
            box.pack(fill="x", padx=6, pady=4)
            parts = []
            if rev.pros:
                parts.append(f"+ {rev.pros}")
            if rev.cons:
                parts.append(f"- {rev.cons}")
            if rev.text:
                parts.append(rev.text)
            if rev.answer_text:
                parts.append(f"Ответ продавца: {rev.answer_text}")
            meta = f"[{rev.rating}★]" + (f" {rev.author}" if rev.author else "")
            if rev.photos:
                meta += f" 📷{len(rev.photos)}"
            if rev.has_answer:
                meta += " 💬Ответ"
            body = " | ".join(parts)
            ctk.CTkLabel(
                box,
                text=f"{meta}: {body[:320]}",
                anchor="w",
                justify="left",
                wraplength=980,
                font=ctk.CTkFont(size=12),
                text_color="#e2e8f0",
            ).pack(fill="x", padx=10, pady=6)

    def _test_proxy_connectivity(self) -> None:
        cfg = self._save_ui_to_config()
        try:
            ctx = resolve_gui_proxy_context(cfg.proxy_string, cfg.proxies_text, cfg.proxy_change_url)
        except ValueError as exc:
            msg, color = classify_proxy_error(error=str(exc))
            self.lbl_proxy_status.configure(text=msg, text_color=color)
            self._log(f"[Proxy] {msg}")
            return

        has_proxy = bool(ctx["has_proxy"])
        has_wbaas = bool(cfg.cookies.strip() or cfg.wbaas_token.strip())
        self.lbl_proxy_status.configure(text="⏳ Проверка CDN и Поиска...", text_color="#facc15")

        def run_check() -> None:
            try:
                with self._build_client_from_cfg(cfg) as c:
                    res = c.ping(probe_search=True)
                    wallet_info = ""
                    if res.get("ok"):
                        try:
                            w = c.wallet.fetch_settings()
                            wallet_info = f" • Кошелёк {w.wallet_discount_pct}%/{w.club_discount_pct}%"
                        except Exception:
                            wallet_info = ""
                if res.get("ok"):
                    pool_info = (
                        f" | пул {res['pool_healthy']}/{res['pool_total']}"
                        if res.get("pool_total")
                        else ""
                    )
                    imp_info = res.get("impersonate") or res.get("tls", "http")
                    if res.get("search_ok"):
                        msg = f"✅ CDN + Поиск OK • {res['latency_ms']} мс ({imp_info}{pool_info}){wallet_info}"
                        color = "#22c55e"
                    else:
                        s_code = int(res.get("search_status_code") or 0)
                        if res.get("search_blocked") or s_code in (403, 439, 498):
                            if res.get("has_wbaas_token") and not has_proxy:
                                msg = (
                                    f"✅ CDN OK ({res['latency_ms']} мс, {imp_info}){wallet_info} • "
                                    f"⚠ Поиск/Rank: WBAAS {s_code or 498} отклонил токен (TLS ≠ Chrome 158; для Поиска нужен RU 4G прокси)"
                                )
                            elif res.get("has_wbaas_token") and has_proxy:
                                msg = (
                                    f"✅ CDN OK ({res['latency_ms']} мс){wallet_info} • "
                                    f"⚠ Поиск/Rank: WBAAS {s_code or 498} через прокси (нажмите «🧹 Очистить сессию» или смените IP)"
                                )
                            else:
                                msg = (
                                    f"✅ CDN OK ({res['latency_ms']} мс, {imp_info}){wallet_info} • "
                                    f"⚠ Поиск/Rank: WBAAS {s_code or 498} (захватите Cookies или RU прокси)"
                                )
                            color = "#f59e0b"
                        else:
                            msg = (
                                f"✅ CDN OK ({res['latency_ms']} мс){wallet_info} • "
                                f"⚠ Поиск HTTP {s_code}"
                            )
                            color = "#f59e0b"
                else:
                    msg, color = classify_proxy_error(
                        status_code=int(res.get("status_code") or 0),
                        blocked=bool(res.get("blocked")),
                        error=res.get("error"),
                        has_proxy=has_proxy,
                        has_wbaas=has_wbaas,
                    )
                    if res.get("tls"):
                        msg = f"{msg} • {res['tls']}"
                self._log(
                    f"[Ping] CDN={res.get('status_code')} ({res.get('latency_ms')}ms) | "
                    f"Search={res.get('search_status_code')} | imp={res.get('impersonate')} | "
                    f"wbaas={'yes' if res.get('has_wbaas_token') else 'no'} -> {msg}"
                )
            except Exception as exc:
                msg, color = classify_proxy_error(error=str(exc), has_proxy=has_proxy, has_wbaas=has_wbaas)
                self._log(f"[Ping Error] {exc}")
            self.root.after(0, lambda m=msg, clr=color: self.lbl_proxy_status.configure(text=m, text_color=clr))

        threading.Thread(target=run_check, daemon=True).start()

    def _capture_cookies_browser(self) -> None:
        cfg = self._save_ui_to_config()
        try:
            ctx = resolve_gui_proxy_context(cfg.proxy_string, cfg.proxies_text, cfg.proxy_change_url)
        except ValueError as exc:
            msg, color = classify_proxy_error(error=str(exc))
            self.lbl_proxy_status.configure(text=msg, text_color=color)
            return

        proxy_val = ctx["proxy"] or (ctx["proxies"][0] if ctx["proxies"] else None)
        if not is_session_capture_available():
            msg = "❌ Установите [browser] extra (`uv sync --extra browser`) или Chrome/Edge"
            self.lbl_proxy_status.configure(text=msg, text_color="#ef4444")
            self._log(f"[Browser Session] {msg}")
            return

        self.btn_capture_cookies.configure(state="disabled")
        self.lbl_proxy_status.configure(
            text="⏳ Открывается браузер (пройдите проверку WB, если появится)...",
            text_color="#facc15",
        )
        self._log("[Browser Session] Запуск Chrome/Edge для захвата cookies и x_wbaas_token...")

        def worker() -> None:
            try:
                sess = harvest_wb_session(
                    headless=False,
                    proxy=proxy_val,
                    wait_seconds=90,
                )
                cookie_str = str(sess.get("cookies") or "")
                wbaas_tok = str(sess.get("wbaas_token") or "")
                token_ip = str(sess.get("token_ip") or "")
                ua_str = str(sess.get("user_agent") or "")
                imp_str = str(sess.get("impersonate") or "")
                count = int(sess.get("count") or 0)
                backend = str(sess.get("backend") or "browser")
                if not cookie_str:
                    raise RuntimeError("Браузер закрылся или не передал cookies Wildberries.")

                save_path = _get_base_dir() / "storage" / "own_cookies.json"
                save_own_cookies_bundle(
                    save_path,
                    cookies=cookie_str,
                    wbaas_token=wbaas_tok or None,
                    user_agent=ua_str or None,
                    fingerprint={"impersonate": imp_str} if imp_str else None,
                )

                def _apply() -> None:
                    self.entry_cookies.delete(0, "end")
                    self.entry_cookies.insert(0, cookie_str)
                    self.entry_wbaas.delete(0, "end")
                    if wbaas_tok:
                        self.entry_wbaas.insert(0, wbaas_tok)
                    self.entry_ua.delete(0, "end")
                    if ua_str:
                        self.entry_ua.insert(0, ua_str)
                    self._save_ui_to_config()
                    if wbaas_tok:
                        ip_note = f", IP={token_ip}" if token_ip else ""
                        self.lbl_proxy_status.configure(
                            text=f"✅ Захвачено: {count} cookies + WBAAS ({backend}{ip_note}) — жмите Ping",
                            text_color="#22c55e",
                        )
                    else:
                        self.lbl_proxy_status.configure(
                            text=f"⚠ Получено {count} cookies, но x_wbaas_token отсутствует (прокрутите поиск в браузере)",
                            text_color="#f59e0b",
                        )

                self._log(
                    f"[Browser Session] Сохранено {count} cookies (wbaas={'yes' if wbaas_tok else 'no'}, "
                    f"ip={token_ip or '-'}, imp={imp_str}, backend={backend}) -> {save_path.name}"
                )
                self.root.after(0, _apply)
            except Exception as exc:
                err_txt = str(exc)
                self._log(f"[Browser Session Error] {err_txt}")
                self.root.after(
                    0,
                    lambda msg=err_txt: self.lbl_proxy_status.configure(
                        text=f"❌ Захват сессии: {msg[:95]}",
                        text_color="#ef4444",
                    ),
                )
            finally:
                self.root.after(0, lambda: self.btn_capture_cookies.configure(state="normal"))

        threading.Thread(target=worker, daemon=True).start()

    def _clear_session_credentials(self) -> None:
        self.entry_cookies.delete(0, "end")
        self.entry_wbaas.delete(0, "end")
        self.entry_ua.delete(0, "end")
        own_path = _get_base_dir() / "storage" / "own_cookies.json"
        try:
            if own_path.exists():
                own_path.unlink()
        except Exception:
            pass
        self._save_ui_to_config()
        self.lbl_proxy_status.configure(
            text="🧹 Cookies / WBAAS / User-Agent очищены (готово к работе через RU прокси или новому захвату)",
            text_color="#94a3b8",
        )
        self._log("[Session] Cookies, x-wbaas-token, User-Agent и own_cookies.json очищены.")

    def _test_telegram(self) -> None:
        cfg = self._save_ui_to_config()
        if not cfg.tg_token or not cfg.tg_chat_id:
            self._log("[!] Заполните Bot Token и Chat ID во вкладке Telegram.")
            return

        def worker() -> None:
            try:
                notifier = TelegramNotifier(cfg.tg_token, cfg.tg_chat_id, proxy=cfg.tg_proxy or None)
                ok = notifier.send_message("✅ <b>WB SDK Pro</b>: подключение Telegram настроено успешно!")
                self._log("Тест Telegram: отправлено успешно!" if ok else "[!] Ошибка отправки в Telegram.")
            except Exception as exc:
                self._log(f"[!] Ошибка проверки Telegram: {exc}")

        threading.Thread(target=worker, daemon=True).start()

    def _upload_excel_tg(self, filename: str, writer: Any, caption: str, empty_msg: str) -> None:
        cfg = self._save_ui_to_config()
        if not cfg.tg_token or not cfg.tg_chat_id:
            self._log("[!] Заполните Bot Token и Chat ID во вкладке Telegram.")
            return

        def worker() -> None:
            try:
                reports_dir = _get_base_dir() / "storage" / "reports"
                reports_dir.mkdir(parents=True, exist_ok=True)
                out_path = reports_dir / filename
                writer(out_path)
                ok = TelegramNotifier(cfg.tg_token, cfg.tg_chat_id, proxy=cfg.tg_proxy or None).send_excel(
                    out_path, caption=caption
                )
                self._log(
                    f"Отправлено в Telegram: {out_path.name}" if ok else "[!] Ошибка загрузки Excel в Telegram."
                )
            except Exception as exc:
                self._log(f"[!] Ошибка отправки Excel в TG: {exc}")

        if empty_msg:
            threading.Thread(target=worker, daemon=True).start()

    def _send_catalog_excel_tg(self) -> None:
        if not self.discovered_items:
            self._log("Нет данных каталога для отправки в Telegram.")
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        items = list(self.discovered_items)
        self._upload_excel_tg(
            f"wb_catalog_{stamp}.xlsx",
            lambda p: to_excel(items, p),
            f"📊 WB Каталог Excel ({len(items)} товаров)",
            "ok",
        )

    def _send_rank_excel_tg(self) -> None:
        if not self.rank_results:
            self._log("Нет результатов позиций для отправки в Telegram.")
            return
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        res = list(self.rank_results)
        self._upload_excel_tg(
            f"wb_rank_{stamp}.xlsx",
            lambda p: rank_results_to_excel(res, p),
            f"📈 Позиции WB Excel ({len(res)} проверок)",
            "ok",
        )

    def _export_reviews_excel(self) -> None:
        if not self.last_review_summary or filedialog is None:
            self._log("Сначала выполните анализ отзывов во вкладке «Умные отзывы».")
            return
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")])
        if path:
            reviews_to_excel(self.last_review_summary, path)
            self._log(f"Отзывы и AI-саммари сохранены в Excel: {path}")

    def _send_reviews_tg(self) -> None:
        if not self.last_review_summary:
            self._log("Сначала проанализируйте отзывы товара.")
            return
        cfg = self._save_ui_to_config()
        if not cfg.tg_token or not cfg.tg_chat_id:
            self._log("[!] Заполните Bot Token и Chat ID во вкладке Telegram.")
            return
        summary = self.last_review_summary

        def worker() -> None:
            notifier = TelegramNotifier(cfg.tg_token, cfg.tg_chat_id, proxy=cfg.tg_proxy or None)
            ok_msg = notifier.send_review_summary(summary)
            reports_dir = _get_base_dir() / "storage" / "reports"
            reports_dir.mkdir(parents=True, exist_ok=True)
            xlsx = reviews_to_excel(summary, reports_dir / f"wb_reviews_{summary.nm_id}.xlsx")
            ok_doc = notifier.send_excel(xlsx, caption=f"💬 Отзывы WB {summary.nm_id} (⭐ {summary.avg_rating})")
            self._log(
                "Отзывы и Excel отправлены в Telegram!"
                if (ok_msg or ok_doc)
                else "[!] Ошибка отправки отзывов в Telegram."
            )

        threading.Thread(target=worker, daemon=True).start()

    def _toggle_telegram_bot(self) -> None:
        if self._tg_bot is not None and self._tg_bot_thread is not None and self._tg_bot_thread.is_alive():
            self._tg_bot.stop()
            self._tg_bot = None
            self.btn_tg_bot.configure(text="🤖 Запустить Telegram-бота", fg_color="#16a34a", hover_color="#15803d")
            self.lbl_tg_bot_status.configure(text="● Остановлен", text_color="#94a3b8")
            self._log("WBTelegramBot остановлен пользователем.")
            return

        cfg = self._save_ui_to_config()
        if not cfg.tg_token:
            self._log("[!] Укажите Telegram Bot Token для запуска интерактивного бота.")
            return

        try:
            ctx = resolve_gui_proxy_context(cfg.proxy_string, cfg.proxies_text, cfg.proxy_change_url)
        except ValueError as exc:
            self._log(f"[!] {exc}")
            return

        bot = WBTelegramBot(
            bot_token=cfg.tg_token,
            proxy=ctx["proxy"],
            proxies=ctx["proxies"] or None,
            proxy_change_url=ctx["proxy_change_url"],
            cookies=cfg.cookies or None,
            wbaas_token=cfg.wbaas_token or None,
            tg_proxy=cfg.tg_proxy or None,
            channel_id=cfg.tg_chat_id or None,
            dest=DEST_CODES.get(cfg.dest_name, DEFAULT_DEST),
            limit=cfg.limit,
            max_pages=cfg.max_pages,
            enrich_cdn=cfg.enrich_cdn,
            with_feedbacks=cfg.with_feedbacks,
            tracker_db=str(_get_base_dir() / "storage" / "wb_prices.db"),
        )
        self._tg_bot = bot
        self.btn_tg_bot.configure(text="⏹ Остановить бота", fg_color="#dc2626", hover_color="#b91c1c")
        self.lbl_tg_bot_status.configure(text="● Polling активен (/start в TG)", text_color="#4ade80")
        self._log("Запущен интерактивный WBTelegramBot (long-polling)...")

        def run_bot() -> None:
            try:
                bot.run_polling(lock=False)
            except Exception as exc:
                self._log(f"[!] WBTelegramBot завершился с ошибкой: {exc}")
            finally:
                self.root.after(
                    0,
                    lambda: (
                        self.btn_tg_bot.configure(
                            text="🤖 Запустить Telegram-бота", fg_color="#16a34a", hover_color="#15803d"
                        ),
                        self.lbl_tg_bot_status.configure(text="● Остановлен", text_color="#94a3b8"),
                    ),
                )

        self._tg_bot_thread = threading.Thread(target=run_bot, daemon=True)
        self._tg_bot_thread.start()

    def _export_excel(self) -> None:
        if not self.discovered_items:
            self._log("Нет данных для экспорта.")
            return
        path = filedialog.asksaveasfilename(defaultextension=".xlsx", filetypes=[("Excel", "*.xlsx")])
        if path:
            try:
                to_excel(self.discovered_items, path)
                self._log(f"Экспортировано в Excel: {path}")
            except Exception as exc:
                self._log(f"[Ошибка экспорта Excel] {exc}")

    def _export_csv(self) -> None:
        if not self.discovered_items:
            return
        path = filedialog.asksaveasfilename(defaultextension=".csv", filetypes=[("CSV", "*.csv")])
        if path:
            try:
                to_csv(self.discovered_items, path)
                self._log(f"Экспортировано в CSV: {path}")
            except Exception as exc:
                self._log(f"[Ошибка экспорта CSV] {exc}")

    def _export_json(self) -> None:
        if not self.discovered_items:
            return
        path = filedialog.asksaveasfilename(defaultextension=".json", filetypes=[("JSON", "*.json")])
        if path:
            try:
                to_json(self.discovered_items, path)
                self._log(f"Экспортировано в JSON: {path}")
            except Exception as exc:
                self._log(f"[Ошибка экспорта JSON] {exc}")

    def _show_donate_dialog(self) -> None:
        win = ctk.CTkToplevel(self.root)
        win.title("☕ Поддержать WB SDK Pro")
        win.geometry("540x285")
        win.resizable(False, False)
        win.transient(self.root)
        win.grab_set()
        if self._app_photo_icon:
            try:
                win.iconphoto(False, self._app_photo_icon)
            except Exception:
                pass

        ctk.CTkLabel(
            win,
            text="☕ Поддержать разработку WB SDK Pro",
            font=ctk.CTkFont(size=16, weight="bold"),
            text_color="#facc15",
        ).pack(pady=(16, 6))
        ctk.CTkLabel(
            win,
            text="Проект полностью открыт (MIT). Вы можете поддержать обновления и развитие:",
            font=ctk.CTkFont(size=12),
            text_color="#cbd5e1",
        ).pack(pady=(0, 12))

        ctk.CTkLabel(win, text="USDT (TRC-20):", font=ctk.CTkFont(size=12, weight="bold")).pack()
        addr = ctk.CTkEntry(win, width=410, justify="center")
        addr.insert(0, DONATE_USDT_TRC20)
        addr.configure(state="readonly")
        addr.pack(pady=6)

        lbl_copied = ctk.CTkLabel(win, text="", font=ctk.CTkFont(size=11), text_color="#22c55e")
        lbl_copied.pack(pady=2)

        def copy_addr() -> None:
            self.root.clipboard_clear()
            self.root.clipboard_append(DONATE_USDT_TRC20)
            lbl_copied.configure(text="✅ Адрес USDT TRC-20 скопирован!")

        row = ctk.CTkFrame(win, fg_color="transparent")
        row.pack(pady=10)
        ctk.CTkButton(row, text="📋 Скопировать USDT", width=155, fg_color="#16a34a", command=copy_addr).pack(
            side="left", padx=5
        )
        self._make_link_button(row, text="🔍 TronScan", url=DONATE_TRONSCAN_URL, width=110, fg_color="#0284c7").pack(
            side="left", padx=5
        )
        self._make_link_button(
            row, text="🎁 Прокси 3ч", url=MOBILEPROXY_FREE_TRIAL_URL, width=120, fg_color="#0f766e"
        ).pack(side="left", padx=5)

        row2 = ctk.CTkFrame(win, fg_color="transparent")
        row2.pack(pady=(2, 10))
        self._make_link_button(row2, text="✈ @avito_sdk_pro", url=TELEGRAM_CHANNEL_URL, width=150, fg_color="#334155").pack(
            side="left", padx=5
        )
        self._make_link_button(row2, text="⭐ GitHub Repo", url=REPO_URL, width=140, fg_color="#334155").pack(
            side="left", padx=5
        )

    def _clear_feed(self) -> None:
        for child in self.feed_scroll.winfo_children():
            child.destroy()
        self.discovered_items.clear()
        self.seen_ids.clear()
        self.stats_found = 0
        self.stats_discounts = 0

    def _on_close(self) -> None:
        self.stop_event.set()
        if self._tg_bot is not None:
            self._tg_bot.stop()
        self._save_ui_to_config()
        self.root.destroy()

    def run(self) -> None:
        self.root.mainloop()
