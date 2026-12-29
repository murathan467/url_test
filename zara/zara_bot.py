import asyncio
import json
import time
from patchright.async_api import BrowserContext, Page, Response
from config import (
    COMMON_EMAIL,
    COMMON_PASSWORD,
    ERROR_COOLDOWN,
    REFRESH_INTERVAL,
    ZARA_FAVORITES_URL,
    ZARA_HOME_URL,
    ZARA_LOGIN_URL,
)
from core.browser import (
    click_first_visible,
    human_type,
    notify_error_with_screenshot,
    page_diagnostics,
    safe_goto,
    safe_reload_or_goto,
    scroll_page_to_bottom,
)
from core.notifier import StockWaveNotifier, send_telegram_message
from core.session import clear_session_valid_marker, save_store_session
from core.sizing import CATEGORY_LABELS_TR, resolve_product_sizes

PAGE_RECYCLE_INTERVAL_CYCLES = 60
SESSION_SAVE_INTERVAL_SECONDS = 900
MAX_CONSECUTIVE_ERRORS = 12
CYCLE_TIMEOUT_SECONDS = 180
BROWSER_RESTART_ERROR_THRESHOLD = 3
ZARA_TAB_CONCURRENCY = 5


def _compute_cycle_sleep(cycle_elapsed: float, refresh_interval: float | None = None) -> float:
    """Compute sleep duration targeting exact REFRESH_INTERVAL with a 3s safety floor."""
    interval = float(REFRESH_INTERVAL if refresh_interval is None else refresh_interval)
    min_sleep = min(3.0, interval)
    return max(min_sleep, interval - cycle_elapsed)


def _bounded_sleep_seconds(desired: float, remaining: float) -> float:
    """Clamp sleep duration so error/cooldown waits never exceed remaining run budget."""
    if remaining <= 0:
        return 0.0
    return max(0.0, min(desired, remaining))


def _is_transport_or_closed_error(exc: Exception) -> bool:
    """Return True for proxy drops, network disconnects, timeouts, or closed browser/page errors."""
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError, ConnectionError)):
        return True
    msg = str(exc).lower()
    markers = (
        "target closed",
        "target page, context or browser has been closed",
        "browser has been closed",
        "context has been closed",
        "err_proxy",
        "err_tunnel",
        "err_connection",
        "err_timed_out",
        "err_network",
        "err_internet",
        "err_name_not_resolved",
        "err_aborted",
        "timeout",
        "disconnected",
    )
    return any(m in msg for m in markers)


async def _close_stray_tabs(context: BrowserContext, keep_page: Page | None) -> None:
    """Close any extra open tabs in the context except keep_page."""
    try:
        pages = list(context.pages)
    except Exception:
        return
    for p in pages:
        if p is keep_page:
            continue
        try:
            if not p.is_closed():
                await asyncio.wait_for(p.close(), timeout=5)
        except Exception:
            pass


def _normalize_tr_lower(text: str) -> str:
    """Lowercase text safely for both Turkish ('İ' -> 'i') and ASCII ('I' -> 'i')."""
    return text.replace("İ", "i").lower().replace("\u0307", "")


async def handle_country_and_cookies(page: Page) -> None:
    """Close Zara country selection modal, cookie banner, and error dialogs."""
    country_selectors = [
        "button[data-qa-action='stay-in-store']",
        "[role='dialog'] button[data-qa-action='stay-in-store']",
        "[role='dialog'] button:has-text('Türkiye')",
        "[role='dialog'] button:has-text('TÜRKİYE')",
        "[role='dialog'] button:has-text('Continue to Turkey')",
        "[role='dialog'] button:has-text('Türkiye mağazasında kal')",
    ]
    matched_country = await click_first_visible(
        page, country_selectors, timeout_ms=2000, post_wait_ms=1500
    )
    if matched_country:
        print(f"[Zara] Türkiye mağaza seçimi onaylandı ({matched_country}).")

    cookie_selectors = [
        "#onetrust-accept-btn-handler",
        "button[data-qa-action='accept-all']",
        "button:has-text('TÜM ÇEREZLERİ KABUL ET')",
        "button:has-text('Tüm çerezleri kabul et')",
        "button:has-text('ACCEPT ALL')",
    ]
    matched_cookie = await click_first_visible(
        page, cookie_selectors, timeout_ms=2000, post_wait_ms=1000
    )
    if matched_cookie:
        print(f"[Zara] Çerezler kabul edildi ({matched_cookie}).")

    error_dialog_selectors = [
        "[role='dialog'] button:has-text('OK')",
        "[role='dialog'] button:has-text('Ok')",
        "[role='dialog'] button:has-text('Tamam')",
        "[role='dialog'] button:has-text('TAMAM')",
    ]
    matched_dialog = await click_first_visible(
        page, error_dialog_selectors, timeout_ms=1000, post_wait_ms=1000
    )
    if matched_dialog:
        print(f"[Zara] Hata diyaloğu kapatıldı ({matched_dialog}).")


async def detect_block_or_captcha(page: Page) -> str | None:
    """Detect WAF blocks or CAPTCHA overlays and return the matched reason without bypassing."""
    block_markers = (
        "access denied",
        "bir sorun oluştu",
        "something went wrong",
        "verify you are human",
        "insan olduğunuzu doğrulayın",
    )
    try:
        title = _normalize_tr_lower(await page.title() or "")
        for marker in ("access denied", "attention required"):
            if marker in title:
                return f"title:{marker}"
    except Exception:
        pass
    try:
        text = _normalize_tr_lower(await page.locator("body").inner_text(timeout=2500))
        for marker in block_markers:
            if marker in text:
                return f"text:{marker}"
        for sel in (
            "#sec-overlay",
            "iframe[src*='captcha']",
            "iframe[src*='arkose']",
            "iframe[title*='reCAPTCHA']",
        ):
            vis_count = await page.locator(f"{sel}:visible").count()
            if vis_count > 0:
                return f"selector:{sel}(visible_count={vis_count})"
    except Exception:
        pass
    return None


async def has_block_or_captcha(page: Page) -> bool:
    """Detect WAF blocks or CAPTCHA overlays without attempting to bypass them."""
    return (await detect_block_or_captcha(page)) is not None


async def _safe_page_diagnostics(page: Page) -> str:
    """Return page_diagnostics with OAuth/query params stripped on account.zara.com URLs."""
    diag = await page_diagnostics(page)
    if "url=https://account.zara.com/" in diag and "?" in diag:
        prefix, rest = diag.split("?", 1)
        if " | " in rest:
            _, tail = rest.split(" | ", 1)
            return f"{prefix}?<redacted> | {tail}"
    return diag


async def _clear_stale_session_state(context: BrowserContext, page: Page) -> None:
    """Clear expired cookies and web storage before starting a fresh login flow."""
    try:
        await context.clear_cookies()
    except Exception as exc:
        print(f"[UYARI] Zara eski çerezleri temizlenemedi: {exc}")
    try:
        await page.evaluate(
            "() => { try { localStorage.clear(); sessionStorage.clear(); } catch (e) {} }"
        )
    except Exception:
        pass


async def _inspect_zara_page(page: Page) -> dict:
    """Inspect current Zara page URL, product links, login form, and main login CTA state."""
    has_login_form = False
    try:
        has_login_form = await page.locator(
            "input[name='email'], input[name='username'], input[name='logonId'], input[name='password'], "
            "input[type='email'], input[type='password']"
        ).first.is_visible(timeout=500)
    except Exception:
        pass

    info = await page.evaluate(
        """
        () => {
            const normLower = (s) => (s || "").replace(/İ/g, "i").toLowerCase().replace(/\\u0307/g, "");
            const url = normLower(window.location.href || "");
            const links = document.querySelectorAll('a[href*="-p"]');
            const seen = new Set();
            links.forEach(a => {
                if (a.href && /-p\\d{4,}\\.html($|\\?)/.test(a.href)) {
                    seen.add(a.href.split("?")[0]);
                }
            });
            const mainEl = document.querySelector('main, [role="main"]') || document.body;
            const mainText = mainEl ? normLower(mainEl.innerText || "") : "";
            const hasNavToLogin = !!(
                mainEl && mainEl.querySelector(
                    '[data-qa-action="nav-to-login"], [data-qa-id="nav-to-login"], [data-qa-qualifier="nav-to-login"]'
                )
            );
            const hasCtaWords = [
                "giriş yap",
                "oturum aç",
                "oturum açmalısınız",
                "log in",
                "sign in"
            ].some(k => mainText.includes(k));
            const hasEmptyText = [
                "henüz favori ürününüz yok",
                "favori listeniz boş",
                "listeniz boş",
                "your list is empty",
                "no items saved"
            ].some(k => mainText.includes(k));
            return {
                is_tr_store: url.includes("/tr/tr"),
                is_wishlist_url: ["wishlist", "lists", "saved"].some(k => url.includes(k)),
                has_login_url: url.includes("logon") || url.includes("login") || url.includes("account.zara.com"),
                total_product_links: seen.size,
                has_login_cta_in_main: seen.size === 0 && (hasNavToLogin || hasCtaWords),
                has_empty_wishlist_text: seen.size === 0 && hasEmptyText,
            };
        }
        """
    )
    info["has_login_form"] = has_login_form
    return info


async def _is_zara_session_active(page: Page, state: dict) -> bool:
    """Return True when page is verified on TR Zara wishlist without login or block screens."""
    return (
        not state["has_login_url"]
        and not state["has_login_form"]
        and not state["has_login_cta_in_main"]
        and state["is_tr_store"]
        and state["is_wishlist_url"]
        and not await has_block_or_captcha(page)
    )


def _summarize_json_payload(raw_text: str) -> str:
    """Summarize JSON structure using only top-level keys and container lengths (no values)."""
    try:
        data = json.loads(raw_text)
    except Exception:
        return "json_parse_err"

    if isinstance(data, dict):
        keys = list(data.keys())[:10]
        sizes = [
            f"{k}:{len(v)}"
            for k, v in data.items()
            if isinstance(v, (list, dict))
        ][:8]
        return f"keys={keys} lens={{{','.join(sizes)}}}"
    if isinstance(data, list):
        first_keys = list(data[0].keys())[:10] if data and isinstance(data[0], dict) else []
        return f"list_len={len(data)} item_keys={first_keys}"
    return f"type={type(data).__name__}"


class _ZaraNetworkMonitor:
    """Lightweight per-page Zara API monitor that never misses OAuth/wishlist auth failures."""

    STATIC_EXTS = (
        ".js", ".css", ".svg", ".png", ".jpg", ".jpeg", ".webp",
        ".woff", ".woff2", ".ico", ".map", ".avif", ".gif",
    )
    INTERESTING = ("wishlist", "itxrest", "/lists", "saved", "favorite", "/user/", "/api/")

    def __init__(self, page: Page, capture_details: bool = True) -> None:
        self._page = page
        self._active = True
        self.capture_details = capture_details
        self.logs: list[str] = []
        self.auth_failures: list[str] = []
        self.wishlist_statuses: list[int] = []
        self.api_server_errors: list[str] = []
        self._page.on("response", self._on_response)

    def reset_cycle(self, capture_details: bool | None = None) -> None:
        """Clear per-cycle counters while keeping the listener attached."""
        if capture_details is not None:
            self.capture_details = capture_details
        self.logs.clear()
        self.auth_failures.clear()
        self.wishlist_statuses.clear()
        self.api_server_errors.clear()

    def has_auth_failure(self) -> bool:
        """Return True when wishlist or OAuth endpoints reported an auth rejection."""
        return bool(self.auth_failures)

    def has_wishlist_server_error(self) -> bool:
        """Return True when Zara wishlist API returned 5xx in this cycle."""
        return bool(self.api_server_errors)

    def wishlist_api_succeeded(self) -> bool:
        """Return True when at least one /user/wishlist(s) call returned 2xx."""
        return any(200 <= s < 300 for s in self.wishlist_statuses)

    def stop(self) -> None:
        """Detach response listener safely."""
        if self._active:
            self._active = False
            try:
                self._page.remove_listener("response", self._on_response)
            except Exception:
                pass

    async def _on_response(self, resp: Response) -> None:
        if not self._active:
            return
        try:
            path = resp.url.split("?")[0]
            lower_path = path.lower()
            status = resp.status

            # Always record critical auth/wishlist signals synchronously before any body read.
            if "/user/wishlist" in lower_path:
                if len(self.wishlist_statuses) < 20:
                    self.wishlist_statuses.append(status)
                if status in (401, 403) and len(self.auth_failures) < 20:
                    self.auth_failures.append(f"{status} {path}")
                elif status >= 500 and len(self.api_server_errors) < 20:
                    self.api_server_errors.append(f"{status} {path}")
            elif "/user/oauth2/refresh" in lower_path and status in (400, 401, 403):
                if len(self.auth_failures) < 20:
                    self.auth_failures.append(f"{status} {path}")
            elif "account.zara.com/api/oauth2/authorize" in lower_path and status in (401, 403):
                if len(self.auth_failures) < 20:
                    self.auth_failures.append(f"{status} {path}")

            if not self.capture_details or len(self.logs) >= 35:
                return
            if lower_path.endswith(self.STATIC_EXTS):
                return

            ct = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
            is_interesting = (
                "json" in ct
                or status >= 400
                or any(tok in lower_path for tok in self.INTERESTING)
            )
            if not is_interesting:
                return

            size_hdr = resp.headers.get("content-length") or "?"
            if "json" in ct and status < 400:
                try:
                    body = await resp.text()
                    preview = _summarize_json_payload(body)
                    self.logs.append(f"{status} {path} ct={ct} len={len(body)} {preview}")
                    return
                except Exception:
                    pass
            self.logs.append(f"{status} {path} ct={ct or '-'} len={size_hdr}")
        except Exception:
            pass


async def _zara_dom_diagnostics(page: Page) -> str:
    """Return concise <main> DOM metrics, data-qa attributes, links, and shadow root status."""
    try:
        info = await page.evaluate(
            """
            () => {
                const root = document.querySelector('main, [role="main"]') || document.body;
                if (!root) return { err: "no_root" };
                const counts = {
                    a: root.querySelectorAll('a').length,
                    li: root.querySelectorAll('li').length,
                    article: root.querySelectorAll('article').length,
                    button: root.querySelectorAll('button').length,
                    img: root.querySelectorAll('img').length,
                    iframe: root.querySelectorAll('iframe').length,
                    productid: root.querySelectorAll('[data-productid]').length,
                };
                const qaSet = new Set();
                root.querySelectorAll('[data-qa-qualifier], [data-qa-id], [data-qa-action]').forEach(el => {
                    if (qaSet.size >= 15) return;
                    const v = el.getAttribute('data-qa-qualifier')
                           || el.getAttribute('data-qa-id')
                           || el.getAttribute('data-qa-action');
                    if (v) qaSet.add(v);
                });
                const hrefs = [];
                const seenH = new Set();
                root.querySelectorAll('a[href]').forEach(a => {
                    if (hrefs.length >= 8) return;
                    const h = (a.getAttribute('href') || '').split('?')[0];
                    if (h && !seenH.has(h)) {
                        seenH.add(h);
                        hrefs.push(h);
                    }
                });
                let shadowHosts = 0;
                root.querySelectorAll('*').forEach(el => {
                    if (el.shadowRoot) shadowHosts += 1;
                });
                const text = (root.innerText || '').replace(/\\s+/g, ' ').trim().slice(0, 400);
                return {
                    root_tag: root.tagName.toLowerCase(),
                    counts,
                    qa: [...qaSet],
                    hrefs,
                    shadow_hosts: shadowHosts,
                    text,
                };
            }
            """
        )
        return (
            f"root={info.get('root_tag')} counts={info.get('counts')} "
            f"shadow_hosts={info.get('shadow_hosts')} qa={info.get('qa')} "
            f"hrefs={info.get('hrefs')} text={info.get('text')}"
        )
    except Exception as exc:
        return f"dom_diag_err={exc}"


async def _wait_for_zara_wishlist_ready(
    page: Page,
    monitor: _ZaraNetworkMonitor | None = None,
    timeout_ms: int = 12000,
) -> dict:
    """Wait until Zara wishlist SPA hydrates without exiting early on SSR login/empty shells."""
    try:
        await page.wait_for_load_state("networkidle", timeout=min(5000, timeout_ms))
    except Exception:
        pass

    deadline = time.monotonic() + (timeout_ms / 1000.0)
    api_ok_seen_at: float | None = None
    last_state: dict | None = None
    while True:
        last_state = await _inspect_zara_page(page)
        if (
            last_state["total_product_links"] > 0
            or last_state["has_login_url"]
            or last_state["has_login_form"]
            or (monitor is not None and monitor.has_auth_failure())
        ):
            return last_state

        if monitor is not None and monitor.wishlist_api_succeeded():
            if last_state["has_empty_wishlist_text"]:
                return last_state
            now = time.monotonic()
            if api_ok_seen_at is None:
                api_ok_seen_at = now
            elif (now - api_ok_seen_at) >= 1.5:
                return last_state

        if await has_block_or_captcha(page):
            return last_state
        if time.monotonic() >= deadline:
            return last_state
        await page.wait_for_timeout(500)


PASSWORD_SWITCH_SELECTORS = [
    "button:has-text('Şifre ile giriş yap')",
    "a:has-text('Şifre ile giriş yap')",
    "[role='button']:has-text('Şifre ile'), [role='link']:has-text('Şifre ile')",
    "button:has-text('Parola ile'), a:has-text('Parola ile'), [role='button']:has-text('Parola ile')",
    "button:has-text('Şifre ile oturum'), a:has-text('Şifre ile oturum')",
    "button:has-text('Sign in with password'), a:has-text('Sign in with password'), [role='button']:has-text('Sign in with password')",
    "button:has-text('Log in with password'), a:has-text('Log in with password'), button:has-text('Use password'), a:has-text('Use password')",
    "text=/şifre ile giriş yap/i",
    "text=/parola ile (giriş yap|oturum aç)/i",
    "text=/şifre ile oturum aç/i",
    "text=/(sign in|log in|use)\\s+.*password/i",
]


async def _click_password_switch_fallback_dom(page: Page) -> str | None:
    """Fallback DOM click for OTP screens where the password switch is a span/div/custom link."""
    try:
        return await page.evaluate(
            """
            () => {
                const norm = (s) => (s || "").replace(/[İIı]/g, "i").toLowerCase().replace(/\\u0307/g, "").replace(/\\s+/g, " ").trim();
                const phrases = [
                    "şifre ile giriş yap",
                    "şifre ile oturum aç",
                    "parola ile giriş yap",
                    "parola ile oturum aç",
                    "sign in with password",
                    "log in with password",
                    "use password",
                ];
                const candidates = Array.from(
                    document.querySelectorAll("button, a, [role='button'], [role='link'], span, div, p")
                );
                let best = null;
                let bestLen = Infinity;
                for (const el of candidates) {
                    const rect = el.getBoundingClientRect();
                    if (!rect || rect.width <= 0 || rect.height <= 0) continue;
                    const style = window.getComputedStyle(el);
                    if (style.visibility === "hidden" || style.display === "none") continue;
                    const txt = norm(el.innerText || el.textContent || "");
                    if (!txt || txt.length > 60) continue;
                    if (phrases.some(p => txt.includes(p)) && txt.length < bestLen) {
                        best = el;
                        bestLen = txt.length;
                    }
                }
                if (!best) return null;
                const target = best.closest("button, a, [role='button'], [role='link']") || best;
                target.click();
                return `${target.tagName.toLowerCase()}:${(target.innerText || "").trim().slice(0, 40)}`;
            }
            """
        )
    except Exception:
        return None


async def _switch_to_password_login(page: Page, pass_input, timeout_ms: int = 15000) -> bool:
    """Wait for password input, switching from passwordless OTP screens when presented."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    last_click_at = 0.0

    while time.monotonic() < deadline:
        try:
            if await pass_input.is_visible(timeout=350):
                return True
        except Exception:
            pass

        if await detect_block_or_captcha(page):
            return False

        url_lower = (page.url or "").lower()
        is_otp_screen = (
            "/passwordless-login" in url_lower or "/verify-otp" in url_lower
        )
        now = time.monotonic()
        if (now - last_click_at) >= 2.5:
            matched = await click_first_visible(
                page,
                PASSWORD_SWITCH_SELECTORS,
                timeout_ms=250,
                post_wait_ms=1200,
            )
            if not matched and is_otp_screen:
                matched = await _click_password_switch_fallback_dom(page)
                if matched:
                    await page.wait_for_timeout(1200)
            if matched:
                last_click_at = time.monotonic()
                screen_label = "OTP ekranından" if is_otp_screen else "giriş ekranından"
                print(f"[Zara] {screen_label} şifre ile girişe geçildi ({matched}).")
                try:
                    await page.wait_for_load_state("networkidle", timeout=3000)
                except Exception:
                    pass
                continue

        await page.wait_for_timeout(350)

    try:
        return await pass_input.is_visible(timeout=500)
    except Exception:
        return False


async def _wait_for_login_redirect(page: Page, timeout_ms: int = 12000) -> bool:
    """Wait for Zara OAuth redirect to complete after submitting credentials."""
    deadline = time.monotonic() + (timeout_ms / 1000.0)
    while time.monotonic() < deadline:
        url = (page.url or "").lower()
        if "www.zara.com/tr/tr" in url and "logon" not in url and "login" not in url:
            await page.wait_for_timeout(1500)
            return True
        if await has_block_or_captcha(page):
            return False
        await page.wait_for_timeout(500)
    return False


async def ensure_zara_login(context: BrowserContext, page: Page) -> bool:
    """Verify Zara session on wishlist or perform login via home -> logon."""
    monitor = _ZaraNetworkMonitor(page, capture_details=True)
    try:
        nav_ok = False
        for attempt in range(1, 3):
            try:
                await safe_goto(page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
                nav_ok = True
                break
            except Exception as nav_exc:
                if attempt < 2:
                    print(
                        f"[UYARI] Zara başlangıç sayfası açılamadı ({nav_exc}); "
                        "4 sn sonra yeniden deneniyor..."
                    )
                    await asyncio.sleep(4)
                else:
                    raise

        if not nav_ok:
            return False

        await page.wait_for_timeout(2000)
        await handle_country_and_cookies(page)

        if "/tr/tr" not in (page.url or "").lower():
            monitor.reset_cycle(capture_details=True)
            await safe_goto(page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
            await page.wait_for_timeout(2000)
            await handle_country_and_cookies(page)

        state = await _wait_for_zara_wishlist_ready(page, monitor=monitor, timeout_ms=12000)
        diag = await page_diagnostics(page)
        print(
            f"[Zara] İlk sayfa kontrolü -> {diag} | tr={state['is_tr_store']} "
            f"wishlist={state['is_wishlist_url']} urun_link={state['total_product_links']} "
            f"login_form={state['has_login_form']} login_cta={state['has_login_cta_in_main']}"
        )
        if state["total_product_links"] == 0:
            print(f"[Zara] DOM teşhis -> {await _zara_dom_diagnostics(page)}")
            print(f"[Zara] Ağ teşhis ({len(monitor.logs)} yanıt) -> {monitor.logs}")

        api_auth_failed = monitor.has_auth_failure()
        if api_auth_failed:
            print(
                "[UYARI] Zara wishlist/OAuth API reddedildi "
                f"({monitor.auth_failures}); kayıtlı oturum geçersiz sayılıyor."
            )
            clear_session_valid_marker("zara")

        if not api_auth_failed and await _is_zara_session_active(page, state):
            print("[Zara] ✅ Kayıtlı oturum aktif, doğrudan favorilere girildi.")
            await save_store_session(context, "zara", mark_valid=True)
            return True

        clear_session_valid_marker("zara")
    except Exception as exc:
        print(f"[HATA] Zara başlangıç oturum kontrolü hatası: {exc}")
        return False
    finally:
        monitor.stop()

    if not COMMON_EMAIL or not COMMON_PASSWORD:
        print("[HATA] COMMON_EMAIL veya COMMON_PASSWORD eksik.")
        return False

    print("[Zara] Oturum kapalı, süresi dolmuş çerezler temizlenip otomatik giriş başlatılıyor...")
    await _clear_stale_session_state(context, page)
    post_monitor = _ZaraNetworkMonitor(page, capture_details=True)
    try:
        await safe_goto(page, ZARA_HOME_URL, timeout_ms=35000, retries=2)
        await page.wait_for_timeout(2500)
        await handle_country_and_cookies(page)

        post_monitor.reset_cycle(capture_details=True)
        login_clicked = await click_first_visible(
            page,
            [
                "[data-qa-id='layout-desktop-layout-logon-action']",
                "a[href*='logon']",
                "a:has-text('GİRİŞ YAP')",
                "a:has-text('OTURUM AÇ')",
            ],
            timeout_ms=3000,
            post_wait_ms=2500,
        )
        if not login_clicked:
            await safe_goto(page, ZARA_LOGIN_URL, timeout_ms=35000, retries=2)
            await page.wait_for_timeout(3000)

        try:
            await page.wait_for_load_state("networkidle", timeout=6000)
        except Exception:
            pass
        await handle_country_and_cookies(page)

        block_reason = await detect_block_or_captcha(page)
        if block_reason:
            print(
                f"[HATA] Zara giriş sayfasında Captcha/WAF/Inditex HLP engeli çıktı "
                f"(neden={block_reason}) -> {await _safe_page_diagnostics(page)}"
            )
            print(
                f"[Zara] Giriş sayfası ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
            return False

        email_input = page.locator(
            "input[type='email']:visible, input[name='username']:visible, "
            "input[name='email']:visible, input[name='logonId']:visible, "
            "input[autocomplete='username']:visible, input[id*='email' i]:visible, "
            "input[aria-label*='e-posta' i]:visible, input[placeholder*='e-posta' i]:visible"
        ).first
        await email_input.wait_for(state="visible", timeout=15000)
        await human_type(email_input, COMMON_EMAIL)
        await page.wait_for_timeout(800)

        post_monitor.reset_cycle(capture_details=True)
        submitted_email = await click_first_visible(
            page,
            [
                "form button:has-text('DEVAM ET')",
                "form button:has-text('Devam et')",
                "form button:has-text('CONTINUE')",
                "form button[data-qa-action='submit']",
                "button.submit-button",
                "main form button[type='submit']",
                "button:has-text('DEVAM ET')",
                "button:has-text('CONTINUE')",
            ],
            timeout_ms=4000,
            post_wait_ms=3500,
        )
        if not submitted_email:
            print(
                f"[HATA] Zara e-posta devam butonu bulunamadı -> {await _safe_page_diagnostics(page)}"
            )
            return False

        try:
            await page.wait_for_load_state("networkidle", timeout=4000)
        except Exception:
            pass
        await handle_country_and_cookies(page)

        email_block_reason = await detect_block_or_captcha(page)
        if email_block_reason:
            print(
                f"[HATA] E-posta adımında Captcha/WAF veya 'Bir sorun oluştu' tetiklendi "
                f"(neden={email_block_reason}) -> {await _safe_page_diagnostics(page)}"
            )
            print(
                f"[Zara] E-posta adımı ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
            return False

        pass_input = page.locator(
            "input[type='password']:visible, input[name='password']:visible, "
            "input[autocomplete='current-password']:visible, "
            "input[aria-label*='parola' i]:visible, input[aria-label*='şifre' i]:visible, "
            "input[aria-label*='password' i]:visible"
        ).first
        switched_or_ready = await _switch_to_password_login(page, pass_input, timeout_ms=15000)

        post_switch_block = await detect_block_or_captcha(page)
        if post_switch_block:
            print(
                f"[HATA] Şifre ekranına geçişte Captcha/WAF veya 'Bir sorun oluştu' tetiklendi "
                f"(neden={post_switch_block}) -> {await _safe_page_diagnostics(page)}"
            )
            print(
                f"[Zara] Şifre geçişi ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
            return False

        if not switched_or_ready:
            await pass_input.wait_for(state="visible", timeout=10000)
        await human_type(pass_input, COMMON_PASSWORD)
        await page.wait_for_timeout(800)

        post_monitor.reset_cycle(capture_details=True)
        submitted_login = await click_first_visible(
            page,
            [
                "form button:has-text('OTURUM AÇ')",
                "form button:has-text('Oturum aç')",
                "form button:has-text('GİRİŞ YAP')",
                "form button:has-text('LOG IN')",
                "form button:has-text('DEVAM ET')",
                "form button[data-qa-action='submit']",
                "button.submit-button",
                "main form button[type='submit']",
                "button:has-text('OTURUM AÇ')",
                "button:has-text('GİRİŞ YAP')",
            ],
            timeout_ms=4000,
            post_wait_ms=2000,
        )
        if not submitted_login:
            print(
                f"[HATA] Zara şifre giriş butonu bulunamadı -> {await _safe_page_diagnostics(page)}"
            )
            return False

        await _wait_for_login_redirect(page, timeout_ms=15000)

        pwd_block_reason = await detect_block_or_captcha(page)
        if pwd_block_reason:
            print(
                f"[HATA] Şifre adımında Captcha/WAF veya 'Bir sorun oluştu' tetiklendi "
                f"(neden={pwd_block_reason}) -> {await _safe_page_diagnostics(page)}"
            )
            print(
                f"[Zara] Şifre adımı ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
            return False

        post_monitor.reset_cycle(capture_details=True)
        await safe_goto(page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
        await page.wait_for_timeout(2000)
        await handle_country_and_cookies(page)

        if "/tr/tr" not in (page.url or "").lower():
            post_monitor.reset_cycle(capture_details=True)
            await safe_goto(page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
            await page.wait_for_timeout(2000)
            await handle_country_and_cookies(page)

        post_state = await _wait_for_zara_wishlist_ready(
            page, monitor=post_monitor, timeout_ms=12000
        )
        if post_monitor.has_auth_failure() or not await _is_zara_session_active(page, post_state):
            print(
                f"[HATA] Zara girişi tamamlanamadı -> {await _safe_page_diagnostics(page)} | "
                f"auth_err={post_monitor.auth_failures}"
            )
            print(
                f"[Zara] Giriş sonrası ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
            return False

        print("[Zara] ✅ Otomatik giriş başarılı!")
        await save_store_session(context, "zara", mark_valid=True)
        return True
    except Exception as exc:
        print(f"[HATA] Zara login hatası: {exc} -> {await _safe_page_diagnostics(page)}")
        if post_monitor.logs:
            print(
                f"[Zara] Login hata ağ teşhis ({len(post_monitor.logs)} yanıt) -> {post_monitor.logs}"
            )
        return False
    finally:
        post_monitor.stop()


async def _extract_stock_and_discounted_items(page: Page) -> dict:
    """Return Zara wishlist totals and items that appear both in stock and discounted."""
    return await page.evaluate(
        """
        () => {
            const normLower = (s) => (s || "").replace(/İ/g, "i").toLowerCase().replace(/\\u0307/g, "");
            const results = [];
            const linksByUrl = new Map();
            const links = document.querySelectorAll('a[href*="-p"]');

            links.forEach(link => {
                const href = link.href || "";
                if (!/-p\\d{4,}\\.html($|\\?)/.test(href)) return;
                const canonical = href.split("?")[0];
                if (!linksByUrl.has(canonical)) {
                    linksByUrl.set(canonical, []);
                }
                linksByUrl.get(canonical).push(link);
            });

            let inStockCount = 0;

            linksByUrl.forEach((urlLinks, canonicalUrl) => {
                let card = null;
                let primaryHref = canonicalUrl;
                let name = "";

                for (const link of urlLinks) {
                    if (!primaryHref) primaryHref = link.href;
                    const candidateCard = link.closest(
                        'li, article, .product-grid-product, .product-grid-product-info, .product-detail-info'
                    ) || link.parentElement?.parentElement?.parentElement;
                    if (!card && candidateCard) card = candidateCard;

                    if (!name && candidateCard) {
                        const nameEl = candidateCard.querySelector(
                            '[data-qa-qualifier="product-detail-secondary-product-info-name"], ' +
                            '[data-qa-qualifier*="product-info-name"], ' +
                            '.product-grid-product-info__main-info a, h2, h3'
                        );
                        if (nameEl && nameEl.innerText.trim()) {
                            name = nameEl.innerText.trim();
                        }
                    }
                    if (!name && link.innerText && link.innerText.trim()) {
                        name = link.innerText.trim();
                    }
                    if (!name) {
                        const aria = link.getAttribute("aria-label") || link.getAttribute("title") || "";
                        if (aria.trim()) name = aria.trim();
                    }
                    if (!name) {
                        const img = link.querySelector("img[alt]");
                        if (img && (img.getAttribute("alt") || "").trim()) {
                            name = img.getAttribute("alt").trim();
                        }
                    }
                }

                if (!card) return;
                if (!name) {
                    const slugMatch = canonicalUrl.match(/\\/([^/]+)-p\\d+\\.html$/);
                    name = slugMatch ? slugMatch[1].replace(/-/g, " ").trim() : "Zara Ürün";
                }

                const cardText = normLower(card.innerText || "");
                const hasStock = !(
                    cardText.includes("tükendi") ||
                    cardText.includes("out of stock") ||
                    cardText.includes("benzer ürünler") ||
                    cardText.includes("coming soon")
                );
                if (!hasStock) return;
                inStockCount += 1;

                let oldPrice = "";
                let newPrice = "";
                const priceEls = card.querySelectorAll('.money-amount__main');
                if (priceEls.length > 0) {
                    const oldEl = card.querySelector('.price-old__amount .money-amount__main');
                    const newEl = card.querySelector('.price-current__amount .money-amount__main');
                    if (oldEl && newEl) {
                        oldPrice = oldEl.innerText.trim();
                        newPrice = newEl.innerText.trim();
                    } else if (priceEls.length >= 2) {
                        oldPrice = priceEls[0].innerText.trim();
                        newPrice = priceEls[1].innerText.trim();
                    } else {
                        newPrice = priceEls[0].innerText.trim();
                    }
                }

                const discountEl = card.querySelector('[class*="discount-percentage"], [class*="discount"]');
                const hasDiscount = (oldPrice !== "" && newPrice !== "" && oldPrice !== newPrice) || !!discountEl;

                if (hasStock && hasDiscount) {
                    results.push({ name, url: primaryHref, oldPrice, newPrice, hasDiscount: true });
                }
            });

            return { total: linksByUrl.size, in_stock: inStockCount, items: results };
        }
        """
    )


async def _open_and_check_tab(
    context: BrowserContext, product: dict, sem: asyncio.Semaphore
) -> tuple[str, dict | None]:
    """Open product page in a new tab (bounded by sem) and check category-aware Zara sizes."""
    async with sem:
        tab: Page | None = None
        try:
            tab = await context.new_page()
            await safe_goto(tab, product["url"], timeout_ms=35000, retries=2)
            try:
                await tab.locator(
                    "button.size-selector-sizes-size__button, li.size-selector-list__item, "
                    "button[data-qa-action*='size'], button:has-text('EKLE'), button:has-text('ADD')"
                ).first.wait_for(state="visible", timeout=6000)
            except Exception:
                await tab.wait_for_timeout(2000)

            if await has_block_or_captcha(tab):
                print(
                    f"  [UYARI] Ürün sekmesinde engel/CAPTCHA algılandı ({product.get('name', 'Ürün')})."
                )
                return "error", product

            try:
                add_btn = tab.locator("button:has-text('EKLE'), button:has-text('ADD')").first
                if await add_btn.is_visible(timeout=1200):
                    await add_btn.click()
                    await tab.wait_for_timeout(1000)
            except Exception:
                pass

            page_info = await tab.evaluate(
                """
                () => {
                    const normLower = (s) => (s || "").replace(/İ/g, "i").toLowerCase().replace(/\\u0307/g, "");
                    const allSizes = [];
                    const inStockSizes = [];
                    const titleEl = document.querySelector('h1.product-detail-info__header-name, h1');
                    const crumbEl = document.querySelector(
                        'nav[aria-label*="breadcrumb" i], .product-detail-breadcrumbs, [data-qa-qualifier*="breadcrumb"]'
                    );
                    const buttons = document.querySelectorAll(
                        'button.size-selector-sizes-size__button, li.size-selector-list__item, button[data-qa-action*="size"]'
                    );
                    buttons.forEach(btn => {
                        const rawTxt = (btn.innerText || "").trim();
                        const lowerTxt = normLower(rawTxt);
                        const qaAction = (btn.getAttribute("data-qa-action") || "").toLowerCase();
                        const cls = typeof btn.className === "string" ? btn.className.toLowerCase() : "";
                        let sizeName = rawTxt.split("\\n")[0].trim().toUpperCase();
                        const lbl = btn.querySelector(".size-selector-sizes-size__label-content");
                        if (lbl && lbl.innerText.trim()) {
                            sizeName = lbl.innerText.trim().toUpperCase();
                        }
                        if (sizeName) {
                            allSizes.push(sizeName);
                        }
                        const isOut = lowerTxt.includes("tükendi") || lowerTxt.includes("benzer") ||
                                      lowerTxt.includes("coming soon") || btn.hasAttribute("disabled") ||
                                      btn.getAttribute("aria-disabled") === "true" ||
                                      qaAction === "size-out-of-stock" ||
                                      cls.includes("out-of-stock");
                        if (!isOut && sizeName) {
                            inStockSizes.push(sizeName);
                        }
                    });
                    return {
                        name: titleEl ? titleEl.innerText.trim() : "",
                        url: window.location.href || "",
                        breadcrumb: crumbEl ? crumbEl.innerText.trim() : "",
                        allSizes: [...new Set(allSizes)],
                        inStockSizes: [...new Set(inStockSizes)],
                    };
                }
                """
            ) or {}

            category, _targets, sizes = resolve_product_sizes(
                "zara",
                name=page_info.get("name") or product.get("name", ""),
                url=page_info.get("url") or product.get("url", ""),
                breadcrumb=page_info.get("breadcrumb", ""),
                all_sizes=page_info.get("allSizes", []),
                in_stock_sizes=page_info.get("inStockSizes", []),
            )

            if sizes:
                item = dict(product)
                item["available_sizes"] = sizes
                cat_label = CATEGORY_LABELS_TR.get(category, category)
                print(
                    f"  ✅ {item['name']} [{cat_label}] -> Hedef Bedenler: {', '.join(sizes)}"
                )
                return "match", item
            return "ok", None
        except Exception as exc:
            print(f"  [HATA] Sekme tarama hatası ({product.get('name', 'Ürün')}): {exc}")
            return "error", product
        finally:
            if tab is not None:
                try:
                    if not tab.is_closed():
                        await tab.close()
                except Exception:
                    pass


async def _recycle_favorites_page(
    context: BrowserContext,
    old_page: Page | None,
    old_monitor: _ZaraNetworkMonitor | None,
    capture_details: bool = False,
) -> tuple[Page, _ZaraNetworkMonitor]:
    """Close old wishlist tab and open a fresh one to keep Chromium memory stable over 6h runs."""
    if old_monitor is not None:
        old_monitor.stop()
    if old_page is not None:
        try:
            if not old_page.is_closed():
                await old_page.close()
        except Exception:
            pass
    new_page = await context.new_page()
    new_monitor = _ZaraNetworkMonitor(new_page, capture_details=capture_details)
    return new_page, new_monitor


async def _restart_zara_session(
    active_context: BrowserContext,
    owned_browser,
    owned_playwright,
    favorites_page: Page | None,
    loop_monitor: _ZaraNetworkMonitor | None,
    preserve_state: bool = True,
):
    """Tear down a wedged/closed Zara browser context and launch a fresh one from saved storage_state."""
    if loop_monitor is not None:
        loop_monitor.stop()
    await _close_stray_tabs(active_context, None)
    if favorites_page is not None:
        try:
            if not favorites_page.is_closed():
                await asyncio.wait_for(favorites_page.close(), timeout=5)
        except Exception:
            pass

    if preserve_state:
        try:
            await asyncio.wait_for(
                save_store_session(active_context, "zara", mark_valid=False),
                timeout=5,
            )
        except Exception:
            pass

    browser_to_close = owned_browser if owned_browser is not None else getattr(active_context, "browser", None)
    try:
        await asyncio.wait_for(active_context.close(), timeout=5)
    except Exception:
        pass
    if browser_to_close is not None:
        try:
            await asyncio.wait_for(browser_to_close.close(), timeout=5)
        except Exception:
            pass
    if owned_playwright is not None:
        try:
            await asyncio.wait_for(owned_playwright.stop(), timeout=5)
        except Exception:
            pass

    from patchright.async_api import async_playwright
    from core.browser import launch_store_browser

    new_pw = await async_playwright().start()
    try:
        new_browser, new_context = await launch_store_browser(new_pw, "zara")
    except Exception:
        try:
            await new_pw.stop()
        except Exception:
            pass
        raise

    new_page = await new_context.new_page()
    new_monitor = _ZaraNetworkMonitor(new_page, capture_details=False)
    return new_pw, new_browser, new_context, new_page, new_monitor


async def _run_zara_cycle(
    context: BrowserContext,
    favorites_page: Page,
    loop_monitor: _ZaraNetworkMonitor,
    notifier: StockWaveNotifier,
    sem: asyncio.Semaphore,
    cycle: int,
    state_bag: dict,
) -> tuple[str, Page, _ZaraNetworkMonitor]:
    """Execute one bounded Zara wishlist poll + concurrent size verification cycle."""
    needs_recycle = (
        favorites_page.is_closed()
        or (cycle > 1 and cycle % PAGE_RECYCLE_INTERVAL_CYCLES == 0)
    )
    if needs_recycle:
        print(f"[Zara] Bellek temizliği için favori sekmesi yenileniyor (Tur #{cycle})...")
        favorites_page, loop_monitor = await _recycle_favorites_page(
            context, favorites_page, loop_monitor, capture_details=False
        )
        await safe_goto(favorites_page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
    elif cycle > 1:
        if not await safe_reload_or_goto(favorites_page, ZARA_FAVORITES_URL, timeout_ms=35000):
            return "reload_failed", favorites_page, loop_monitor

    await _wait_for_zara_wishlist_ready(
        favorites_page, monitor=loop_monitor, timeout_ms=10000
    )
    await handle_country_and_cookies(favorites_page)

    if await has_block_or_captcha(favorites_page):
        return "blocked", favorites_page, loop_monitor

    current_url = (favorites_page.url or "").lower()
    if (
        "logon" in current_url
        or "login" in current_url
        or "account.zara.com" in current_url
        or loop_monitor.has_auth_failure()
    ):
        print(
            "[UYARI] Zara oturumu düştü "
            f"(url={current_url}, auth_err={loop_monitor.auth_failures}), yeniden giriş deneniyor..."
        )
        clear_session_valid_marker("zara")
        if not await ensure_zara_login(context, favorites_page):
            return "fatal_auth", favorites_page, loop_monitor
        state_bag["last_session_save"] = time.time()
        return "relogged", favorites_page, loop_monitor

    if "/tr/tr" not in current_url or not any(
        k in current_url for k in ("wishlist", "lists", "saved")
    ):
        print("[UYARI] Zara favori sayfası dışına çıkıldığı algılandı, favorilere dönülüyor...")
        await safe_goto(favorites_page, ZARA_FAVORITES_URL, timeout_ms=35000, retries=2)
        await _wait_for_zara_wishlist_ready(
            favorites_page, monitor=loop_monitor, timeout_ms=10000
        )
        await handle_country_and_cookies(favorites_page)
        current_url = (favorites_page.url or "").lower()
        if (
            "logon" in current_url
            or "login" in current_url
            or "account.zara.com" in current_url
            or loop_monitor.has_auth_failure()
        ):
            print("[UYARI] Zara oturumu düştü, yeniden giriş deneniyor...")
            clear_session_valid_marker("zara")
            if not await ensure_zara_login(context, favorites_page):
                return "fatal_auth", favorites_page, loop_monitor
            state_bag["last_session_save"] = time.time()
            return "relogged", favorites_page, loop_monitor

    await scroll_page_to_bottom(favorites_page)

    extracted = await _extract_stock_and_discounted_items(favorites_page)
    total = extracted.get("total", 0)
    in_stock = extracted.get("in_stock", 0)
    candidates = extracted.get("items", [])
    print(
        f"[Zara] Favorilerde toplam {total} ürün tarandı "
        f"(stokta: {in_stock}, stokta+indirimde: {len(candidates)})."
    )
    if cycle in (1, 2) and total == 0:
        print(f"[Zara] Tur #{cycle} DOM teşhis -> {await _zara_dom_diagnostics(favorites_page)}")
        print(
            f"[Zara] Tur #{cycle} Ağ teşhis ({len(loop_monitor.logs)} yanıt) -> {loop_monitor.logs}"
        )

    if total == 0:
        loop_state = await _inspect_zara_page(favorites_page)
        if (
            loop_state["has_login_url"]
            or loop_state["has_login_form"]
            or loop_state["has_login_cta_in_main"]
            or loop_monitor.has_auth_failure()
        ):
            print(
                "[UYARI] Zara oturumu sayfa içinde düştü "
                "(login_cta/form/API reddi algılandı), yeniden giriş deneniyor..."
            )
            clear_session_valid_marker("zara")
            if not await ensure_zara_login(context, favorites_page):
                return "fatal_auth", favorites_page, loop_monitor
            state_bag["last_session_save"] = time.time()
            return "relogged", favorites_page, loop_monitor

        if loop_monitor.has_wishlist_server_error():
            print(
                f"[UYARI] Zara wishlist API sunucu hatası ({loop_monitor.api_server_errors}); "
                "yanlış 'stok tükendi' bildirimi önleniyor."
            )
            return "server_error", favorites_page, loop_monitor

        state_bag["consecutive_empty_cycles"] += 1
        if (
            state_bag["had_products_before"]
            and state_bag["consecutive_empty_cycles"] < 2
            and not loop_state["has_empty_wishlist_text"]
        ):
            print(
                "[UYARI] Favori listesi geçici olarak 0 ürün döndü; "
                "yanlış 'stok tükendi' bildirimi atlanıyor, sonraki tur doğrulanacak."
            )
            return "empty_retry", favorites_page, loop_monitor
    else:
        state_bag["had_products_before"] = True
        state_bag["consecutive_empty_cycles"] = 0

    matched_items: list[dict] = []
    errored_urls: set[str] = set()
    errored_tabs = 0
    if candidates:
        results = await asyncio.gather(
            *[_open_and_check_tab(context, prod, sem) for prod in candidates],
            return_exceptions=True,
        )
        for prod, res in zip(candidates, results):
            if isinstance(res, Exception):
                errored_tabs += 1
                if prod.get("url"):
                    errored_urls.add(prod["url"])
            else:
                status, item = res
                if status == "match" and item is not None:
                    matched_items.append(item)
                elif status == "error":
                    errored_tabs += 1
                    if prod.get("url"):
                        errored_urls.add(prod["url"])

    if candidates and errored_tabs == len(candidates):
        print(
            "[UYARI] Zara tüm ürün sekmeleri hata verdi; yanlış 'Stok Tükendi' "
            "önlemek için bildirim değerlendirmesi atlandı."
        )
    else:
        notifier.process_cycle(matched_items, uncertain_urls=errored_urls)

    now = time.time()
    if (now - state_bag["last_session_save"]) >= SESSION_SAVE_INTERVAL_SECONDS and (
        total > 0 or loop_monitor.wishlist_api_succeeded()
    ):
        await save_store_session(context, "zara", mark_valid=True)
        state_bag["last_session_save"] = now

    return "ok", favorites_page, loop_monitor


async def run_zara_loop(context: BrowserContext, max_run_minutes: int) -> bool:
    """Run Zara wishlist polling loop with per-cycle timeout, live browser recovery, and 30s cadence."""
    active_context = context
    owned_browser = None
    owned_playwright = None
    favorites_page = await active_context.new_page()

    try:
        logged_in = await asyncio.wait_for(
            ensure_zara_login(active_context, favorites_page),
            timeout=CYCLE_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError:
        print(
            f"[HATA] Zara başlangıç girişi {CYCLE_TIMEOUT_SECONDS} sn zaman aşımına uğradı."
        )
        logged_in = False

    if not logged_in:
        await notify_error_with_screenshot(
            favorites_page,
            "zara",
            "startup_login_failed",
            "🚨 Zara oturumu açılamadı (OAuth süresi dolmuş veya WAF/Captcha engeli). "
            "Yerelde 'python export_session.py --store zara --upload-secret' (giris_zara.bat) ile "
            "ZARA_STORAGE_STATE secret'ını yenileyin.",
            text_sender=send_telegram_message,
        )
        try:
            if not favorites_page.is_closed():
                await favorites_page.close()
        except Exception:
            pass
        return False

    notifier = StockWaveNotifier("ZARA")
    start_time = time.time()
    max_seconds = max_run_minutes * 60 if max_run_minutes > 0 else float("inf")
    cycle = 0
    consecutive_errors = 0
    consecutive_transport_errors = 0
    state_bag = {
        "last_session_save": start_time,
        "consecutive_empty_cycles": 0,
        "had_products_before": False,
    }
    sem = asyncio.Semaphore(ZARA_TAB_CONCURRENCY)
    loop_monitor = _ZaraNetworkMonitor(favorites_page, capture_details=True)
    completed_ok = False

    async def _sleep_bounded(desired: float) -> bool:
        """Sleep up to desired seconds without exceeding remaining budget; return False if budget ended."""
        remaining = max_seconds - (time.time() - start_time)
        sleep_s = _bounded_sleep_seconds(desired, remaining)
        if sleep_s <= 0:
            return False
        await asyncio.sleep(sleep_s)
        return (time.time() - start_time) < max_seconds

    async def _attempt_live_browser_restart(reason: str) -> bool:
        """Restart browser+context preserving saved storage_state and re-verify Zara session."""
        nonlocal active_context, owned_browser, owned_playwright, favorites_page, loop_monitor
        nonlocal consecutive_transport_errors, consecutive_errors
        print(
            f"[UYARI] Zara tarayıcı/proxy oturumu canlı olarak yeniden başlatılıyor ({reason})..."
        )
        try:
            (
                owned_playwright,
                owned_browser,
                active_context,
                favorites_page,
                loop_monitor,
            ) = await _restart_zara_session(
                active_context,
                owned_browser,
                owned_playwright,
                favorites_page,
                loop_monitor,
                preserve_state=state_bag["had_products_before"],
            )
            re_ok = await asyncio.wait_for(
                ensure_zara_login(active_context, favorites_page),
                timeout=CYCLE_TIMEOUT_SECONDS,
            )
            if not re_ok:
                print("[HATA] Zara canlı yeniden başlatma sonrası oturum doğrulanamadı.")
                return False
            state_bag["last_session_save"] = time.time()
            consecutive_transport_errors = 0
            consecutive_errors = 0
            print("[Zara] ✅ Tarayıcı ve oturum canlı olarak kurtarıldı, taramaya devam ediliyor.")
            return True
        except Exception as restart_exc:
            print(f"[HATA] Zara canlı tarayıcı yeniden başlatma başarısız: {restart_exc}")
            return False

    try:
        while (time.time() - start_time) < max_seconds:
            cycle += 1
            cycle_start = time.time()
            loop_monitor.reset_cycle(capture_details=(cycle <= 2))
            print(f"\n[ZARA — Tur #{cycle}] Favoriler yenileniyor...")

            outcome = "error"
            try:
                outcome, favorites_page, loop_monitor = await asyncio.wait_for(
                    _run_zara_cycle(
                        active_context,
                        favorites_page,
                        loop_monitor,
                        notifier,
                        sem,
                        cycle,
                        state_bag,
                    ),
                    timeout=CYCLE_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                consecutive_errors += 1
                consecutive_transport_errors += 1
                print(
                    f"[HATA] Zara tur #{cycle} {CYCLE_TIMEOUT_SECONDS} sn zaman aşımına uğradı "
                    f"(ardışık hata: {consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}, "
                    f"taşıma/timeout: {consecutive_transport_errors}/{BROWSER_RESTART_ERROR_THRESHOLD})."
                )
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await notify_error_with_screenshot(
                        favorites_page,
                        "zara",
                        "max_timeouts",
                        "🚨 Zara takip botu ardışık zaman aşımı/proxy hataları nedeniyle durdu.",
                        text_sender=send_telegram_message,
                    )
                    return False
                if consecutive_transport_errors >= BROWSER_RESTART_ERROR_THRESHOLD:
                    restarted = await _attempt_live_browser_restart("ardışık 3 tur timeout")
                    if not restarted:
                        if not await _sleep_bounded(ERROR_COOLDOWN):
                            break
                    continue
                try:
                    favorites_page, loop_monitor = await asyncio.wait_for(
                        _recycle_favorites_page(
                            active_context, favorites_page, loop_monitor, capture_details=False
                        ),
                        timeout=15,
                    )
                except Exception:
                    await _attempt_live_browser_restart("timeout sonrası sekme yenileme hatası")
                if not await _sleep_bounded(REFRESH_INTERVAL):
                    break
                continue
            except Exception as exc:
                consecutive_errors += 1
                is_transport = _is_transport_or_closed_error(exc)
                if is_transport:
                    consecutive_transport_errors += 1
                print(
                    f"[HATA] Zara tur #{cycle} beklenmeyen hata "
                    f"(ardışık: {consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}): {exc}"
                )
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await notify_error_with_screenshot(
                        favorites_page,
                        "zara",
                        "max_errors",
                        "🚨 Zara takip botu ardışık hatalar nedeniyle durdu (proxy veya sayfa hatası).",
                        text_sender=send_telegram_message,
                    )
                    return False

                browser_obj = getattr(active_context, "browser", None)
                browser_dead = bool(
                    browser_obj is not None
                    and hasattr(browser_obj, "is_connected")
                    and not browser_obj.is_connected()
                )
                if browser_dead or consecutive_transport_errors >= BROWSER_RESTART_ERROR_THRESHOLD:
                    restarted = await _attempt_live_browser_restart(
                        "tarayıcı bağlantısı koptu" if browser_dead else "ardışık 3 taşıma/TargetClosed hatası"
                    )
                    if not restarted:
                        if not await _sleep_bounded(ERROR_COOLDOWN):
                            break
                    continue

                if consecutive_errors % 3 == 0 or favorites_page.is_closed():
                    try:
                        favorites_page, loop_monitor = await _recycle_favorites_page(
                            active_context, favorites_page, loop_monitor, capture_details=False
                        )
                    except Exception as recycle_exc:
                        print(f"[HATA] Zara sekmesi yenilenemedi: {recycle_exc}")
                        await _attempt_live_browser_restart("sekme yenileme başarısız")
                desired_wait = ERROR_COOLDOWN if consecutive_errors >= 3 else REFRESH_INTERVAL
                if not await _sleep_bounded(desired_wait):
                    break
                continue
            finally:
                await _close_stray_tabs(active_context, favorites_page)

            if outcome == "fatal_auth":
                await notify_error_with_screenshot(
                    favorites_page,
                    "zara",
                    "fatal_auth",
                    "🚨 Zara oturumu düştü ve yenilenemedi. "
                    "Yerelde giris_zara.bat ile ZARA_STORAGE_STATE secret'ını yenileyin.",
                    text_sender=send_telegram_message,
                )
                return False

            if outcome == "reload_failed":
                consecutive_errors += 1
                consecutive_transport_errors += 1
                print(
                    f"[UYARI] Zara sayfa yenileme başarısız "
                    f"(ardışık hata: {consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}, "
                    f"taşıma: {consecutive_transport_errors}/{BROWSER_RESTART_ERROR_THRESHOLD})."
                )
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await notify_error_with_screenshot(
                        favorites_page,
                        "zara",
                        "max_reload_failures",
                        "🚨 Zara takip botu ardışık bağlantı/proxy hataları nedeniyle durdu.",
                        text_sender=send_telegram_message,
                    )
                    return False
                if consecutive_transport_errors >= BROWSER_RESTART_ERROR_THRESHOLD:
                    restarted = await _attempt_live_browser_restart("ardışık 3 sayfa yenileme hatası")
                    if not restarted:
                        if not await _sleep_bounded(ERROR_COOLDOWN):
                            break
                    continue
                desired_wait = ERROR_COOLDOWN if consecutive_errors >= 3 else REFRESH_INTERVAL
                if not await _sleep_bounded(desired_wait):
                    break
                continue

            if outcome == "blocked":
                consecutive_errors += 1
                consecutive_transport_errors = 0
                print(
                    f"[UYARI] Zara geçici engeli/CAPTCHA algılandı "
                    f"({consecutive_errors}/{MAX_CONSECUTIVE_ERRORS}), {ERROR_COOLDOWN} sn bekleniyor..."
                )
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await notify_error_with_screenshot(
                        favorites_page,
                        "zara",
                        "persistent_block",
                        "🚨 Zara takip botunda sürekli WAF/CAPTCHA engeli algılandı; çalışma durduruldu.",
                        text_sender=send_telegram_message,
                    )
                    return False
                if not await _sleep_bounded(ERROR_COOLDOWN):
                    break
                continue

            if outcome == "server_error":
                consecutive_errors += 1
                if consecutive_errors >= MAX_CONSECUTIVE_ERRORS:
                    await notify_error_with_screenshot(
                        favorites_page,
                        "zara",
                        "server_error",
                        "🚨 Zara wishlist API sürekli sunucu hatası döndürdüğü için çalışma durduruldu.",
                        text_sender=send_telegram_message,
                    )
                    return False
                if not await _sleep_bounded(REFRESH_INTERVAL):
                    break
                continue

            if outcome == "relogged":
                consecutive_errors = 0
                consecutive_transport_errors = 0
                continue

            if outcome == "empty_retry":
                consecutive_errors = 0
                consecutive_transport_errors = 0
                if not await _sleep_bounded(REFRESH_INTERVAL):
                    break
                continue

            # outcome == "ok"
            consecutive_errors = 0
            consecutive_transport_errors = 0

            cycle_elapsed = time.time() - cycle_start
            sleep_for = _compute_cycle_sleep(cycle_elapsed)
            remaining = max_seconds - (time.time() - start_time)
            if remaining <= sleep_for:
                break

            print(
                f"[Zara] Tarama tamamlandı ({cycle_elapsed:.1f} sn). "
                f"{sleep_for:.1f} sn bekleniyor..."
            )
            await asyncio.sleep(sleep_for)

        completed_ok = True
    finally:
        loop_monitor.stop()
        await _close_stray_tabs(active_context, favorites_page)
        try:
            if not favorites_page.is_closed():
                await asyncio.wait_for(favorites_page.close(), timeout=5)
        except Exception:
            pass
        if owned_browser is not None:
            if completed_ok:
                await save_store_session(active_context, "zara", mark_valid=True)
            try:
                await asyncio.wait_for(active_context.close(), timeout=5)
            except Exception:
                pass
            try:
                await asyncio.wait_for(owned_browser.close(), timeout=5)
            except Exception:
                pass
            if owned_playwright is not None:
                try:
                    await asyncio.wait_for(owned_playwright.stop(), timeout=5)
                except Exception:
                    pass

    return True
