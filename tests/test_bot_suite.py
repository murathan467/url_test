import asyncio
import io
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest.mock import AsyncMock, patch

from config import SCRIPT_DIR
import core.browser as core_browser
from core.browser import (
    _load_valid_storage_state,
    _mask_proxy_server,
    compute_cycle_sleep,
    get_proxy_config,
    is_target_closed_error,
    launch_store_browser,
    relaunch_store_browser,
)
from core.notifier import StockWaveNotifier, _split_message
from core.session import (
    clear_session_valid_marker,
    has_valid_session_marker,
    mark_session_valid,
    save_store_session,
)
from export_session import _verify_favorites_page
from main_bot import _run_store
import mango.mango_bot as mango_bot
from mango.mango_bot import _has_mango_api_auth_failure, _norm_fold as mango_norm
import oxxo.oxxo_bot as oxxo_bot
from oxxo.oxxo_bot import _norm_fold as oxxo_norm
from zara.zara_bot import _ZaraNetworkMonitor, _normalize_tr_lower


def _extract_workflow_script(workflow_rel_path: str) -> str:
    """Extract the JS `script: |` block from an actions/github-script workflow file."""
    path = os.path.join(SCRIPT_DIR, workflow_rel_path)
    with open(path, "r", encoding="utf-8") as f:
        lines = f.readlines()

    script_lines: list[str] = []
    in_script = False
    base_indent: int | None = None
    for line in lines:
        if not in_script:
            if re.match(r"^\s*script:\s*\|\s*$", line):
                in_script = True
            continue
        if line.strip() == "":
            script_lines.append("")
            continue
        indent = len(line) - len(line.lstrip(" "))
        if base_indent is None:
            base_indent = indent
        if indent < base_indent:
            break
        script_lines.append(line[base_indent:].rstrip("\r\n"))
    return "\n".join(script_lines)


class TestCoreBrowser(unittest.TestCase):
    def test_get_proxy_config_parses_and_unquotes(self):
        with patch.dict(
            os.environ,
            {"HOME_PROXY_URL": "http://user%401:p%40ss%3Aword@100.64.0.10:8888"},
            clear=False,
        ):
            cfg = get_proxy_config()
            self.assertEqual(
                cfg,
                {
                    "server": "http://100.64.0.10:8888",
                    "username": "user@1",
                    "password": "p@ss:word",
                },
            )

    def test_get_proxy_config_without_port_and_empty(self):
        with patch.dict(os.environ, {"HOME_PROXY_URL": "http://proxy.example.ts.net"}, clear=False):
            self.assertEqual(get_proxy_config(), {"server": "http://proxy.example.ts.net"})
        with patch.dict(os.environ, {"HOME_PROXY_URL": ""}, clear=False):
            self.assertIsNone(get_proxy_config())
        with patch.dict(os.environ, {"HOME_PROXY_URL": "not-a-url"}, clear=False):
            self.assertIsNone(get_proxy_config())

    def test_get_proxy_config_rejects_invalid_scheme_and_malformed_port(self):
        for bad_url in (
            "ftp://100.64.0.10:8888",
            "http://100.64.0.10:notaport",
            "http://100.64.0.10:99999",
            "http://:8888",
        ):
            with patch.dict(os.environ, {"HOME_PROXY_URL": bad_url}, clear=False):
                self.assertIsNone(get_proxy_config(), msg=f"Should reject {bad_url}")

        with patch.dict(
            os.environ,
            {"HOME_PROXY_URL": "socks5://[fd7a:115c:a1e0::1]:1080"},
            clear=False,
        ):
            self.assertEqual(
                get_proxy_config(),
                {"server": "socks5://[fd7a:115c:a1e0::1]:1080"},
            )

    def test_mask_proxy_server_hides_middle_octets(self):
        masked = _mask_proxy_server("http://100.106.95.97:8888")
        self.assertEqual(masked, "http://100.x.x.97:8888")
        self.assertNotIn("106", masked)
        self.assertNotIn("95", masked)

        # Credentials, MagicDNS hostnames, IPv6, and malformed ports must never leak
        masked_cred = _mask_proxy_server("http://secretuser:secretpass@100.106.95.97:8888")
        self.assertNotIn("secretuser", masked_cred)
        self.assertNotIn("secretpass", masked_cred)
        self.assertEqual(masked_cred, "http://100.x.x.97:8888")

        masked_host = _mask_proxy_server("http://murat-pc.tail12345.ts.net:8888")
        self.assertEqual(masked_host, "http://mu***:8888")
        self.assertNotIn("murat", masked_host)
        self.assertNotIn("tail12345", masked_host)

        masked_v6 = _mask_proxy_server("http://[fd7a:115c:a1e0::1]:8888")
        self.assertEqual(masked_v6, "http://[fd7a::***]:8888")
        self.assertNotIn("115c", masked_v6)

    def test_load_valid_storage_state(self):
        with tempfile.TemporaryDirectory() as td:
            valid = os.path.join(td, "ok.json")
            with open(valid, "w", encoding="utf-8") as f:
                f.write('{"cookies": [], "origins": []}')
            self.assertEqual(_load_valid_storage_state(valid), valid)

            bad = os.path.join(td, "bad.json")
            with open(bad, "w", encoding="utf-8") as f:
                f.write("not json")
            self.assertIsNone(_load_valid_storage_state(bad))

            empty = os.path.join(td, "empty.json")
            with open(empty, "w", encoding="utf-8") as f:
                f.write("")
            self.assertIsNone(_load_valid_storage_state(empty))

            wrong_shape = os.path.join(td, "wrong_shape.json")
            with open(wrong_shape, "w", encoding="utf-8") as f:
                f.write('{"cookies": null, "origins": []}')
            self.assertIsNone(_load_valid_storage_state(wrong_shape))

            wrong_origins = os.path.join(td, "wrong_origins.json")
            with open(wrong_origins, "w", encoding="utf-8") as f:
                f.write('{"cookies": [], "origins": "bad"}')
            self.assertIsNone(_load_valid_storage_state(wrong_origins))

            self.assertIsNone(_load_valid_storage_state(os.path.join(td, "missing.json")))

    def test_launch_store_browser_no_global_route_and_masked_log(self):
        class FakeContext:
            def __init__(self):
                self.route = AsyncMock()

        class FakeBrowser:
            def __init__(self):
                self.context = FakeContext()
                self.new_context_kwargs = None

            async def new_context(self, **kwargs):
                self.new_context_kwargs = kwargs
                return self.context

        class FakeChromium:
            def __init__(self):
                self.browser = FakeBrowser()

            async def launch(self, **kwargs):
                return self.browser

        class FakePlaywright:
            def __init__(self):
                self.chromium = FakeChromium()

        async def run():
            pw = FakePlaywright()
            buf = io.StringIO()
            with patch.dict(
                os.environ,
                {"HOME_PROXY_URL": "http://gizuser:supersecret@100.106.95.97:8888"},
                clear=False,
            ), patch("core.browser._load_valid_storage_state", return_value=None):
                with redirect_stdout(buf):
                    browser, context = await launch_store_browser(pw, "mango")

            output = buf.getvalue()
            context.route.assert_not_called()
            self.assertIn("http://100.x.x.97:8888", output)
            self.assertNotIn("106", output)
            self.assertNotIn("95", output)
            self.assertNotIn("gizuser", output)
            self.assertNotIn("supersecret", output)
            self.assertIn("Chrome/131.0.0.0", browser.new_context_kwargs.get("user_agent", ""))
            self.assertEqual(
                browser.new_context_kwargs["proxy"],
                {
                    "server": "http://100.106.95.97:8888",
                    "username": "gizuser",
                    "password": "supersecret",
                },
            )

            with patch.dict(
                os.environ,
                {"HOME_PROXY_URL": "http://gizuser:supersecret@100.106.95.97:8888"},
                clear=False,
            ), patch("core.browser._load_valid_storage_state", return_value=None):
                with redirect_stdout(io.StringIO()):
                    zara_browser, _ = await launch_store_browser(pw, "zara")

            self.assertNotIn("user_agent", zara_browser.new_context_kwargs)

        asyncio.run(run())

    def test_dead_block_heavy_resources_removed_and_sleep_cadence_helpers(self):
        self.assertFalse(hasattr(core_browser, "_block_heavy_resources"))
        # REFRESH_INTERVAL=30s target with 3s safety floor
        self.assertAlmostEqual(compute_cycle_sleep(0.0, 30.0), 30.0)
        self.assertAlmostEqual(compute_cycle_sleep(15.0, 30.0), 15.0)
        self.assertAlmostEqual(compute_cycle_sleep(22.0, 30.0), 8.0)
        self.assertAlmostEqual(compute_cycle_sleep(27.0, 30.0), 3.0)
        self.assertAlmostEqual(compute_cycle_sleep(35.0, 30.0), 3.0)
        self.assertAlmostEqual(compute_cycle_sleep(1.0, 2.0), 2.0)

        self.assertTrue(
            is_target_closed_error(RuntimeError("Target page, context or browser has been closed"))
        )
        self.assertTrue(is_target_closed_error(RuntimeError("Browser has been closed")))
        self.assertFalse(is_target_closed_error(RuntimeError("net::ERR_TIMED_OUT")))

    def test_relaunch_store_browser_closes_old_and_reuses_playwright(self):
        class FakeContext:
            def __init__(self, browser):
                self.browser = browser
                self.close = AsyncMock()

        class FakeBrowser:
            def __init__(self, idx):
                self.idx = idx
                self.close = AsyncMock()
                self.context = FakeContext(self)

            async def new_context(self, **kwargs):
                return self.context

        class FakeChromium:
            def __init__(self):
                self.browsers = []

            async def launch(self, **kwargs):
                br = FakeBrowser(len(self.browsers) + 1)
                self.browsers.append(br)
                return br

        class FakePlaywright:
            def __init__(self):
                self.chromium = FakeChromium()

        async def run():
            pw = FakePlaywright()
            store = "_unit_relaunch_store"
            try:
                with patch("core.browser.get_proxy_config", return_value=None), patch(
                    "core.browser._load_valid_storage_state", return_value=None
                ):
                    br1, ctx1 = await launch_store_browser(pw, store)
                    br2, ctx2 = await relaunch_store_browser(store, old_context=ctx1, old_browser=br1)
                self.assertEqual(len(pw.chromium.browsers), 2)
                self.assertIsNot(br1, br2)
                self.assertIsNot(ctx1, ctx2)
                ctx1.close.assert_awaited_once()
                br1.close.assert_awaited_once()
            finally:
                core_browser._ACTIVE_PLAYWRIGHT_BY_STORE.pop(store, None)
                core_browser._OWNED_PLAYWRIGHT_BY_STORE.pop(store, None)

        asyncio.run(run())


class TestNotifier(unittest.TestCase):
    def test_clean_url_preserves_color_variant_and_strips_tracking(self):
        u1 = StockWaveNotifier._clean_url(
            "https://shop.mango.com/tr/tr/p/elbise_123?c=99&utm_source=ig"
        )
        u2 = StockWaveNotifier._clean_url(
            "https://shop.mango.com/tr/tr/p/elbise_123?c=02&fbclid=xyz"
        )
        self.assertNotEqual(u1, u2)
        self.assertEqual(u1, "https://shop.mango.com/tr/tr/p/elbise_123?c=99")
        self.assertEqual(u2, "https://shop.mango.com/tr/tr/p/elbise_123?c=02")

        # Case-insensitive variant param key, fragment stripping, and Zara v1 vs v2
        z1 = StockWaveNotifier._clean_url(
            "HTTPS://WWW.ZARA.COM/tr/tr/gomlek-p01234567.html?v1=345678901&v2=2420896#top"
        )
        z2 = StockWaveNotifier._clean_url(
            "https://www.zara.com/tr/tr/gomlek-p01234567.html?V1=345678901&utm_medium=social"
        )
        self.assertEqual(z1, z2)
        self.assertEqual(z1, "https://www.zara.com/tr/tr/gomlek-p01234567.html?v1=345678901")

        # Oxxo color variant
        ox = StockWaveNotifier._clean_url(
            "https://www.oxxo.com.tr/tr/keten-pantolon?color=siyah&ref=fav"
        )
        self.assertEqual(ox, "https://www.oxxo.com.tr/tr/keten-pantolon?color=siyah")
        self.assertEqual(StockWaveNotifier._clean_url(""), "")

    @patch("core.notifier.send_telegram_message")
    def test_wave_limit_and_uncertain_url_guard(self, mock_send):
        notifier = StockWaveNotifier("MANGO")
        prod = {
            "name": "Elbise <Özel>",
            "url": "https://shop.mango.com/tr/tr/p/elbise_1?c=99",
            "oldPrice": "1500 TL",
            "newPrice": "999 TL",
            "available_sizes": ["S"],
        }
        # 3 wave alerts, 4th silent
        for _ in range(4):
            notifier.process_cycle([prod])
        self.assertEqual(mock_send.call_count, 3)
        self.assertIn("Elbise &lt;Özel&gt;", mock_send.call_args_list[0].args[0])

        # Transient tab error (even with extra tracking params) must NOT reset wave counter
        notifier.process_cycle(
            [], uncertain_urls={"https://shop.mango.com/tr/tr/p/elbise_1?c=99&utm_source=test"}
        )
        self.assertEqual(mock_send.call_count, 3)
        notifier.process_cycle([prod])
        self.assertEqual(mock_send.call_count, 3)

        # Genuine out-of-stock sends reset alert and restarts wave
        notifier.process_cycle([])
        self.assertEqual(mock_send.call_count, 4)
        self.assertIn("STOK TÜKENDİ", mock_send.call_args_list[3].args[0])
        notifier.process_cycle([prod])
        self.assertEqual(mock_send.call_count, 5)
        self.assertIn("Bildirim 1/", mock_send.call_args_list[4].args[0])

    def test_split_message(self):
        chunks = _split_message("A" * 2500 + "\n\n" + "B" * 2500, limit=3000)
        self.assertEqual(len(chunks), 2)

        # Oversized single paragraph should split cleanly on single newline boundaries
        html_lines = [f"<b>Satir {i:02d}</b>: {'X' * 40}" for i in range(10)]
        single_block = "\n".join(html_lines)
        line_chunks = _split_message(single_block, limit=160)
        self.assertGreater(len(line_chunks), 1)
        for chunk in line_chunks:
            self.assertLessEqual(len(chunk), 160)
            self.assertEqual(chunk.count("<b>"), chunk.count("</b>"))


class TestSessionAndMainBot(unittest.TestCase):
    def test_marker_lifecycle(self):
        store = "_unit_test_store"
        clear_session_valid_marker(store)
        self.assertFalse(has_valid_session_marker(store))
        mark_session_valid(store)
        self.assertTrue(has_valid_session_marker(store))
        clear_session_valid_marker(store)
        self.assertFalse(has_valid_session_marker(store))

    def test_save_store_session_marks_valid_only_on_success(self):
        store = "_unit_test_save_store"
        clear_session_valid_marker(store)

        class FakeContext:
            def __init__(self, should_fail=False):
                self.should_fail = should_fail

            async def storage_state(self, path: str):
                if self.should_fail:
                    raise RuntimeError("disk error")
                with open(path, "w", encoding="utf-8") as f:
                    f.write('{"cookies": [], "origins": []}')

        async def run():
            with tempfile.TemporaryDirectory() as td:
                state_file = os.path.join(td, f"{store}.json")
                with patch("core.session.get_storage_state_path", return_value=state_file):
                    ok_fail = await save_store_session(FakeContext(should_fail=True), store, mark_valid=True)
                    self.assertFalse(ok_fail)
                    self.assertFalse(has_valid_session_marker(store))

                    ok_no_mark = await save_store_session(FakeContext(), store, mark_valid=False)
                    self.assertTrue(ok_no_mark)
                    self.assertFalse(has_valid_session_marker(store))

                    ok_mark = await save_store_session(FakeContext(), store, mark_valid=True)
                    self.assertTrue(ok_mark)
                    self.assertTrue(has_valid_session_marker(store))

        try:
            asyncio.run(run())
        finally:
            clear_session_valid_marker(store)

    def test_filter_storage_state_keeps_only_store_domain_and_drops_bloat(self):
        from core.session import MAX_LOCAL_STORAGE_ITEM_BYTES, filter_storage_state

        state = {
            "cookies": [
                {"name": "sess", "domain": ".mango.com"},
                {"name": "shop", "domain": "shop.mango.com"},
                {"name": "ads", "domain": ".doubleclick.net"},
                {"name": "fake", "domain": "notmango.com"},
            ],
            "origins": [
                {
                    "origin": "https://shop.mango.com",
                    "localStorage": [
                        {"name": "token", "value": "abc"},
                        {"name": "i18n", "value": "x" * (MAX_LOCAL_STORAGE_ITEM_BYTES + 1)},
                    ],
                },
                {"origin": "https://www.googletagmanager.com", "localStorage": [{"name": "a", "value": "b"}]},
            ],
        }
        filtered, stats = filter_storage_state(state, "mango")
        self.assertEqual([c["name"] for c in filtered["cookies"]], ["sess", "shop"])
        self.assertEqual([o["origin"] for o in filtered["origins"]], ["https://shop.mango.com"])
        self.assertEqual([i["name"] for i in filtered["origins"][0]["localStorage"]], ["token"])
        self.assertEqual(stats, {"cookies_dropped": 2, "origins_dropped": 1, "items_dropped": 1})

        untouched, unknown_stats = filter_storage_state(state, "bilinmeyen")
        self.assertEqual(len(untouched["cookies"]), 4)
        self.assertEqual(unknown_stats["cookies_dropped"], 0)

    def _run_main_bot_scenario(self, store: str, loop_side_effect):
        fake_browser = AsyncMock()
        fake_context = AsyncMock()

        class FakePlaywrightCM:
            async def __aenter__(self):
                return object()

            async def __aexit__(self, exc_type, exc, tb):
                return False

        save_mock = AsyncMock(return_value=True)
        loop_target = {
            "zara": "zara.zara_bot.run_zara_loop",
            "mango": "mango.mango_bot.run_mango_loop",
            "oxxo": "oxxo.oxxo_bot.run_oxxo_loop",
        }[store]

        async def run():
            with patch("patchright.async_api.async_playwright", return_value=FakePlaywrightCM()), patch(
                "core.browser.launch_store_browser",
                new=AsyncMock(return_value=(fake_browser, fake_context)),
            ), patch(loop_target, new=AsyncMock(side_effect=loop_side_effect)), patch(
                "core.session.save_store_session", new=save_mock
            ):
                return await _run_store(store)

        return run, save_mock, fake_browser, fake_context

    def test_run_store_saves_session_when_ok_true(self):
        store = "mango"
        clear_session_valid_marker(store)
        try:
            async def healthy_loop(context, max_minutes):
                mark_session_valid(store)
                return True

            coro_fn, save_mock, browser, context = self._run_main_bot_scenario(store, healthy_loop)
            ok = asyncio.run(coro_fn())
            self.assertTrue(ok)
            save_mock.assert_awaited_once_with(context, store, mark_valid=True)
            context.close.assert_awaited_once()
            browser.close.assert_awaited_once()
        finally:
            clear_session_valid_marker(store)

    def test_run_store_prevents_cache_poisoning_when_ok_false_after_midrun_valid_marker(self):
        store = "mango"
        clear_session_valid_marker(store)
        try:
            async def midrun_outage_loop(context, max_minutes):
                # Simulates Cycle 1 saving a valid marker, then Cycle 100 ending with return False
                mark_session_valid(store)
                return False

            coro_fn, save_mock, browser, context = self._run_main_bot_scenario(
                store, midrun_outage_loop
            )
            ok = asyncio.run(coro_fn())
            self.assertFalse(ok)
            save_mock.assert_not_awaited()
            self.assertFalse(has_valid_session_marker(store))
            context.close.assert_awaited_once()
            browser.close.assert_awaited_once()
        finally:
            clear_session_valid_marker(store)

    def test_run_store_clears_marker_and_closes_browser_on_unhandled_exception(self):
        store = "zara"
        clear_session_valid_marker(store)
        try:
            async def crashing_loop(context, max_minutes):
                mark_session_valid(store)
                raise RuntimeError("unexpected crash")

            coro_fn, save_mock, browser, context = self._run_main_bot_scenario(store, crashing_loop)
            with self.assertRaises(RuntimeError):
                asyncio.run(coro_fn())
            save_mock.assert_not_awaited()
            self.assertFalse(has_valid_session_marker(store))
            context.close.assert_awaited_once()
            browser.close.assert_awaited_once()
        finally:
            clear_session_valid_marker(store)


class TestExportSession(unittest.TestCase):
    def test_verify_favorites_page_waits_past_transient_ssr_login_cta(self):
        class FakePage:
            def __init__(self):
                self.url = "https://www.zara.com/tr/tr/user/wishlist"
                self.calls = 0

            def evaluate(self, script):
                self.calls += 1
                if self.calls <= 2:
                    return {"prodCount": 0, "hasLoginCta": True, "hasLoginForm": False}
                return {"prodCount": 4, "hasLoginCta": False, "hasLoginForm": False}

            def wait_for_timeout(self, ms):
                pass

        clock = {"t": 0.0}

        def fake_mono():
            clock["t"] += 0.5
            return clock["t"]

        with patch("export_session.time.monotonic", side_effect=fake_mono):
            verified, detail = _verify_favorites_page(
                FakePage(), "zara", timeout_sec=10.0, login_cta_grace_sec=4.5
            )
        self.assertTrue(verified)
        self.assertIn("urun_link=4", detail)

    def test_verify_favorites_page_fails_on_persistent_login_cta(self):
        class FakePage:
            url = "https://www.zara.com/tr/tr/user/wishlist"

            def evaluate(self, script):
                return {"prodCount": 0, "hasLoginCta": True, "hasLoginForm": False}

            def wait_for_timeout(self, ms):
                pass

        clock = {"t": 0.0}

        def fake_mono():
            clock["t"] += 1.0
            return clock["t"]

        with patch("export_session.time.monotonic", side_effect=fake_mono):
            verified, detail = _verify_favorites_page(
                FakePage(), "zara", timeout_sec=6.0, login_cta_grace_sec=3.0
            )
        self.assertFalse(verified)
        self.assertIn("giriş çağrısı", detail)

    def test_verify_favorites_page_fails_on_login_redirect_and_password_form(self):
        class RedirectPage:
            url = "https://account.zara.com/init-authorize"

            def evaluate(self, script):
                raise AssertionError("Should detect URL redirect first")

            def wait_for_timeout(self, ms):
                pass

        verified, detail = _verify_favorites_page(RedirectPage(), "zara", timeout_sec=5.0)
        self.assertFalse(verified)
        self.assertIn("yönlendirildi", detail)

        class FormPage:
            url = "https://shop.mango.com/tr/tr/favorites"

            def evaluate(self, script):
                return {"prodCount": 0, "hasLoginCta": True, "hasLoginForm": True}

            def wait_for_timeout(self, ms):
                pass

        verified2, detail2 = _verify_favorites_page(FormPage(), "mango", timeout_sec=5.0)
        self.assertFalse(verified2)
        self.assertIn("giriş formu", detail2)


class TestWorkflowChainingLogic(unittest.TestCase):
    def test_tracker_and_watchdog_static_invariants(self):
        tracker_path = os.path.join(SCRIPT_DIR, ".github", "workflows", "tracker.yml")
        watchdog_path = os.path.join(SCRIPT_DIR, ".github", "workflows", "watchdog.yml")
        with open(tracker_path, "r", encoding="utf-8") as f:
            tracker = f.read()
        with open(watchdog_path, "r", encoding="utf-8") as f:
            watchdog = f.read()

        self.assertIn("fail-fast: false", tracker)
        self.assertIn('echo "::add-mask::$EXIT_IP"', tracker)
        self.assertIn('[ -f ".session_cache/${{ matrix.store }}.valid" ]', tracker)
        self.assertIn('$2="[host]"; $3="[user]"', tracker)
        self.assertIn('if (trackResult !== "success" && elapsedSec < 600)', tracker)
        self.assertIn('retriggerJob.conclusion === "skipped"', watchdog)

    @unittest.skipUnless(shutil.which("node"), "Node.js required to simulate workflow scripts")
    def test_retrigger_and_watchdog_js_simulation(self):
        retrigger_js = _extract_workflow_script(os.path.join(".github", "workflows", "tracker.yml"))
        watchdog_js = _extract_workflow_script(os.path.join(".github", "workflows", "watchdog.yml"))
        self.assertTrue(retrigger_js.strip())
        self.assertTrue(watchdog_js.strip())

        # Replace GitHub Actions template placeholders with test JS variables
        retrigger_exec = (
            retrigger_js.replace("${{ needs.track-store.result }}", "failure")
            .replace("${{ inputs.chain_depth || '1' }}", "5")
            .replace("${{ github.ref_name }}", "main")
        )

        harness = f"""
        const assert = require("assert");

        async function runRetrigger(elapsedSeconds) {{
          const dispatched = [];
          const startedIso = new Date(Date.now() - elapsedSeconds * 1000).toISOString();
          const context = {{ repo: {{ owner: "o", repo: "r" }}, runId: 999 }};
          const github = {{
            rest: {{
              actions: {{
                getWorkflowRun: async () => ({{ data: {{ run_started_at: startedIso }} }}),
                listWorkflowRuns: async () => ({{ data: {{ workflow_runs: [{{ id: 999, status: "in_progress" }}] }} }}),
                createWorkflowDispatch: async (args) => {{ dispatched.push(args); }},
              }},
            }},
          }};
          const fn = new Function("github", "context", `return (async () => {{ ${{ {retrigger_exec!r} }} }})();`);
          await fn(github, context);
          return dispatched;
        }}

        async function runWatchdog(runs, jobsByRunId) {{
          const dispatched = [];
          const context = {{ repo: {{ owner: "o", repo: "r" }} }};
          const github = {{
            rest: {{
              actions: {{
                listWorkflowRuns: async () => ({{ data: {{ workflow_runs: runs }} }}),
                listJobsForWorkflowRun: async ({{ run_id }}) => ({{ data: {{ jobs: jobsByRunId[run_id] || [] }} }}),
                createWorkflowDispatch: async (args) => {{ dispatched.push(args); }},
              }},
            }},
          }};
          const fn = new Function("github", "context", `return (async () => {{ ${{ {watchdog_js!r} }} }})();`);
          await fn(github, context);
          return dispatched;
        }}

        (async () => {{
          // 1) Zara failed in 65s, Mango & Oxxo ran 5.5h -> elapsedSec=20100 >= 600 -> retrigger MUST dispatch!
          const d1 = await runRetrigger(20100);
          assert.strictEqual(d1.length, 1, "Long partial-failure run must retrigger");
          assert.strictEqual(d1[0].inputs.chain_depth, "6");

          // 2) All 3 stores crashed in 65s -> elapsedSec=65 < 600 -> retrigger MUST skip!
          const d2 = await runRetrigger(65);
          assert.strictEqual(d2.length, 0, "Short total-failure run must not instant-retrigger");

          const now = Date.now();
          const mkRun = (id, durSec, conclusion = "failure") => ({{
            id,
            status: "completed",
            conclusion,
            run_started_at: new Date(now - (durSec + 60) * 1000).toISOString(),
            updated_at: new Date(now - 60 * 1000).toISOString(),
          }});

          // 3) 3 short manual single-store Zara failures (retrigger skipped) + older 5.5h run -> Watchdog MUST recover!
          const manualRuns = [mkRun(1, 70), mkRun(2, 75), mkRun(3, 65), mkRun(4, 20000)];
          const manualJobs = {{
            1: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "skipped" }}],
            2: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "skipped" }}],
            3: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "skipped" }}],
          }};
          const w1 = await runWatchdog(manualRuns, manualJobs);
          assert.strictEqual(w1.length, 1, "Single-store test failures must not trip 24/7 circuit breaker");

          // 4) 3 short full-chain failures (retrigger ran) -> Watchdog MUST trip circuit breaker!
          const fullFailRuns = [mkRun(10, 70), mkRun(11, 75), mkRun(12, 65)];
          const fullFailJobs = {{
            10: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "success" }}],
            11: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "success" }}],
            12: [{{ name: "Sonraki 7/24 Turu Baslat", conclusion: "success" }}],
          }};
          const w2 = await runWatchdog(fullFailRuns, fullFailJobs);
          assert.strictEqual(w2.length, 0, "3 consecutive short full-chain failures must trip circuit breaker");

          // 5) 3 long 5.5h partial failures (Zara fail, Mango/Oxxo ok) -> Watchdog MUST NOT trip breaker!
          const longPartialRuns = [mkRun(20, 20100), mkRun(21, 20200), mkRun(22, 20050)];
          const w3 = await runWatchdog(longPartialRuns, {{}});
          assert.strictEqual(w3.length, 1, "5.5h partial failures must not trip circuit breaker");

          // 6) Active single-store 'Manuel Test' run must NOT block Watchdog from recovering 7/24 chain!
          const activeManualPlusOld = [
            {{ id: 30, status: "in_progress", display_title: "Manuel Test (zara, 1dk)" }},
            mkRun(29, 20100, "success"),
          ];
          const w4 = await runWatchdog(activeManualPlusOld, {{}});
          assert.strictEqual(w4.length, 1, "Active manual test run must not suppress 7/24 watchdog recovery");

          console.log("ALL_WORKFLOW_SIMULATIONS_OK");
        }})().catch((e) => {{
          console.error(e);
          process.exit(1);
        }});
        """

        res = subprocess.run(
            ["node", "-e", harness],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(
            res.returncode,
            0,
            msg=f"Workflow JS simulation failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}",
        )
        self.assertIn("ALL_WORKFLOW_SIMULATIONS_OK", res.stdout)


class TestStoreLogic(unittest.TestCase):
    def test_turkish_normalization(self):
        self.assertIn("bir sorun oluştu", _normalize_tr_lower("BİR SORUN OLUŞTU"))
        self.assertIn("giriş yap", _normalize_tr_lower("GİRİŞ YAP"))
        self.assertEqual(mango_norm("GİRİŞ YAP"), "giriş yap")
        self.assertEqual(mango_norm("İlk Fiyat"), "ilk fiyat")
        self.assertEqual(oxxo_norm("TÜKENDİ"), "tükendi")

    def test_mango_api_auth_failure_detection(self):
        self.assertTrue(
            _has_mango_api_auth_failure(
                ["401 https://shop.mango.com/api/favorites/list ct=application/json len=12"]
            )
        )
        self.assertFalse(
            _has_mango_api_auth_failure(
                ["200 https://shop.mango.com/api/favorites/list ct=application/json len=500"]
            )
        )

    def test_zara_network_monitor_catches_auth_after_35_responses(self):
        class FakePage:
            def __init__(self):
                self.cb = None

            def on(self, event, cb):
                self.cb = cb

            def remove_listener(self, event, cb):
                self.cb = None

        class FakeResp:
            def __init__(self, url, status, ct="application/json"):
                self.url = url
                self.status = status
                self.headers = {"content-type": ct, "content-length": "10"}

            async def text(self):
                return "{}"

        async def run():
            page = FakePage()
            mon = _ZaraNetworkMonitor(page, capture_details=True)
            for i in range(40):
                await mon._on_response(FakeResp(f"https://www.zara.com/api/item/{i}", 200))
            await mon._on_response(
                FakeResp("https://www.zara.com/tr/tr/user/oauth2/refresh", 400)
            )
            await mon._on_response(
                FakeResp("https://www.zara.com/tr/tr/user/wishlists/item-ids", 403)
            )
            self.assertTrue(mon.has_auth_failure())
            self.assertEqual(len(mon.auth_failures), 2)
            mon.stop()

        asyncio.run(run())

    def test_zara_password_switch_selectors_and_30s_cadence(self):
        import zara.zara_bot as zara_bot

        joined = " ".join(zara_bot.PASSWORD_SWITCH_SELECTORS).lower()
        self.assertIn("şifre ile giriş yap", joined)
        self.assertIn("sign in with password", joined)
        self.assertAlmostEqual(zara_bot._compute_cycle_sleep(22.0), 8.0)
        self.assertAlmostEqual(zara_bot._compute_cycle_sleep(29.0), 3.0)
        self.assertEqual(zara_bot.CYCLE_TIMEOUT_SECONDS, 180)
        self.assertEqual(zara_bot.ZARA_TAB_CONCURRENCY, 5)

    def test_zara_login_logs_network_diagnostics_on_email_block(self):
        import zara.zara_bot as zara_bot

        class FakeLocator:
            def __init__(self):
                self.first = self

            async def wait_for(self, state=None, timeout=None):
                return None

            async def is_visible(self, timeout=None):
                return False

        class FakeResp:
            def __init__(self, url, status, ct="application/json"):
                self.url = url
                self.status = status
                self.headers = {"content-type": ct, "content-length": "12"}

            async def text(self):
                return "{}"

        class FakePage:
            def __init__(self):
                self.url = "https://www.zara.com/tr/tr/user/wishlist"
                self.listeners = {}

            def on(self, event, cb):
                self.listeners.setdefault(event, []).append(cb)

            def remove_listener(self, event, cb):
                if event in self.listeners and cb in self.listeners[event]:
                    self.listeners[event].remove(cb)

            async def emit_response(self, resp):
                for cb in list(self.listeners.get("response", [])):
                    await cb(resp)

            def locator(self, selector):
                return FakeLocator()

            async def wait_for_timeout(self, ms):
                return None

            async def wait_for_load_state(self, state, timeout=None):
                return None

        class FakeContext:
            def __init__(self):
                self.clear_cookies = AsyncMock()

        async def run():
            page = FakePage()
            context = FakeContext()
            buf = io.StringIO()
            detect_calls = {"count": 0}

            async def fake_detect(p):
                detect_calls["count"] += 1
                if detect_calls["count"] == 1:
                    return None
                return "text:bir sorun oluştu"

            async def fake_click(p, selectors, timeout_ms=2000, post_wait_ms=1000):
                if any("DEVAM ET" in s for s in selectors):
                    await page.emit_response(
                        FakeResp("https://account.zara.com/api/login/email?token=secret", 403)
                    )
                    return selectors[0]
                return selectors[0]

            async def fake_wait_ready(p, monitor=None, timeout_ms=12000):
                return {
                    "is_tr_store": True,
                    "is_wishlist_url": True,
                    "has_login_url": False,
                    "total_product_links": 0,
                    "has_login_cta_in_main": True,
                    "has_empty_wishlist_text": False,
                    "has_login_form": False,
                }

            with patch.object(zara_bot, "COMMON_EMAIL", "test@example.com"), patch.object(
                zara_bot, "COMMON_PASSWORD", "secret"
            ), patch.object(
                zara_bot, "safe_goto", new=AsyncMock(return_value=200)
            ), patch.object(
                zara_bot, "handle_country_and_cookies", new=AsyncMock()
            ), patch.object(
                zara_bot, "_clear_stale_session_state", new=AsyncMock()
            ), patch.object(
                zara_bot, "_wait_for_zara_wishlist_ready", side_effect=fake_wait_ready
            ), patch.object(
                zara_bot, "detect_block_or_captcha", side_effect=fake_detect
            ), patch.object(
                zara_bot, "click_first_visible", side_effect=fake_click
            ), patch.object(
                zara_bot, "human_type", new=AsyncMock()
            ), patch.object(
                zara_bot, "_zara_dom_diagnostics", new=AsyncMock(return_value="dom=ok")
            ), patch.object(
                zara_bot,
                "page_diagnostics",
                new=AsyncMock(
                    return_value="url=https://account.zara.com/login/two-step?foo=bar | title=Login"
                ),
            ), patch.object(
                zara_bot, "clear_session_valid_marker"
            ):
                with redirect_stdout(buf):
                    ok = await zara_bot.ensure_zara_login(context, page)

            output = buf.getvalue()
            self.assertFalse(ok)
            self.assertIn("[Zara] E-posta adımı ağ teşhis", output)
            self.assertIn("403 https://account.zara.com/api/login/email", output)
            self.assertNotIn("token=secret", output)

        asyncio.run(run())


class _FakePage:
    def __init__(self, url: str):
        self.url = url
        self._closed = False
        self.close = AsyncMock(side_effect=self._mark_closed)
        self.wait_for_timeout = AsyncMock()

    def _mark_closed(self):
        self._closed = True

    def is_closed(self) -> bool:
        return self._closed


class _FakeContext:
    def __init__(self, url: str, browser=None):
        self.url = url
        self.browser = browser
        self.pages: list[_FakePage] = []
        self.close = AsyncMock()

    async def new_page(self) -> _FakePage:
        page = _FakePage(self.url)
        self.pages.append(page)
        return page


class _FakeBrowser:
    def __init__(self):
        self.close = AsyncMock()


class TestStoreRecoveryAndResilience(unittest.TestCase):
    def test_mango_loop_recovers_from_cycle_timeout_by_restarting_browser(self):
        clear_session_valid_marker("mango")
        br1, br2 = _FakeBrowser(), _FakeBrowser()
        ctx1 = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=br1)
        ctx2 = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=br2)
        state = {"scroll_calls": 0, "restarts": 0, "now": 1000.0}

        def fake_time():
            return state["now"]

        async def fake_sleep(sec):
            state["now"] += max(sec, 10.0)

        async def fake_scroll(page):
            state["scroll_calls"] += 1
            if state["scroll_calls"] == 1:
                await asyncio.Event().wait()  # truly hangs until CYCLE_TIMEOUT_SECONDS cancels it
            state["now"] += 70.0  # finishes 1-min run cleanly after recovery cycle
            return {"total": 1, "items": []}

        async def fake_relaunch(store, old_context=None, old_browser=None, playwright=None):
            state["restarts"] += 1
            return br2, ctx2

        async def run():
            with patch.object(mango_bot, "CYCLE_TIMEOUT_SECONDS", 0.05), patch.object(
                mango_bot, "REFRESH_INTERVAL", 30
            ), patch.object(mango_bot.time, "time", side_effect=fake_time), patch.object(
                mango_bot.asyncio, "sleep", side_effect=fake_sleep
            ), patch.object(
                mango_bot, "_ensure_mango_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                mango_bot, "_wait_for_mango_favorites_ready", new=AsyncMock(return_value="products")
            ), patch.object(
                mango_bot, "has_block_or_captcha", new=AsyncMock(return_value=False)
            ), patch.object(
                mango_bot, "_scroll_and_extract_mango_candidates", side_effect=fake_scroll
            ), patch.object(
                mango_bot, "relaunch_store_browser", side_effect=fake_relaunch
            ), patch.object(
                mango_bot, "save_store_session", new=AsyncMock(return_value=True)
            ) as save_mock, patch.object(
                mango_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await mango_bot.run_mango_loop(ctx1, max_run_minutes=1)
                return ok, save_mock, tg_mock

        try:
            ok, save_mock, tg_mock = asyncio.run(run())
            self.assertTrue(ok)
            self.assertEqual(state["restarts"], 1)
            self.assertEqual(state["scroll_calls"], 2)
            tg_mock.assert_not_called()
            # Final session saved on restarted context ctx2 and restarted browser closed
            self.assertTrue(any(call.args[0] is ctx2 for call in save_mock.await_args_list))
            ctx2.close.assert_awaited()
            br2.close.assert_awaited()
        finally:
            clear_session_valid_marker("mango")

    def test_mango_loop_restarts_after_3_reload_failures_and_recovers(self):
        clear_session_valid_marker("mango")
        br1, br2 = _FakeBrowser(), _FakeBrowser()
        ctx1 = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=br1)
        ctx2 = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=br2)
        state = {"reloads": 0, "restarts": 0, "scrolls": 0, "now": 1000.0}

        async def fake_sleep(sec):
            state["now"] += 1.0

        async def fake_reload(page, url, timeout_ms=30000):
            state["reloads"] += 1
            return False

        async def fake_scroll(page):
            state["scrolls"] += 1
            if state["scrolls"] >= 2:
                state["now"] += 120.0
            return {"total": 1, "items": []}

        async def fake_relaunch(store, old_context=None, old_browser=None, playwright=None):
            state["restarts"] += 1
            return br2, ctx2

        async def run():
            with patch.object(mango_bot, "REFRESH_INTERVAL", 30), patch.object(
                mango_bot.time, "time", side_effect=lambda: state["now"]
            ), patch.object(mango_bot.asyncio, "sleep", side_effect=fake_sleep), patch.object(
                mango_bot, "_ensure_mango_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                mango_bot, "safe_reload_or_goto", side_effect=fake_reload
            ), patch.object(
                mango_bot, "_wait_for_mango_favorites_ready", new=AsyncMock(return_value="products")
            ), patch.object(
                mango_bot, "has_block_or_captcha", new=AsyncMock(return_value=False)
            ), patch.object(
                mango_bot, "_scroll_and_extract_mango_candidates", side_effect=fake_scroll
            ), patch.object(
                mango_bot, "relaunch_store_browser", side_effect=fake_relaunch
            ), patch.object(
                mango_bot, "save_store_session", new=AsyncMock(return_value=True)
            ):
                return await mango_bot.run_mango_loop(ctx1, max_run_minutes=1)

        try:
            ok = asyncio.run(run())
            self.assertTrue(ok)
            self.assertEqual(state["reloads"], 3)
            self.assertEqual(state["restarts"], 1)
            self.assertEqual(state["scrolls"], 2)
        finally:
            clear_session_valid_marker("mango")

    def test_mango_loop_returns_false_and_alerts_on_max_errors_and_blocks(self):
        # 1) Unexpected loop errors reaching MAX_CONSECUTIVE_ERRORS
        mark_session_valid("mango")
        ctx = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=_FakeBrowser())

        async def run_err():
            with patch.object(mango_bot, "MAX_CONSECUTIVE_ERRORS", 3), patch.object(
                mango_bot, "REFRESH_INTERVAL", 1
            ), patch.object(mango_bot.asyncio, "sleep", new=AsyncMock()), patch.object(
                mango_bot, "_ensure_mango_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                mango_bot, "safe_reload_or_goto", new=AsyncMock(return_value=True)
            ), patch.object(
                mango_bot, "_wait_for_mango_favorites_ready", new=AsyncMock(side_effect=RuntimeError("boom"))
            ), patch.object(
                mango_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await mango_bot.run_mango_loop(ctx, max_run_minutes=10)
                return ok, tg_mock

        try:
            ok, tg_mock = asyncio.run(run_err())
            self.assertFalse(ok)
            self.assertFalse(has_valid_session_marker("mango"))
            tg_mock.assert_called_once()
        finally:
            clear_session_valid_marker("mango")

        # 2) Persistent mid-run WAF/CAPTCHA blocks reaching MAX_CONSECUTIVE_ERRORS
        mark_session_valid("mango")
        ctx_b = _FakeContext("https://shop.mango.com/tr/tr/favorites", browser=_FakeBrowser())

        async def run_block():
            with patch.object(mango_bot, "MAX_CONSECUTIVE_ERRORS", 3), patch.object(
                mango_bot, "ERROR_COOLDOWN", 1
            ), patch.object(mango_bot.asyncio, "sleep", new=AsyncMock()), patch.object(
                mango_bot, "_ensure_mango_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                mango_bot, "safe_reload_or_goto", new=AsyncMock(return_value=True)
            ), patch.object(
                mango_bot, "_wait_for_mango_favorites_ready", new=AsyncMock(return_value="blocked")
            ), patch.object(
                mango_bot, "has_block_or_captcha", new=AsyncMock(return_value=True)
            ), patch.object(
                mango_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await mango_bot.run_mango_loop(ctx_b, max_run_minutes=10)
                return ok, tg_mock

        try:
            ok, tg_mock = asyncio.run(run_block())
            self.assertFalse(ok)
            self.assertFalse(has_valid_session_marker("mango"))
            tg_mock.assert_called_once()
            self.assertIn("WAF/CAPTCHA", tg_mock.call_args.args[0])
        finally:
            clear_session_valid_marker("mango")

    def test_oxxo_loop_recovers_from_cycle_timeout_and_enforces_error_limits(self):
        clear_session_valid_marker("oxxo")
        br1, br2 = _FakeBrowser(), _FakeBrowser()
        ctx1 = _FakeContext("https://www.oxxo.com.tr/tr/p/User/FollowList", browser=br1)
        ctx2 = _FakeContext("https://www.oxxo.com.tr/tr/p/User/FollowList", browser=br2)
        state = {"extracts": 0, "restarts": 0, "now": 2000.0}

        async def fake_sleep(sec):
            state["now"] += max(sec, 10.0)

        async def fake_extract(page):
            state["extracts"] += 1
            if state["extracts"] == 1:
                await asyncio.Event().wait()  # truly hangs until CYCLE_TIMEOUT_SECONDS cancels it
            state["now"] += 70.0
            return []

        async def fake_relaunch(store, old_context=None, old_browser=None, playwright=None):
            state["restarts"] += 1
            return br2, ctx2

        async def run_timeout_recovery():
            with patch.object(oxxo_bot, "CYCLE_TIMEOUT_SECONDS", 0.05), patch.object(
                oxxo_bot, "REFRESH_INTERVAL", 30
            ), patch.object(oxxo_bot.time, "time", side_effect=lambda: state["now"]), patch.object(
                oxxo_bot.asyncio, "sleep", side_effect=fake_sleep
            ), patch.object(
                oxxo_bot, "_ensure_oxxo_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                oxxo_bot, "handle_cookies", new=AsyncMock()
            ), patch.object(
                oxxo_bot, "has_block_or_captcha", new=AsyncMock(return_value=False)
            ), patch.object(
                oxxo_bot,
                "_inspect_oxxo_page",
                new=AsyncMock(
                    return_value={
                        "is_followlist_url": True,
                        "has_login_url": False,
                        "has_login_form": False,
                    }
                ),
            ), patch.object(
                oxxo_bot, "scroll_page_to_bottom", new=AsyncMock()
            ), patch.object(
                oxxo_bot, "_extract_oxxo_candidates", side_effect=fake_extract
            ), patch.object(
                oxxo_bot, "relaunch_store_browser", side_effect=fake_relaunch
            ), patch.object(
                oxxo_bot, "save_store_session", new=AsyncMock(return_value=True)
            ) as save_mock, patch.object(
                oxxo_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await oxxo_bot.run_oxxo_loop(ctx1, max_run_minutes=1)
                return ok, save_mock, tg_mock

        try:
            ok, save_mock, tg_mock = asyncio.run(run_timeout_recovery())
            self.assertTrue(ok)
            self.assertEqual(state["restarts"], 1)
            self.assertEqual(state["extracts"], 2)
            tg_mock.assert_not_called()
            self.assertTrue(any(call.args[0] is ctx2 for call in save_mock.await_args_list))
            ctx2.close.assert_awaited()
            br2.close.assert_awaited()
        finally:
            clear_session_valid_marker("oxxo")

        # TargetClosedError triggers immediate browser restart and MAX_CONSECUTIVE_ERRORS aborts cleanly
        mark_session_valid("oxxo")
        ctx_err = _FakeContext("https://www.oxxo.com.tr/tr/p/User/FollowList", browser=_FakeBrowser())
        err_restarts = {"count": 0}

        async def fake_relaunch_err(store, old_context=None, old_browser=None, playwright=None):
            err_restarts["count"] += 1
            return _FakeBrowser(), _FakeContext(
                "https://www.oxxo.com.tr/tr/p/User/FollowList", browser=_FakeBrowser()
            )

        async def run_target_closed():
            with patch.object(oxxo_bot, "MAX_CONSECUTIVE_ERRORS", 3), patch.object(
                oxxo_bot, "REFRESH_INTERVAL", 1
            ), patch.object(oxxo_bot.asyncio, "sleep", new=AsyncMock()), patch.object(
                oxxo_bot, "_ensure_oxxo_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                oxxo_bot, "handle_cookies", new=AsyncMock(side_effect=RuntimeError("Target page, context or browser has been closed"))
            ), patch.object(
                oxxo_bot, "relaunch_store_browser", side_effect=fake_relaunch_err
            ), patch.object(
                oxxo_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await oxxo_bot.run_oxxo_loop(ctx_err, max_run_minutes=10)
                return ok, tg_mock

        try:
            ok, tg_mock = asyncio.run(run_target_closed())
            self.assertFalse(ok)
            self.assertFalse(has_valid_session_marker("oxxo"))
            self.assertGreaterEqual(err_restarts["count"], 1)
            tg_mock.assert_called_once()
        finally:
            clear_session_valid_marker("oxxo")

        # Persistent WAF/CAPTCHA block on Oxxo also stops at MAX_CONSECUTIVE_ERRORS
        mark_session_valid("oxxo")
        ctx_blk = _FakeContext("https://www.oxxo.com.tr/tr/p/User/FollowList", browser=_FakeBrowser())

        async def run_oxxo_block():
            with patch.object(oxxo_bot, "MAX_CONSECUTIVE_ERRORS", 3), patch.object(
                oxxo_bot, "ERROR_COOLDOWN", 1
            ), patch.object(oxxo_bot.asyncio, "sleep", new=AsyncMock()), patch.object(
                oxxo_bot, "_ensure_oxxo_login_with_reason", new=AsyncMock(return_value=(True, "ok"))
            ), patch.object(
                oxxo_bot, "safe_reload_or_goto", new=AsyncMock(return_value=True)
            ), patch.object(
                oxxo_bot, "handle_cookies", new=AsyncMock()
            ), patch.object(
                oxxo_bot, "has_block_or_captcha", new=AsyncMock(return_value=True)
            ), patch.object(
                oxxo_bot, "send_telegram_message"
            ) as tg_mock:
                ok = await oxxo_bot.run_oxxo_loop(ctx_blk, max_run_minutes=10)
                return ok, tg_mock

        try:
            ok, tg_mock = asyncio.run(run_oxxo_block())
            self.assertFalse(ok)
            self.assertFalse(has_valid_session_marker("oxxo"))
            tg_mock.assert_called_once()
            self.assertIn("WAF/CAPTCHA", tg_mock.call_args.args[0])
        finally:
            clear_session_valid_marker("oxxo")


class TestStoreCategorySizing(unittest.TestCase):
    def test_zara_clothing_tops_and_bottoms_only_match_xs_s(self):
        from core.sizing import resolve_product_sizes

        # Zara üst giyim -> XS, S
        cat, targets, matched = resolve_product_sizes(
            "zara",
            name="BOT YAKA TRİKO KAZAK",
            url="https://www.zara.com/tr/tr/bot-yaka-triko-kazak-p01234567.html",
            all_sizes=["XXS", "XS", "S", "M", "L"],
            in_stock_sizes=["XXS", "S", "M"],
        )
        self.assertEqual(cat, "tops")
        self.assertEqual(targets, ["XS", "S"])
        self.assertEqual(matched, ["S"])

        # Zara sayısal pantolon -> 34/36/38 olsa bile Zara alt giyimde yalnız XS/S aranır
        cat, targets, matched = resolve_product_sizes(
            "zara",
            name="YÜKSEK BEL GENİŞ PAÇA PANTOLON",
            url="https://www.zara.com/tr/tr/yuksek-bel-pantolon-p09876543.html",
            all_sizes=["32", "34", "36", "38", "40"],
            in_stock_sizes=["34", "36", "38"],
        )
        self.assertEqual(cat, "pants")
        self.assertEqual(targets, ["XS", "S"])
        self.assertEqual(matched, [])

    def test_zara_shoes_match_only_37_and_38(self):
        from core.sizing import resolve_product_sizes

        # Ayakkabı beden skalası (35..41) -> yalnız 37, 38; 36 ve 37.5 eşleşmez
        cat, targets, matched = resolve_product_sizes(
            "zara",
            name="DERİ LOAFER",
            url="https://www.zara.com/tr/tr/deri-loafer-p11223344.html",
            all_sizes=["35", "36", "37", "37.5", "38", "39", "40"],
            in_stock_sizes=["36", "37.5", "38"],
        )
        self.assertEqual(cat, "shoes")
        self.assertEqual(targets, ["37", "38"])
        self.assertEqual(matched, ["38"])

        # CM notlu ayakkabı butonu ("37 - 24 CM") -> 24 bel ölçüsü sanılmamalı
        cat, targets, matched = resolve_product_sizes(
            "zara",
            name="SİVRİ BURUNLU KISA TOPUKLU",
            url="https://www.zara.com/tr/tr/sivri-burunlu-p11223345.html",
            all_sizes=["36 - 23 CM", "37 - 24 CM", "38 - 24.6 CM", "39 - 25 CM"],
            in_stock_sizes=["37 - 24 CM"],
        )
        self.assertEqual(cat, "shoes")
        self.assertEqual(matched, ["37"])

    def test_mango_tops_pants_and_shoes_rules(self):
        from core.sizing import resolve_product_sizes

        # Mango üst -> XXS, XS, S (denim ceket pantolon sayılmamalı)
        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Cepli denim ceket",
            url="https://shop.mango.com/tr/tr/p/kadin/ceketler/cepli-denim-ceket_12345",
            all_sizes=["XXS", "XS", "S", "M", "L"],
            in_stock_sizes=["XXS", "M"],
        )
        self.assertEqual(cat, "tops")
        self.assertEqual(targets, ["XXS", "XS", "S"])
        self.assertEqual(matched, ["XXS"])

        # Mango pantolon -> 32, 34, 36 (38 kesinlikle eşleşmemeli!)
        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Yüksek bel düz kesim jean",
            url="https://shop.mango.com/tr/tr/p/kadin/jeanler/duz/yuksek-bel-jean_12345",
            all_sizes=["32", "34", "36", "38", "40"],
            in_stock_sizes=["38", "40"],
        )
        self.assertEqual(cat, "pants")
        self.assertEqual(targets, ["32", "34", "36"])
        self.assertEqual(matched, [])

        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Pileli kumaş pantolon",
            url="https://shop.mango.com/tr/tr/p/kadin/pantolonlar/pileli-pantolon_555",
            all_sizes=["32", "34", "36", "38", "40"],
            in_stock_sizes=["32", "36", "38"],
        )
        self.assertEqual(cat, "pants")
        self.assertEqual(matched, ["32", "36"])

        # Mango harf bedenli lastikli pantolon -> yalnız harf varsa XXS/XS/S'e düşer
        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Lastikli keten pantolon",
            url="https://shop.mango.com/tr/tr/p/kadin/pantolonlar/keten-pantolon_777",
            all_sizes=["XXS", "XS", "S", "M", "L"],
            in_stock_sizes=["XS", "M"],
        )
        self.assertEqual(cat, "pants")
        self.assertEqual(targets, ["XXS", "XS", "S"])
        self.assertEqual(matched, ["XS"])

        # Mango ayakkabı -> yalnız 37, 38 (36 pantolon bedeniyle karışmamalı!)
        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Sivri burunlu deri babet",
            url="https://shop.mango.com/tr/tr/p/kadin/ayakkabi/babet/deri-babet_999",
            all_sizes=["35", "36", "37", "38", "39", "40"],
            in_stock_sizes=["36", "39"],
        )
        self.assertEqual(cat, "shoes")
        self.assertEqual(targets, ["37", "38"])
        self.assertEqual(matched, [])

        cat, targets, matched = resolve_product_sizes(
            "mango",
            name="Sivri burunlu deri babet",
            url="https://shop.mango.com/tr/tr/p/kadin/ayakkabi/babet/deri-babet_999",
            all_sizes=["35", "36", "37", "38", "39", "40"],
            in_stock_sizes=["36", "37", "38"],
        )
        self.assertEqual(cat, "shoes")
        self.assertEqual(matched, ["37", "38"])

    def test_oxxo_keeps_default_target_sizes(self):
        from core.sizing import resolve_product_sizes

        _, targets, matched = resolve_product_sizes(
            "oxxo",
            name="Basic Tişört",
            all_sizes=["XS", "S", "M", "34", "36"],
            in_stock_sizes=["34", "M"],
        )
        self.assertEqual(targets, ["S", "XS", "34", "36"])
        self.assertEqual(matched, ["34"])


class TestErrorScreenshots(unittest.TestCase):
    def test_capture_error_screenshot_saves_png_and_handles_closed_page(self):
        from core.browser import capture_error_screenshot

        class _ShotPage:
            def __init__(self, closed: bool = False):
                self._closed = closed
                self.url = "https://shop.mango.com/tr/tr/favorites"

            def is_closed(self):
                return self._closed

            async def screenshot(self, path: str, full_page: bool = False):
                with open(path, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\nfakepng")

        with tempfile.TemporaryDirectory() as tmp:
            path = asyncio.run(
                capture_error_screenshot(
                    _ShotPage(closed=False),
                    "mango",
                    reason="startup blocked!",
                    output_dir=tmp,
                )
            )
            self.assertIsNotNone(path)
            assert path is not None
            self.assertTrue(os.path.isfile(path))
            self.assertTrue(os.path.basename(path).startswith("mango_startup_blocked_"))

            closed_path = asyncio.run(
                capture_error_screenshot(
                    _ShotPage(closed=True),
                    "mango",
                    reason="closed",
                    output_dir=tmp,
                )
            )
            self.assertIsNone(closed_path)

    def test_notify_error_with_screenshot_sends_photo_or_falls_back_to_text(self):
        from core.browser import notify_error_with_screenshot

        class _ShotPage:
            url = "https://shop.mango.com/tr/tr/favorites"

            def is_closed(self):
                return False

            async def screenshot(self, path: str, full_page: bool = False):
                with open(path, "wb") as f:
                    f.write(b"\x89PNG\r\n\x1a\nfakepng")

        with tempfile.TemporaryDirectory() as tmp:
            photo_calls = []
            text_calls = []
            saved = asyncio.run(
                notify_error_with_screenshot(
                    _ShotPage(),
                    "mango",
                    "startup_blocked",
                    "🚨 Mango oturumu açılamadı",
                    text_sender=lambda m: text_calls.append(m) or True,
                    photo_sender=lambda p, c: photo_calls.append((p, c)) or True,
                    output_dir=tmp,
                )
            )
            self.assertIsNotNone(saved)
            self.assertEqual(len(photo_calls), 1)
            self.assertEqual(len(text_calls), 0)
            self.assertIn("https://shop.mango.com/tr/tr/favorites", photo_calls[0][1])

            # Photo fails -> must fall back to text alert so notification is never lost
            text_calls.clear()
            asyncio.run(
                notify_error_with_screenshot(
                    _ShotPage(),
                    "mango",
                    "photo_fail",
                    "🚨 Mango oturumu açılamadı",
                    text_sender=lambda m: text_calls.append(m) or True,
                    photo_sender=lambda p, c: False,
                    output_dir=tmp,
                )
            )
            self.assertEqual(text_calls, ["🚨 Mango oturumu açılamadı"])

            # No screenshot capability -> must fall back to text alert
            text_calls.clear()
            asyncio.run(
                notify_error_with_screenshot(
                    None,
                    "mango",
                    "no_page",
                    "🚨 Mango oturumu açılamadı",
                    text_sender=lambda m: text_calls.append(m) or True,
                    photo_sender=lambda p, c: True,
                    output_dir=tmp,
                )
            )
            self.assertEqual(text_calls, ["🚨 Mango oturumu açılamadı"])

    def test_send_telegram_photo_truncates_caption_and_retries_plain_on_400(self):
        import core.notifier as notifier

        class _FakeResp:
            def __init__(self, code: int, text: str = ""):
                self.status_code = code
                self.text = text

        posted = []

        def fake_post(url, data=None, files=None, timeout=20):
            posted.append((url, dict(data or {})))
            if len(posted) == 1:
                return _FakeResp(400, "Bad Request: can't parse entities")
            return _FakeResp(200, "ok")

        with tempfile.TemporaryDirectory() as tmp:
            img_path = os.path.join(tmp, "err.png")
            with open(img_path, "wb") as f:
                f.write(b"\x89PNG\r\n\x1a\nfakepng")

            with patch.object(notifier, "TELEGRAM_TOKEN", "tok"), patch.object(
                notifier, "TELEGRAM_CHAT_ID", "12345"
            ), patch.object(notifier.requests, "post", side_effect=fake_post):
                ok = notifier.send_telegram_photo(img_path, caption="x" * 1500)
                self.assertTrue(ok)
                self.assertEqual(len(posted), 2)
                self.assertEqual(posted[0][1].get("parse_mode"), "HTML")
                self.assertNotIn("parse_mode", posted[1][1])
                self.assertLessEqual(len(posted[0][1]["caption"]), notifier.TELEGRAM_CAPTION_MAX_LEN)

    def test_tracker_workflow_uploads_error_screenshots_artifact(self):
        wf_path = os.path.join(SCRIPT_DIR, ".github", "workflows", "tracker.yml")
        with open(wf_path, "r", encoding="utf-8") as f:
            content = f.read()
        self.assertIn("actions/upload-artifact@v4", content)
        self.assertIn(".error_screenshots/", content)
        self.assertIn("if-no-files-found: ignore", content)


class TestNativeHomeProxy(unittest.TestCase):
    def test_verify_proxy_auth_and_connect_tunnel(self):
        import base64
        import home_proxy

        good_hdr = {
            "proxy-authorization": "Basic "
            + base64.b64encode(b"gizproxy:s3cr3t").decode("ascii")
        }
        bad_hdr = {
            "proxy-authorization": "Basic "
            + base64.b64encode(b"gizproxy:wrong").decode("ascii")
        }
        self.assertTrue(home_proxy.verify_proxy_auth(good_hdr, "gizproxy", "s3cr3t"))
        self.assertFalse(home_proxy.verify_proxy_auth(bad_hdr, "gizproxy", "s3cr3t"))
        self.assertFalse(home_proxy.verify_proxy_auth({}, "gizproxy", "s3cr3t"))
        self.assertEqual(
            home_proxy._parse_connect_target("example.com:443"),
            ("example.com", 443),
        )
        self.assertIsNone(home_proxy._parse_connect_target("[::1]:443"))

        async def run_tunnel_test():
            # Start a tiny local IPv4 echo server as upstream target
            async def echo_handler(reader, writer):
                try:
                    data = await reader.read(1024)
                    writer.write(b"ECHO:" + data)
                    await writer.drain()
                finally:
                    writer.close()
                    await writer.wait_closed()

            echo_srv = await asyncio.start_server(echo_handler, "127.0.0.1", 0)
            echo_port = echo_srv.sockets[0].getsockname()[1]

            proxy = home_proxy.IPv4HTTPProxyServer(
                host="127.0.0.1", port=0, username="u1", password="p1"
            )
            await proxy.start()
            try:
                # 1. Missing auth -> 407
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n".encode())
                await w.drain()
                status_line = await r.readline()
                w.close()
                await w.wait_closed()
                self.assertIn(b"407", status_line)

                # 2. Valid auth -> 200 Connection Established + tunnel data
                auth_b64 = base64.b64encode(b"u1:p1").decode("ascii")
                r, w = await asyncio.open_connection("127.0.0.1", proxy.port)
                w.write(
                    f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
                    f"Host: 127.0.0.1:{echo_port}\r\n"
                    f"Proxy-Authorization: Basic {auth_b64}\r\n\r\n".encode()
                )
                await w.drain()
                head = await r.readuntil(b"\r\n\r\n")
                self.assertIn(b"200 Connection Established", head)
                w.write(b"ping")
                await w.drain()
                reply = await r.read(1024)
                w.close()
                await w.wait_closed()
                self.assertEqual(reply, b"ECHO:ping")
            finally:
                await proxy.close()
                echo_srv.close()
                await echo_srv.wait_closed()

        asyncio.run(run_tunnel_test())


if __name__ == "__main__":
    unittest.main()
