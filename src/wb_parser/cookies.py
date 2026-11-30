"""
Cookie bundle persistence, WBAAS token / User-Agent extraction, and TLS fingerprint
alignment helpers for WB SDK Pro (`wb_parser.cookies`).
"""

from __future__ import annotations

import base64
import json
import re
import time
from pathlib import Path
from typing import Any, Dict, Optional, Tuple, Union

_CHROME_UA_RE = re.compile(r"(?:Chrome|CriOS|Edg)/(\d+)")


def parse_cookie_header(cookie_str: Optional[str]) -> Dict[str, str]:
    """Parse a raw HTTP `Cookie` header string into a dict."""
    if not cookie_str or not str(cookie_str).strip():
        return {}
    cookies: Dict[str, str] = {}
    for part in str(cookie_str).split(";"):
        if "=" in part:
            key, val = part.split("=", 1)
            key = key.strip()
            if key:
                cookies[key] = val.strip()
    return cookies


def format_cookie_header(cookies: Optional[Union[str, Dict[str, str]]]) -> str:
    """Serialize cookie dict or header string into a canonical `k=v; ...` header string."""
    if not cookies:
        return ""
    if isinstance(cookies, str):
        parsed = parse_cookie_header(cookies)
        if not parsed:
            return cookies.strip()
        cookies = parsed
    return "; ".join(f"{k}={v}" for k, v in cookies.items() if k and v is not None)


def extract_wbaas_user_agent(
    wbaas_token: Optional[str] = None,
    cookies: Optional[Union[str, Dict[str, str]]] = None,
) -> Optional[str]:
    """Extract embedded User-Agent from a dot-separated `x_wbaas_token` payload, if present."""
    token = (wbaas_token or "").strip()
    if not token and cookies:
        if isinstance(cookies, dict):
            token = str(cookies.get("x_wbaas_token") or "").strip()
        else:
            parsed = parse_cookie_header(str(cookies))
            token = (parsed.get("x_wbaas_token") or "").strip()
    if not token:
        return None
    parts = token.split(".")
    for segment in parts[1:]:
        payload = segment.strip()
        if len(payload) < 16 or "|" in payload:
            continue
        padding = len(payload) % 4
        if padding:
            payload += "=" * (4 - padding)
        try:
            decoded = base64.b64decode(payload).decode("utf-8", errors="ignore")
        except Exception:
            continue
        if "|" not in decoded:
            continue
        subparts = decoded.split("|")
        if len(subparts) >= 3:
            candidate = subparts[2].strip()
            if candidate and ("Mozilla/" in candidate or "AppleWebKit/" in candidate):
                return candidate
    return None


def infer_impersonate_from_ua(user_agent: Optional[str]) -> Optional[str]:
    """Infer closest `curl_cffi` TLS impersonation profile from a User-Agent."""
    if not user_agent:
        return None
    low = user_agent.lower()
    if "iphone" in low or ("safari/" in low and "chrome" not in low and "crios" not in low and "edg/" not in low):
        return "safari184_ios" if "mobile" in low else "safari184"
    m = _CHROME_UA_RE.search(user_agent)
    if not m:
        return None
    ver = int(m.group(1))
    if ver >= 136:
        return "chrome136"
    if ver >= 131:
        return "chrome131"
    return "chrome124"


def build_sec_ch_ua_headers(user_agent: Optional[str]) -> Dict[str, str]:
    """Derive coherent Chromium `sec-ch-ua*` client hints matching a User-Agent."""
    if not user_agent:
        return {}
    m = _CHROME_UA_RE.search(user_agent)
    if not m:
        return {}
    ver = m.group(1)
    low = user_agent.lower()
    is_mobile = "mobile" in low or "android" in low
    if "android" in low:
        platform = '"Android"'
    elif "mac os" in low or "macintosh" in low:
        platform = '"macOS"'
    elif "linux" in low:
        platform = '"Linux"'
    else:
        platform = '"Windows"'
    brand = '"Microsoft Edge"' if "edg/" in low else '"Google Chrome"'
    return {
        "sec-ch-ua": f'"Not A(Brand";v="99", {brand};v="{ver}", "Chromium";v="{ver}"',
        "sec-ch-ua-mobile": "?1" if is_mobile else "?0",
        "sec-ch-ua-platform": platform,
    }


def extract_cookies_bundle(
    data: Any,
) -> Tuple[Dict[str, str], Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """
    Extract `(cookies_dict, user_agent, fingerprint, wbaas_token)` from `storage/own_cookies.json`.
    """
    if not isinstance(data, dict):
        return {}, None, None, None

    fp = data.get("fingerprint") if isinstance(data.get("fingerprint"), dict) else None
    wbaas = str(data.get("wbaas_token") or "").strip() or None

    if isinstance(data.get("cookies"), dict):
        cookies = {str(k): str(v) for k, v in data["cookies"].items() if k and v is not None}
    elif isinstance(data.get("cookies"), str):
        cookies = parse_cookie_header(data["cookies"])
    else:
        cookies = {
            str(k): str(v)
            for k, v in data.items()
            if k not in ("user_agent", "wbaas_token", "saved_at", "fingerprint")
            and k
            and v is not None
            and not isinstance(v, (dict, list))
        }

    if not wbaas and "x_wbaas_token" in cookies:
        wbaas = cookies["x_wbaas_token"]

    fp_headers = fp.get("headers", {}) if fp else {}
    ua = data.get("user_agent") or (
        fp_headers.get("user-agent") or fp_headers.get("User-Agent")
        if isinstance(fp_headers, dict)
        else None
    )
    if not ua and wbaas:
        ua = extract_wbaas_user_agent(wbaas, cookies)
    return cookies, (str(ua) if ua else None), fp, wbaas


def load_own_cookies_bundle(
    path: Union[str, Path] = "storage/own_cookies.json",
    *,
    max_age_seconds: Optional[float] = None,
) -> Tuple[Dict[str, str], Optional[str], Optional[Dict[str, Any]], Optional[str]]:
    """Load saved WB session bundle (`own_cookies.json`) safely if present."""
    p = Path(path)
    if not p.is_file():
        return {}, None, None, None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return {}, None, None, None
    if max_age_seconds is not None and isinstance(data, dict):
        saved_at = data.get("saved_at")
        if isinstance(saved_at, (int, float)) and (time.time() - float(saved_at)) > max_age_seconds:
            return {}, None, None, None
    return extract_cookies_bundle(data)


def save_own_cookies_bundle(
    path: Union[str, Path],
    *,
    cookies: Union[str, Dict[str, str]],
    wbaas_token: Optional[str] = None,
    user_agent: Optional[str] = None,
    fingerprint: Optional[Dict[str, Any]] = None,
) -> Path:
    """Persist structured WB session bundle (`cookies`, `wbaas_token`, `user_agent`, `fingerprint`)."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    cookies_dict = parse_cookie_header(cookies) if isinstance(cookies, str) else {
        str(k): str(v) for k, v in cookies.items() if k and v is not None
    }
    tok = (wbaas_token or cookies_dict.get("x_wbaas_token") or "").strip()
    if tok and "x_wbaas_token" not in cookies_dict:
        cookies_dict["x_wbaas_token"] = tok
    ua = (user_agent or extract_wbaas_user_agent(tok, cookies_dict) or "").strip()
    fp = dict(fingerprint) if isinstance(fingerprint, dict) else {}
    if not fp.get("impersonate") and ua:
        inferred = infer_impersonate_from_ua(ua)
        if inferred:
            fp["impersonate"] = inferred

    payload = {
        "cookies": cookies_dict,
        "wbaas_token": tok,
        "user_agent": ua,
        "fingerprint": fp,
        "saved_at": time.time(),
    }
    p.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


__all__ = [
    "build_sec_ch_ua_headers",
    "extract_cookies_bundle",
    "extract_wbaas_user_agent",
    "format_cookie_header",
    "infer_impersonate_from_ua",
    "load_own_cookies_bundle",
    "parse_cookie_header",
    "save_own_cookies_bundle",
]
