"""Thread-safe and async-safe proxy normalization, rotation pool, and cooldown tracking for WB SDK Pro."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import ipaddress
from pathlib import Path
import random
import re
import threading
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union
from urllib.parse import quote, unquote, urlparse

DEFAULT_MIN_INTERVAL = 4.0
DEFAULT_COOLDOWN_SECONDS = 60.0
DEFAULT_MAX_COOLDOWN_SECONDS = 900.0

_PREFERRED_SAFARI_IOS_PROFILES: Tuple[str, ...] = (
    "safari184_ios",
    "safari180_ios",
    "safari172_ios",
    "safari260_ios",
    "safari18_0_ios",
    "safari17_2_ios",
)
_FALLBACK_CHROME_PROFILES: Tuple[str, ...] = ("chrome136", "chrome131", "chrome124")


def _discover_safari_ios_profiles() -> Tuple[str, ...]:
    """Discover native Safari iOS TLS impersonations supported by installed curl_cffi."""
    try:
        from curl_cffi.requests import BrowserType

        supported = {str(getattr(b, "value", b)) for b in BrowserType}
        selected: List[str] = []
        seen_canonical: Set[str] = set()
        for candidate in _PREFERRED_SAFARI_IOS_PROFILES:
            if candidate not in supported:
                continue
            canonical = candidate.replace("_", "")
            if canonical in seen_canonical:
                continue
            seen_canonical.add(canonical)
            selected.append(candidate)
        if selected:
            return tuple(selected)
    except Exception:
        pass
    return ("safari184_ios", "safari180_ios", "safari172_ios")


SAFARI_IOS_PROFILES: Tuple[str, ...] = _discover_safari_ios_profiles()
_STABLE_SAFARI_IOS_PROFILES: Tuple[str, ...] = ("safari184_ios", "safari180_ios", "safari172_ios")


def is_safari_impersonate(impersonate: Optional[str]) -> bool:
    """Return True when the TLS impersonation profile targets Safari / iOS Safari."""
    return bool(impersonate and str(impersonate).strip().lower().startswith("safari"))


def pick_safari_ios_impersonate(exclude: Optional[str] = None) -> str:
    """Pick a native Safari iOS impersonation profile, preferring stable iOS 18 profiles."""
    stable = [p for p in _STABLE_SAFARI_IOS_PROFILES if p in SAFARI_IOS_PROFILES]
    pool = stable if stable else list(SAFARI_IOS_PROFILES)
    if exclude and len(pool) > 1:
        filtered = [p for p in pool if p != exclude]
        if filtered:
            return random.choice(filtered)
    if exclude and len(SAFARI_IOS_PROFILES) > 1:
        fallback = [p for p in SAFARI_IOS_PROFILES if p != exclude]
        if fallback:
            return random.choice(fallback)
    return pool[0]


DEFAULT_IMPERSONATE_POOL: Tuple[str, ...] = tuple(
    dict.fromkeys(
        [p for p in _STABLE_SAFARI_IOS_PROFILES if p in SAFARI_IOS_PROFILES][:2]
        + [SAFARI_IOS_PROFILES[0]]
        + list(_FALLBACK_CHROME_PROFILES)
    )
)

_SCHEME_RE = re.compile(r"^(https?|socks5h?|socks4)://", re.IGNORECASE)
_SCHEME_CHARS = ("http://", "https://", "socks5://", "socks5h://", "socks4://")
_HOST_RE = re.compile(r"^[A-Za-z0-9.\-_]+$")


def _is_valid_port(value: str) -> bool:
    if not value.isdigit():
        return False
    port = int(value)
    return 1 <= port <= 65535


def _looks_like_host(value: str) -> bool:
    host = value.strip()
    if not host or any(ch.isspace() for ch in host):
        return False
    if host.startswith("[") and host.endswith("]"):
        inner = host[1:-1]
        try:
            ipaddress.ip_address(inner)
            return True
        except ValueError:
            return False
    try:
        ipaddress.ip_address(host)
        return True
    except ValueError:
        pass
    if host.lower() == "localhost":
        return True
    return "." in host and bool(_HOST_RE.match(host))


def _split_host_port(part: str) -> Optional[Tuple[str, str]]:
    s = part.strip()
    if s.startswith("["):
        idx = s.rfind("]:")
        if idx == -1:
            return None
        host = s[: idx + 1]
        port = s[idx + 2 :]
        if _looks_like_host(host) and _is_valid_port(port):
            return host, port
        return None
    if ":" not in s:
        return None
    host, port = s.rsplit(":", 1)
    if _looks_like_host(host) and _is_valid_port(port):
        return host, port
    return None


def _is_masked_secret(secret: str) -> bool:
    s = secret.strip()
    if not s:
        return False
    if "***" in s or "****" in s or "**" in s:
        return True
    if len(s) >= 2 and set(s) == {"*"}:
        return True
    return s.upper() in {"<PASSWORD>", "<PASS>", "YOUR_PASSWORD", "REDACTED"}


def has_masked_proxy_password(value: Optional[Union[str, Sequence[str]]]) -> bool:
    """Return True if a proxy string or list contains masked credentials (e.g. ``***``)."""
    if not value:
        return False
    if isinstance(value, str):
        items = re.split(r"[\r\n,;]+", value)
    else:
        items = [str(item) for item in value]
    for raw_item in items:
        line = raw_item.strip()
        if not line or line.startswith("#"):
            continue
        if "|" in line:
            left_pipe, right_pipe = line.split("|", 1)
            if right_pipe.strip().lower().startswith(("http://", "https://")):
                line = left_pipe.strip()
        if "***" in line or "****" in line:
            return True
        no_scheme = _SCHEME_RE.sub("", line)
        if "@" in no_scheme:
            left, right = no_scheme.rsplit("@", 1)
            auth = right if (_split_host_port(left) and not _split_host_port(right)) else left
            if ":" in auth:
                _, pwd = auth.split(":", 1)
                if _is_masked_secret(pwd):
                    return True
            elif _is_masked_secret(auth):
                return True
        else:
            parts = no_scheme.split(":")
            if len(parts) == 4:
                if _is_valid_port(parts[1]) and _looks_like_host(parts[0]):
                    if _is_masked_secret(parts[3]):
                        return True
                elif _is_valid_port(parts[3]) and _looks_like_host(parts[2]):
                    if _is_masked_secret(parts[1]):
                        return True
    return False


def _encode_userinfo(user: str, password: str) -> str:
    enc_user = quote(unquote(user), safe="")
    if password != "":
        enc_pass = quote(unquote(password), safe="")
        return f"{enc_user}:{enc_pass}@"
    return f"{enc_user}@"


def normalize_proxy_url(proxy: Optional[str]) -> Optional[str]:
    """Normalize any common proxy format into ``scheme://[user:pass@]host:port``.

    Supported formats:
    - ``http://user:pass@ip:port`` / ``https://...`` / ``socks5://...``
    - ``user:pass@ip:port``
    - ``ip:port@user:pass`` (reversed ``@`` order)
    - ``ip:port:user:pass``
    - ``user:pass:ip:port``
    - ``ip:port``
    """
    if proxy is None:
        return None
    raw = str(proxy).strip()
    if not raw or raw.startswith("#"):
        return None
    if "|" in raw:
        left_pipe, right_pipe = raw.split("|", 1)
        if right_pipe.strip().lower().startswith(("http://", "https://")):
            raw = left_pipe.strip()

    scheme = "http"
    body = raw
    m = _SCHEME_RE.match(raw)
    if m:
        scheme = m.group(1).lower()
        body = raw[m.end() :]
        body = body.split("/", 1)[0].strip()

    if not body:
        return None

    if "@" in body:
        left_last, right_last = body.rsplit("@", 1)
        left_first, right_first = body.split("@", 1)

        if _split_host_port(left_first) and not _split_host_port(right_first):
            host_port = _split_host_port(left_first)
            assert host_port is not None
            host, port = host_port
            if ":" in right_first:
                user, password = right_first.split(":", 1)
            else:
                user, password = right_first, ""
            return f"{scheme}://{_encode_userinfo(user, password)}{host}:{port}"

        host_port = _split_host_port(right_last)
        if host_port is not None:
            host, port = host_port
            if ":" in left_last:
                user, password = left_last.split(":", 1)
            else:
                user, password = left_last, ""
            return f"{scheme}://{_encode_userinfo(user, password)}{host}:{port}"

        parsed = urlparse(f"{scheme}://{body}")
        if parsed.hostname and parsed.port:
            host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
            user = parsed.username or ""
            password = parsed.password or ""
            userinfo = _encode_userinfo(user, password) if (user or password) else ""
            return f"{scheme}://{userinfo}{host}:{parsed.port}"
        raise ValueError(f"Invalid proxy address: {proxy!r}")

    host_port = _split_host_port(body)
    if host_port is not None:
        host, port = host_port
        return f"{scheme}://{host}:{port}"

    parts = body.split(":")
    if len(parts) == 4:
        a, b, c, d = [p.strip() for p in parts]
        a_is_hp = _looks_like_host(a) and _is_valid_port(b)
        c_is_hp = _looks_like_host(c) and _is_valid_port(d)
        if a_is_hp and not c_is_hp:
            return f"{scheme}://{_encode_userinfo(c, d)}{a}:{b}"
        if c_is_hp and not a_is_hp:
            return f"{scheme}://{_encode_userinfo(a, b)}{c}:{d}"
        if a_is_hp:
            return f"{scheme}://{_encode_userinfo(c, d)}{a}:{b}"

    raise ValueError(f"Unsupported proxy format: {proxy!r}")


def _split_proxy_and_change_url(entry: str) -> Tuple[str, Optional[str]]:
    raw = entry.strip()
    if "|" in raw:
        left, right = raw.split("|", 1)
        if right.strip().lower().startswith(("http://", "https://")):
            return left.strip(), right.strip()
    return raw, None


def mask_proxy_url(proxy: Optional[str]) -> str:
    """Return proxy string with password masked as ``***`` for safe display."""
    if not proxy:
        return "direct"
    try:
        normalized = normalize_proxy_url(proxy) or str(proxy)
    except ValueError:
        normalized = str(proxy)
    parsed = urlparse(normalized)
    if parsed.hostname:
        host = f"[{parsed.hostname}]" if ":" in parsed.hostname else parsed.hostname
        netloc = f"{host}:{parsed.port}" if parsed.port else host
        if parsed.username:
            auth = f"{parsed.username}:***" if parsed.password is not None else parsed.username
            return f"{parsed.scheme or 'http'}://{auth}@{netloc}"
        return f"{parsed.scheme or 'http'}://{netloc}"
    return re.sub(r":([^:@/\s]+)@", ":***@", normalized)


def parse_proxy_list(
    proxies: Optional[Union[str, Path, Sequence[str]]],
    *,
    normalize: bool = True,
) -> List[str]:
    """Parse multiline string, delimited string, sequence, or ``.txt`` file into proxy entries."""
    if not proxies:
        return []

    raw_lines: List[str] = []
    if isinstance(proxies, Path):
        if proxies.is_file():
            raw_lines = proxies.read_text(encoding="utf-8", errors="replace").splitlines()
    elif isinstance(proxies, str):
        stripped = proxies.strip()
        if not stripped:
            return []
        looks_like_path = (
            "\n" not in stripped
            and "\r" not in stripped
            and "," not in stripped
            and ";" not in stripped
            and "@" not in stripped
            and not stripped.lower().startswith(_SCHEME_CHARS)
            and len(stripped) < 260
        )
        if looks_like_path:
            try:
                p = Path(stripped)
                if p.is_file():
                    raw_lines = p.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                raw_lines = []
        if not raw_lines:
            for chunk in re.split(r"[\r\n,;]+", stripped):
                chunk = chunk.strip()
                if not chunk or chunk.startswith("#"):
                    continue
                if " " in chunk or "\t" in chunk:
                    raw_lines.extend(tok for tok in chunk.split() if tok and not tok.startswith("#"))
                else:
                    raw_lines.append(chunk)
    else:
        for item in proxies:
            if item is None:
                continue
            item_str = str(item).strip()
            if item_str:
                raw_lines.extend(parse_proxy_list(item_str, normalize=False))

    result: List[str] = []
    seen: Set[str] = set()
    for line in raw_lines:
        clean = line.strip()
        if not clean or clean.startswith("#"):
            continue
        if " #" in clean:
            clean = clean.split(" #", 1)[0].strip()
        if not clean:
            continue
        if normalize:
            proxy_part, change_part = _split_proxy_and_change_url(clean)
            norm = normalize_proxy_url(proxy_part)
            if not norm:
                continue
            final = f"{norm}|{change_part}" if change_part else norm
        else:
            final = clean
        if final not in seen:
            seen.add(final)
            result.append(final)
    return result


@dataclass
class ProxySlot:
    """State and health metrics for a single proxy endpoint in :class:`ProxyPool`."""

    url: str
    change_url: Optional[str] = None
    impersonate: Optional[str] = None
    last_used_ts: float = 0.0
    cooldown_until: float = 0.0
    consecutive_failures: int = 0
    total_requests: int = 0
    total_blocks: int = 0
    last_error: Optional[str] = None
    _extras: Dict[str, Any] = field(default_factory=dict, repr=False)

    def is_healthy(self, now: Optional[float] = None) -> bool:
        current = time.monotonic() if now is None else now
        return current >= self.cooldown_until

    @property
    def masked_url(self) -> str:
        return mask_proxy_url(self.url)


class ProxyPool:
    """Thread-safe & async-safe LRU proxy pool with per-proxy pacing and exponential cooldown."""

    def __init__(
        self,
        proxies: Optional[Union[str, Path, Sequence[str]]] = None,
        *,
        change_url: Optional[Union[str, Sequence[str]]] = None,
        min_interval: Optional[float] = None,
        cooldown_seconds: float = DEFAULT_COOLDOWN_SECONDS,
        max_cooldown_seconds: float = DEFAULT_MAX_COOLDOWN_SECONDS,
        jitter_range: Tuple[float, float] = (0.05, 0.35),
        impersonate_pool: Optional[Sequence[str]] = None,
    ) -> None:
        self.min_interval = DEFAULT_MIN_INTERVAL if min_interval is None else max(0.0, float(min_interval))
        self.cooldown_seconds = max(1.0, float(cooldown_seconds))
        self.max_cooldown_seconds = max(self.cooldown_seconds, float(max_cooldown_seconds))
        self.jitter_range = (max(0.0, float(jitter_range[0])), max(0.0, float(jitter_range[1])))
        profiles = tuple(impersonate_pool or DEFAULT_IMPERSONATE_POOL)
        self._impersonate_pool = profiles or DEFAULT_IMPERSONATE_POOL
        self._lock = threading.Lock()
        self._slots: List[ProxySlot] = []

        parsed = parse_proxy_list(proxies, normalize=True)
        change_urls: List[Optional[str]] = []
        if isinstance(change_url, str) and change_url.strip():
            change_urls = [change_url.strip()]
        elif isinstance(change_url, (list, tuple)):
            change_urls = [str(u).strip() or None for u in change_url]

        for idx, entry in enumerate(parsed):
            proxy_url, inline_change = _split_proxy_and_change_url(entry)
            slot_change = inline_change
            if not slot_change and change_urls:
                if len(change_urls) == 1:
                    slot_change = change_urls[0]
                elif idx < len(change_urls):
                    slot_change = change_urls[idx]
            profile = self._impersonate_pool[idx % len(self._impersonate_pool)]
            self._slots.append(
                ProxySlot(
                    url=proxy_url,
                    change_url=slot_change,
                    impersonate=profile,
                )
            )

    def __len__(self) -> int:
        return len(self._slots)

    def __bool__(self) -> bool:
        return bool(self._slots)

    @property
    def slots(self) -> List[ProxySlot]:
        with self._lock:
            return list(self._slots)

    def _select_slot_locked(
        self,
        exclude: Optional[Iterable[str]] = None,
    ) -> Tuple[Optional[ProxySlot], float]:
        if not self._slots:
            return None, 0.0
        excluded: Set[str] = set(exclude or ())
        now = time.monotonic()

        candidates = [slot for slot in self._slots if slot.url not in excluded]
        if not candidates:
            return None, 0.0

        healthy = [slot for slot in candidates if slot.is_healthy(now)]
        if healthy:
            slot = min(healthy, key=lambda s: (s.last_used_ts, s.total_requests))
        else:
            if excluded:
                return None, 0.0
            slot = min(candidates, key=lambda s: (s.cooldown_until, s.last_used_ts))

        wait = 0.0
        if self.min_interval > 0 and slot.last_used_ts > 0:
            low, high = self.jitter_range
            jitter = random.uniform(low, high) if high > low else low
            target_ts = slot.last_used_ts + self.min_interval + jitter
            if target_ts > now:
                wait = target_ts - now
                slot.last_used_ts = target_ts
            else:
                slot.last_used_ts = now
        else:
            slot.last_used_ts = now

        slot.total_requests += 1
        return slot, wait

    def acquire_sync(self, exclude: Optional[Iterable[str]] = None) -> Optional[ProxySlot]:
        """Acquire the least-recently-used healthy slot, pacing per-proxy interval if needed."""
        with self._lock:
            slot, wait = self._select_slot_locked(exclude=exclude)
        if slot is not None and wait > 0:
            time.sleep(wait)
        return slot

    async def acquire_async(self, exclude: Optional[Iterable[str]] = None) -> Optional[ProxySlot]:
        """Async equivalent of :meth:`acquire_sync`."""
        with self._lock:
            slot, wait = self._select_slot_locked(exclude=exclude)
        if slot is not None and wait > 0:
            await asyncio.sleep(wait)
        return slot

    def mark_success(self, slot: Optional[ProxySlot]) -> None:
        if slot is None:
            return
        with self._lock:
            slot.consecutive_failures = 0
            slot.cooldown_until = 0.0
            slot.last_error = None

    def mark_blocked(
        self,
        slot: Optional[ProxySlot],
        reason: Optional[str] = None,
        cooldown_seconds: Optional[float] = None,
    ) -> float:
        if slot is None:
            return 0.0
        with self._lock:
            slot.consecutive_failures += 1
            slot.total_blocks += 1
            slot.last_error = reason
            base = self.cooldown_seconds if cooldown_seconds is None else max(1.0, float(cooldown_seconds))
            duration = min(base * (2 ** max(0, slot.consecutive_failures - 1)), self.max_cooldown_seconds)
            slot.cooldown_until = time.monotonic() + duration
            return duration

    def reset_cooldowns(self) -> None:
        with self._lock:
            for slot in self._slots:
                slot.cooldown_until = 0.0
                slot.consecutive_failures = 0

    def healthy_count(self, now: Optional[float] = None) -> int:
        current = time.monotonic() if now is None else now
        with self._lock:
            return sum(1 for slot in self._slots if slot.is_healthy(current))

    def stats(self) -> List[Dict[str, Any]]:
        now = time.monotonic()
        with self._lock:
            rows: List[Dict[str, Any]] = []
            for slot in self._slots:
                remaining = max(0.0, slot.cooldown_until - now)
                rows.append(
                    {
                        "proxy": slot.masked_url,
                        "healthy": slot.is_healthy(now),
                        "cooldown_remaining": round(remaining, 1),
                        "consecutive_failures": slot.consecutive_failures,
                        "total_requests": slot.total_requests,
                        "total_blocks": slot.total_blocks,
                        "impersonate": slot.impersonate,
                        "has_change_url": bool(slot.change_url),
                        "last_error": slot.last_error,
                    }
                )
            return rows


__all__ = [
    "DEFAULT_COOLDOWN_SECONDS",
    "DEFAULT_IMPERSONATE_POOL",
    "DEFAULT_MAX_COOLDOWN_SECONDS",
    "DEFAULT_MIN_INTERVAL",
    "ProxyPool",
    "ProxySlot",
    "SAFARI_IOS_PROFILES",
    "has_masked_proxy_password",
    "is_safari_impersonate",
    "mask_proxy_url",
    "normalize_proxy_url",
    "parse_proxy_list",
    "pick_safari_ios_impersonate",
]
