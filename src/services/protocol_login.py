"""Validate exported Google cookies against the current Flow frontend."""

import hashlib
import json
import re
from http.cookiejar import Cookie, CookieJar
from typing import AbstractSet, Any, Dict, FrozenSet, List, Optional
from urllib.parse import urljoin, urlparse

from curl_cffi import CurlInfo, CurlOpt
from curl_cffi.requests import AsyncSession, Cookies
from curl_cffi.requests.cookies import CurlMorsel

from ..core.logger import debug_logger
from .browser_cookie_utils import (
    cookie_pairs_for_url,
    detect_dbsc_bound_session_cookies,
    normalize_cookie_storage_text,
    parse_browser_cookie_payload,
    validate_flow_cookie_storage,
)


FLOW_BASE = "https://flow.google.com"
IMPERSONATE = "chrome"
ROTATE_COOKIES_URL = "https://accounts.google.com/RotateCookies"
ROTATE_COOKIES_BODY = '[000,"-0000000000000000000"]'
_ROTATE_TRIGGER_COOKIES = frozenset({"__Secure-1PSID", "__Secure-3PSID", "SID"})
_ROTATE_SIDCC_COOKIE_NAMES = frozenset(
    {"SIDCC", "__Secure-1PSIDCC", "__Secure-3PSIDCC"}
)
_ROTATE_PSIDTS_COOKIE_NAMES = frozenset(
    {"__Secure-1PSIDTS", "__Secure-3PSIDTS"}
)
_ROTATE_MONITORED_COOKIE_NAMES = (
    _ROTATE_SIDCC_COOKIE_NAMES | _ROTATE_PSIDTS_COOKIE_NAMES
)


def extract_flow_account_email(html: str) -> str:
    """Read the signed-in identity from the current Flow bootstrap data."""
    match = re.search(r'"oPEP7c"\s*:\s*("(?:[^"\\]|\\.)*")', html or "")
    if not match:
        return ""
    value = json.loads(match.group(1))
    return value.strip() if isinstance(value, str) and "@" in value else ""


def _cookie_jar(raw: str) -> CookieJar:
    jar = CookieJar()
    items = parse_browser_cookie_payload(raw)
    if not items:
        normalized = normalize_cookie_storage_text(raw)
        if normalized[:1] in {"[", "{"}:
            payload = json.loads(normalized)
            if (
                not isinstance(payload, dict)
                or "cookies" in payload
                or "name" in payload
            ):
                return jar
        items = [
            {"name": name, "value": value, "url": f"{FLOW_BASE}/"}
            for name, value in cookie_pairs_for_url(raw)
        ]
    for item in items:
        domain = item.get("domain") or urlparse(item.get("url", FLOW_BASE)).hostname
        domain = str(domain or "").lower()
        if domain.lstrip(".") != "google.com" and not domain.endswith(".google.com"):
            continue
        expires = item.get("expires")
        expires = int(expires) if expires and expires > 0 else None
        rest = {}
        if item.get("httpOnly"):
            rest["HttpOnly"] = None
        if item.get("sameSite"):
            rest["SameSite"] = item["sameSite"]
        jar.set_cookie(
            Cookie(
                version=0,
                name=item["name"],
                value=item["value"],
                port=None,
                port_specified=False,
                domain=domain,
                domain_specified=bool(item.get("domain")),
                domain_initial_dot=domain.startswith("."),
                path=item.get("path", "/"),
                path_specified=True,
                secure=item.get("secure", True),
                expires=expires,
                discard=expires is None,
                comment=None,
                comment_url=None,
                rest=rest,
            )
        )
    jar.clear_expired_cookies()
    return jar


def _export_cookie_jar(jar: CookieJar, original: str) -> str:
    # libcurl retains HTTP scope/expiry but does not expose SameSite metadata.
    original_attributes = {
        (
            item["name"],
            str(
                item.get("domain") or urlparse(item.get("url", FLOW_BASE)).hostname
            ).lstrip(".").lower(),
            item.get("path", "/"),
        ): item
        for item in parse_browser_cookie_payload(original)
    }
    jar.clear_expired_cookies()
    items = []
    for cookie in jar:
        original_item = original_attributes.get(
            (cookie.name, cookie.domain.lstrip(".").lower(), cookie.path), {}
        )
        item = {
            "name": cookie.name,
            "value": cookie.value,
            "domain": cookie.domain,
            "hostOnly": not cookie.domain_specified,
            "path": cookie.path,
            "secure": cookie.secure,
            "httpOnly": cookie.has_nonstandard_attr("HttpOnly")
            or str(cookie.get_nonstandard_attr("http_only", "False")).lower() == "true"
            or bool(original_item.get("httpOnly")),
        }
        if cookie.expires is not None:
            item["expires"] = cookie.expires
        same_site = original_item.get("sameSite")
        if same_site:
            item["sameSite"] = same_site
        items.append(item)
    return json.dumps(items, ensure_ascii=False, separators=(",", ":"))


def _extract_google_cookie_values(
    cookie_jar: CookieJar, names: AbstractSet[str]
) -> Dict[str, FrozenSet[str]]:
    grouped: Dict[str, set[str]] = {}
    for cookie in cookie_jar:
        if cookie.name not in names:
            continue
        domain = str(cookie.domain or "").lstrip(".").lower()
        if domain != "google.com" and not domain.endswith(".google.com"):
            continue
        value = str(cookie.value or "").strip()
        if value:
            grouped.setdefault(cookie.name, set()).add(value)
    return {name: frozenset(values) for name, values in grouped.items()}


def _find_unrotated_psidts_with_sidcc_change(
    before: Dict[str, FrozenSet[str]],
    after: Dict[str, FrozenSet[str]],
) -> tuple[List[str], List[str], List[str]]:
    """Return ``(rotated_sidcc, unchanged_psidts, cleared_psidts)`` when all
    previously present PSIDTS cookies remained unchanged or were cleared while
    SIDCC cookies rotated.
    """
    present_before = sorted(
        name for name in _ROTATE_PSIDTS_COOKIE_NAMES if before.get(name)
    )
    if not present_before:
        return [], [], []
    if any(
        after.get(name) and after.get(name) != before[name]
        for name in present_before
    ):
        return [], [], []
    rotated_sidcc = sorted(
        name
        for name in _ROTATE_SIDCC_COOKIE_NAMES
        if after.get(name) and after.get(name) != before.get(name)
    )
    if not rotated_sidcc:
        return [], [], []
    unchanged_psidts = [
        name for name in present_before if after.get(name) == before[name]
    ]
    cleared_psidts = [name for name in present_before if not after.get(name)]
    return rotated_sidcc, unchanged_psidts, cleared_psidts


def _format_dbsc_cookie_warning(dbsc_cookies: List[str]) -> str:
    return (
        f"检测到 Google DBSC 设备绑定会话 Cookie ({', '.join(dbsc_cookies)})，"
        "此类 Cookie 无法通过 RotateCookies 轮换 __Secure-1PSIDTS / __Secure-3PSIDTS，会话可能在约 2 小时后失效；"
        "建议改用非 DBSC 浏览器会话（如 Linux Chromium 或容器有头浏览器）重新登录并导出 Cookie"
    )


def _format_unrotated_psidts_warning(
    rotated_sidcc_names: List[str],
    unchanged_psidts_names: List[str],
    cleared_psidts_names: Optional[List[str]] = None,
) -> str:
    cleared = cleared_psidts_names or []
    affected = sorted(set(unchanged_psidts_names) | set(cleared))
    psidts_label = ", ".join(affected or sorted(_ROTATE_PSIDTS_COOKIE_NAMES))
    if unchanged_psidts_names and cleared:
        reason = f"{psidts_label} 未发生轮换或已被清除"
    elif cleared:
        reason = f"{psidts_label} 已被清除而未轮换"
    else:
        reason = f"{psidts_label} 未发生轮换"
    return (
        f"RotateCookies 返回 HTTP 200 并更新了 {', '.join(rotated_sidcc_names)}，"
        f"但 {reason}；"
        "这通常是 Google DBSC 设备绑定会话的特征，会话可能在约 2 小时后失效，"
        "建议改用非 DBSC 浏览器会话（如 Linux Chromium 或容器有头浏览器）重新登录并导出 Cookie"
    )


class ProtocolLogin:
    """Refresh the scoped Google/Flow cookie jar through the current frontend."""

    @staticmethod
    def _has_google_account_cookies(cookie_jar: CookieJar) -> bool:
        for cookie in cookie_jar:
            if cookie.name not in _ROTATE_TRIGGER_COOKIES:
                continue
            domain = str(cookie.domain or "").lower()
            if (
                (domain.lstrip(".") == "google.com" and cookie.domain_specified)
                or domain.lstrip(".") == "accounts.google.com"
            ):
                return True
        return False

    async def _try_rotate_google_cookies(
        self,
        session: AsyncSession,
        cookie_jar: CookieJar,
        *,
        emit_warning: bool = True,
    ) -> Dict[str, Any]:
        result: Dict[str, Any] = {
            "status_code": None,
            "checked_rotation": False,
            "warning": "",
        }
        if not self._has_google_account_cookies(cookie_jar):
            return result
        post_fn = getattr(session, "post", None)
        if not callable(post_fn):
            return result
        before_values = _extract_google_cookie_values(
            cookie_jar, _ROTATE_MONITORED_COOKIE_NAMES
        )
        try:
            response = await post_fn(
                ROTATE_COOKIES_URL,
                headers={
                    "Content-Type": "application/json",
                    "Origin": "https://accounts.google.com",
                    "Referer": "https://accounts.google.com/",
                },
                data=ROTATE_COOKIES_BODY,
                timeout=15,
            )
            status = getattr(response, "status_code", None)
            result["status_code"] = status
            if status is not None and status >= 400:
                debug_logger.log_warning(
                    f"[PROTOCOL_LOGIN] RotateCookies 返回 HTTP {status}，继续校验 Flow 登录态"
                )
            elif status == 200:
                infos = getattr(response, "infos", None)
                cookielist = (
                    infos.get(CurlInfo.COOKIELIST) if isinstance(infos, dict) else None
                )
                if cookielist:
                    refreshed_jar = Cookies()
                    refreshed_jar.update_cookies_from_curl(
                        [CurlMorsel.from_curl_format(line) for line in cookielist]
                    )
                    after_values = _extract_google_cookie_values(
                        refreshed_jar.jar, _ROTATE_MONITORED_COOKIE_NAMES
                    )
                    result["checked_rotation"] = True
                    (
                        rotated_sidcc,
                        unchanged_psidts,
                        cleared_psidts,
                    ) = _find_unrotated_psidts_with_sidcc_change(
                        before_values, after_values
                    )
                    if rotated_sidcc:
                        warning = _format_unrotated_psidts_warning(
                            rotated_sidcc, unchanged_psidts, cleared_psidts
                        )
                        result["warning"] = warning
                        if emit_warning:
                            debug_logger.log_warning(f"[PROTOCOL_LOGIN] {warning}")
        except Exception as exc:
            debug_logger.log_warning(
                f"[PROTOCOL_LOGIN] RotateCookies 轮换异常，继续校验 Flow 登录态: {exc}"
            )
        return result

    async def login(
        self,
        google_cookies_raw: str,
        proxy: Optional[str] = None,
        email: Optional[str] = None,
    ) -> Dict[str, Any]:
        from .flow_cookies import FlowCookieJar

        try:
            validate_flow_cookie_storage(google_cookies_raw)
            seed_jar = FlowCookieJar(google_cookies_raw)
            working_jar = FlowCookieJar(google_cookies_raw)
        except (ValueError, OverflowError) as exc:
            return {
                "success": False,
                "error": str(exc),
            }

        dbsc_cookies = detect_dbsc_bound_session_cookies(working_jar)
        dbsc_warning = ""
        if dbsc_cookies:
            dbsc_warning = _format_dbsc_cookie_warning(dbsc_cookies)
            debug_logger.log_warning(f"[PROTOCOL_LOGIN] {dbsc_warning}")

        before_rotate_values = _extract_google_cookie_values(
            working_jar, _ROTATE_MONITORED_COOKIE_NAMES
        )

        session_kwargs: Dict[str, Any] = {
            "impersonate": IMPERSONATE,
            "trust_env": False,
            "cookies": seed_jar,
            "timeout": 30,
            "curl_infos": [CurlInfo.COOKIELIST],
        }
        normalized_proxy = str(proxy or "").strip()
        if normalized_proxy:
            if "://" not in normalized_proxy:
                normalized_proxy = f"http://{normalized_proxy}"
            session_kwargs["proxy"] = normalized_proxy

        try:
            async with AsyncSession(**session_kwargs) as session:
                rotate_status = await self._try_rotate_google_cookies(
                    session,
                    working_jar,
                    emit_warning=not dbsc_warning,
                )
                if rotate_status.get("warning") and not dbsc_warning:
                    dbsc_warning = rotate_status["warning"]
                page_url = f"{FLOW_BASE}/projects"
                redirect_target_host = ""
                for _ in range(10):
                    extra = working_jar.extra_cookie_header(page_url)
                    if hasattr(session, "curl_options") and isinstance(
                        session.curl_options, dict
                    ):
                        session.curl_options[CurlOpt.COOKIE] = extra
                    get_kwargs: Dict[str, Any] = {
                        "headers": {"Referer": f"{FLOW_BASE}/"},
                    }
                    if extra:
                        get_kwargs["allow_redirects"] = False
                    response = await session.get(page_url, **get_kwargs)
                    # The Python session jar only merges updates; a fresh snapshot also
                    # honors cookies deleted by Set-Cookie, including during redirects.
                    refreshed_jar = Cookies()
                    refreshed_jar.update_cookies_from_curl(
                        [
                            CurlMorsel.from_curl_format(line)
                            for line in response.infos[CurlInfo.COOKIELIST]
                        ]
                    )
                    working_jar.replace_snapshot(refreshed_jar.jar, response)
                    location = (getattr(response, "headers", None) or {}).get("location")
                    if not extra or not (300 <= response.status_code < 400) or not location:
                        break
                    next_url = urljoin(page_url, location)
                    parsed_next = urlparse(next_url)
                    if parsed_next.scheme != "https" or parsed_next.hostname != "flow.google.com":
                        redirect_target_host = str(parsed_next.hostname or "").lower()
                        break
                    page_url = next_url
                # Best-effort fallback when RotateCookies POST returned 200 without
                # exposing COOKIELIST; skipped when a DBSC warning was already emitted.
                if (
                    not dbsc_warning
                    and rotate_status.get("status_code") == 200
                    and not rotate_status.get("checked_rotation")
                ):
                    after_rotate_values = _extract_google_cookie_values(
                        working_jar, _ROTATE_MONITORED_COOKIE_NAMES
                    )
                    (
                        rotated_sidcc,
                        unchanged_psidts,
                        cleared_psidts,
                    ) = _find_unrotated_psidts_with_sidcc_change(
                        before_rotate_values, after_rotate_values
                    )
                    if rotated_sidcc:
                        dbsc_warning = _format_unrotated_psidts_warning(
                            rotated_sidcc, unchanged_psidts, cleared_psidts
                        )
                        debug_logger.log_warning(f"[PROTOCOL_LOGIN] {dbsc_warning}")
                refreshed_cookies = working_jar.export_storage()
            response_host = redirect_target_host or str(
                urlparse(str(response.url)).hostname or ""
            ).lower()
            if response_host and response_host != "flow.google.com":
                return {
                    "success": False,
                    "error": "Flow Cookie 已失效或不完整，页面已跳转到 Google 登录",
                }
            if response.status_code != 200:
                return {
                    "success": False,
                    "error": f"Flow Cookie 验证失败: HTTP {response.status_code}",
                }
            if "boq_labs-ai-sandbox-frontend_" not in (response.text or ""):
                return {
                    "success": False,
                    "error": "Flow Cookie 验证失败: 未加载当前前端",
                }
            validate_flow_cookie_storage(refreshed_cookies)
            account_email = extract_flow_account_email(response.text)
            if not account_email:
                return {
                    "success": False,
                    "error": "Flow 页面未返回已登录账号，请重新同步 Google Cookies",
                }
            expected_email = str(email or "").strip()
            if (
                expected_email
                and account_email.casefold() != expected_email.casefold()
            ):
                # 邮箱以 Flow 页面为准，调用方据此自动更正本地账号信息。
                debug_logger.log_warning(
                    f"[PROTOCOL_LOGIN] 登录账号已变更: {expected_email} -> {account_email}"
                )
            digest = hashlib.sha256(refreshed_cookies.encode("utf-8")).hexdigest()[:32]
            result: Dict[str, Any] = {
                "success": True,
                "session_token": f"frontend-{digest}",
                "email": account_email,
                "google_cookies": refreshed_cookies,
            }
            if dbsc_cookies:
                result["dbsc_cookies"] = dbsc_cookies
            if dbsc_warning:
                result["dbsc_warning"] = dbsc_warning
            return result
        except Exception as exc:
            debug_logger.log_error(f"[PROTOCOL_LOGIN] Flow Cookie 验证异常: {exc}")
            error = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
            return {"success": False, "error": error}


protocol_loginer = ProtocolLogin()
