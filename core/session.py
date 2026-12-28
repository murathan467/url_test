import json
import os
from urllib.parse import urlparse
from patchright.async_api import BrowserContext
from config import SCRIPT_DIR, get_storage_state_path

SESSION_CACHE_DIR = os.path.join(SCRIPT_DIR, ".session_cache")

# Oturum dosyasında tutulacak mağaza alan adları (alt alan adları dahil).
# Listede olmayan mağazalar için filtre uygulanmaz.
STORE_SESSION_DOMAINS: dict[str, tuple[str, ...]] = {
    "mango": ("mango.com",),
    "zara": ("zara.com", "inditex.com"),
    "oxxo": ("oxxo.com.tr",),
}

# Tek bir localStorage kaydı bundan büyükse (ör. dil/çeviri önbelleği) kaydedilmez.
MAX_LOCAL_STORAGE_ITEM_BYTES = 64 * 1024


def _host_matches(host: str, domains: tuple[str, ...]) -> bool:
    host = (host or "").lower().lstrip(".")
    return any(host == d or host.endswith("." + d) for d in domains)


def filter_storage_state(state: dict, store_name: str) -> tuple[dict, dict]:
    """Keep only store-domain cookies/origins and drop oversized localStorage items."""
    domains = STORE_SESSION_DOMAINS.get(store_name.lower())
    stats = {"cookies_dropped": 0, "origins_dropped": 0, "items_dropped": 0}
    cookies = state.get("cookies") or []
    origins = state.get("origins") or []

    if domains:
        kept_cookies = [c for c in cookies if _host_matches(str(c.get("domain", "")), domains)]
        stats["cookies_dropped"] = len(cookies) - len(kept_cookies)
        cookies = kept_cookies

        kept_origins = [
            o for o in origins
            if _host_matches(urlparse(str(o.get("origin", ""))).hostname or "", domains)
        ]
        stats["origins_dropped"] = len(origins) - len(kept_origins)
        origins = kept_origins

    cleaned_origins = []
    for origin in origins:
        items = origin.get("localStorage") or []
        kept_items = [
            it for it in items
            if len(str(it.get("value", "")).encode("utf-8")) <= MAX_LOCAL_STORAGE_ITEM_BYTES
        ]
        stats["items_dropped"] += len(items) - len(kept_items)
        cleaned_origins.append({**origin, "localStorage": kept_items})

    return {**state, "cookies": cookies, "origins": cleaned_origins}, stats


def _compact_storage_state_file(state_path: str, store_name: str) -> None:
    """Rewrite the saved storage_state file with the store filter applied (atomic replace)."""
    try:
        before = os.path.getsize(state_path)
        with open(state_path, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            return
        filtered, stats = filter_storage_state(state, store_name)
        if not any(stats.values()):
            return
        tmp_path = state_path + ".tmp"
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(filtered, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp_path, state_path)
        after = os.path.getsize(state_path)
        print(
            f"[{store_name.upper()}] Oturum dosyası temizlendi: {before // 1024} KB -> {after // 1024} KB "
            f"(çerez -{stats['cookies_dropped']}, origin -{stats['origins_dropped']}, "
            f"büyük localStorage kaydı -{stats['items_dropped']})"
        )
    except Exception as exc:
        print(f"[UYARI] Oturum dosyası filtrelenemedi ({store_name}), ham hali korunuyor: {exc}")


def get_session_valid_marker_path(store_name: str) -> str:
    """Return the valid-session marker file path for the given store."""
    return os.path.join(SESSION_CACHE_DIR, f"{store_name.lower()}.valid")


def clear_session_valid_marker(store_name: str) -> None:
    """Remove the valid-session marker if present."""
    marker_path = get_session_valid_marker_path(store_name)
    try:
        if os.path.exists(marker_path):
            os.remove(marker_path)
    except OSError as exc:
        print(f"[UYARI] Oturum işaretçisi silinemedi ({store_name}): {exc}")


def mark_session_valid(store_name: str) -> None:
    """Write a valid-session marker after login/session verification succeeds."""
    marker_path = get_session_valid_marker_path(store_name)
    os.makedirs(SESSION_CACHE_DIR, exist_ok=True)
    with open(marker_path, "w", encoding="utf-8") as f:
        f.write("ok\n")


def has_valid_session_marker(store_name: str) -> bool:
    """Return True if the store has a valid-session marker file."""
    return os.path.isfile(get_session_valid_marker_path(store_name))


async def save_store_session(
    context: BrowserContext, store_name: str, mark_valid: bool = True
) -> bool:
    """Persist current browser cookies and localStorage to <store>_storage_state.json."""
    state_path = get_storage_state_path(store_name)
    try:
        await context.storage_state(path=state_path)
        _compact_storage_state_file(state_path, store_name)
        if mark_valid:
            mark_session_valid(store_name)
        print(f"[{store_name.upper()}] Güncel oturum (cookies + localStorage) kaydedildi.")
        return True
    except Exception as exc:
        print(f"[HATA] Oturum kaydedilemedi ({store_name}): {exc}")
        return False
