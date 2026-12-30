"""Регрессии по нестабильности DDoS-Guard: stub-ответы, refresh кук, HTTP 451.

Сценарии из прода:
- cookie refresh через Playwright умирал ровно по внешнему тайм-ауту
  (бюджет 120 c < суммы внутренних капов браузера), без повтора;
- SearchInstances отдавал 200-й короткий stub (~241 б.) — парсился
  как «0 дел» вместо обновления кук;
- карточка дела получала HTTP 451 — цена иска оставалась None и куки
  НЕ обновлялись (в отличие от поиска);
- не было команды диагностики /health.

Полностью офлайн: сеть, Telegram, браузер и GigaChat не нужны
(функции извлекаются через ast/exec, как в остальных тестах репозитория).
"""
import ast
import logging
import multiprocessing
from multiprocessing.connection import wait as wait_connections
import os
import platform
import random
import signal
import sys
import tempfile
import threading
import time
import types
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]


def functions(path, names, **namespace):
    tree = ast.parse((ROOT / path).read_text())
    tree.body = [
        node for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names
    ]
    for node in tree.body:
        node.decorator_list = []
    exec(compile(tree, str(path), "exec"), namespace)
    return namespace


# ---------------------------------------------------------------------------
# Детектор заглушки DDoS-Guard (services.cases.is_ddos_guard_stub)
# ---------------------------------------------------------------------------

class DdosStubDetectionTests(unittest.TestCase):
    def setUp(self):
        self.ns = functions(
            "enricher/services/cases.py", {"is_ddos_guard_stub"},
            logger=logging.getLogger(__name__),
        )
        self.is_stub = self.ns["is_ddos_guard_stub"]

    def test_challenge_pages_are_stubs(self):
        for html in (
            "<html><head><title>DDoS-Guard</title></head>"
            "<body>Checking your browser, please wait...</body></html>",
            "<html><body><div class='js-challenge'>Just a moment...</div></body></html>",
            "<html><body>__ddg1 verification</body></html>",
            "DDoS-Guard",
        ):
            with self.subTest(html=html[:40]):
                self.assertTrue(self.is_stub(html))

    def test_short_241_byte_challenge_is_stub(self):
        html = "<html><head><title>DDoS-Guard</title></head><body>Please wait</body></html>"
        html = html + "<!--" + "x" * (241 - len(html) - 7) + "-->"
        self.assertEqual(len(html.encode("utf-8")), 241)
        self.assertTrue(self.is_stub(html))

    def test_legit_empty_json_is_not_stub(self):
        # Валидный пустой ответ API — «дел нет», а не заглушка,
        # хотя по размеру он тоже может быть ~241 байт.
        self.assertFalse(self.is_stub('{"rows":[],"totalCount":0}'))

    def test_legit_empty_page_is_not_stub(self):
        self.assertFalse(self.is_stub(
            "<div class='b-found-nothing'>Дела не найдены</div>"
        ))

    def test_real_page_with_captcha_word_is_not_stub(self):
        # Реальная разметка KAD побеждает случайные слова в футере.
        html = (
            "<html><body><table><tr><td class='num'>"
            "<a class='num_case' href='/Card/1'>А60-1/2026</a></td></tr></table>"
            "<footer>captcha policy</footer></body></html>"
        )
        self.assertFalse(self.is_stub(html))

    def test_empty_input_is_not_stub(self):
        self.assertFalse(self.is_stub(""))
        self.assertFalse(self.is_stub("   "))
        self.assertFalse(self.is_stub(None))

    def test_error_subclasses_cookie_expired(self):
        source = (ROOT / "enricher/services/cases.py").read_text()
        self.assertIn("class DdosGuardChallengeError(CookieExpiredError)", source)


class FetchCasesStubTests(unittest.TestCase):
    """fetch_cases_html: 200-я заглушка должна взрываться, а не парситься."""

    CODE = 200

    def _namespace(self, text):
        class CookieExpiredError(Exception):
            pass

        class DdosGuardChallengeError(CookieExpiredError):
            pass

        class HTTPError(Exception):
            response = None

        response = SimpleNamespace(status_code=self.CODE, text=text)
        response.raise_for_status = lambda: None
        session = SimpleNamespace(
            post=Mock(return_value=response),
        )
        cases_ns = functions(
            "enricher/services/cases.py", {"is_ddos_guard_stub"},
            logger=logging.getLogger(__name__),
        )
        ns = functions(
            "enricher/services/cases.py", {"fetch_cases_html"},
            logger=logging.getLogger(__name__),
            session=session, DEFAULT_TIMEOUT=(10, 45), SSL_VERIFY=True,
            requests=SimpleNamespace(HTTPError=HTTPError),
            ProxyConnectionError=type("ProxyConnectionError", (RuntimeError,), {}),
            CookieExpiredError=CookieExpiredError,
            DdosGuardChallengeError=DdosGuardChallengeError,
            is_ddos_guard_stub=cases_ns["is_ddos_guard_stub"],
            redact_proxy_error=lambda error, url: str(error),
            parse_proxy_url=lambda url: None, PROXY_URL=None,
        )
        return ns, CookieExpiredError, DdosGuardChallengeError

    def test_ddos_stub_raises_challenge_error(self):
        ns, cookie_expired, challenge = self._namespace(
            "<html><title>DDoS-Guard</title>Checking your browser</html>"
        )
        with self.assertRaises(challenge):
            ns["fetch_cases_html"](
                "https://kad.arbitr.ru/Kad/SearchInstances", {}, {}, {"Page": 1}, None
            )
        self.assertTrue(issubclass(challenge, cookie_expired))

    def test_legit_empty_json_passes_through(self):
        text = '{"rows":[],"totalCount":0}'
        ns, _, _ = self._namespace(text)
        html = ns["fetch_cases_html"](
            "https://kad.arbitr.ru/Kad/SearchInstances", {}, {}, {"Page": 1}, None
        )
        self.assertEqual(html, text)


# ---------------------------------------------------------------------------
# parser.fetch_cases_by_inn: короткие stub-ответы без маркеров
# ---------------------------------------------------------------------------

class ParserEmptyStubTests(unittest.TestCase):
    def _namespace(self, html):
        import json as json_module

        class CookieExpiredError(Exception):
            pass

        class DdosGuardChallengeError(CookieExpiredError):
            pass

        cases_ns = functions(
            "enricher/services/cases.py", {"is_ddos_guard_stub"},
            logger=logging.getLogger(__name__),
        )
        get_cases = Mock(return_value=([], {}, {}, None, 1, html))
        refresh = Mock()
        ns = functions(
            "core/parser.py", {"fetch_cases_by_inn"},
            COOKIES_FILE="unused", datetime=datetime, timedelta=timedelta,
            ZoneInfo=ZoneInfo, logger=logging.getLogger(__name__),
            get_cases=get_cases, CookieExpiredError=CookieExpiredError,
            DdosGuardChallengeError=DdosGuardChallengeError,
            is_ddos_guard_stub=cases_ns["is_ddos_guard_stub"],
            json=json_module,
            refresh_cookies=refresh, time=Mock(), random=random,
        )
        return ns, refresh, CookieExpiredError

    def test_markerless_241_byte_stub_raises_and_refreshes(self):
        # HTML-заглушка без единого узнаваемого маркера, но < 500 байт:
        # раньше между 50 и 500 байтами это молча давало «0 дел».
        html = "<html><body>" + "x" * 200 + "</body></html>"
        self.assertLess(len(html), 500)
        ns, refresh, cookie_expired = self._namespace(html)
        with self.assertRaises(cookie_expired):
            ns["fetch_cases_by_inn"]("7707083893")
        self.assertEqual(refresh.call_count, 1)

    def test_legit_empty_json_returns_no_cases_without_refresh(self):
        ns, refresh, _ = self._namespace('{"rows":[],"totalCount":0}')
        self.assertEqual(ns["fetch_cases_by_inn"]("7707083893"), [])
        refresh.assert_not_called()

    def test_not_found_page_returns_no_cases(self):
        ns, refresh, _ = self._namespace("Дела не найдены")
        self.assertEqual(ns["fetch_cases_by_inn"]("7707083893"), [])
        refresh.assert_not_called()


# ---------------------------------------------------------------------------
# cookies.get_cookies_via_browser: challenge poll, headless, stealth
# ---------------------------------------------------------------------------

class CookiesChallengeTests(unittest.TestCase):
    def _stubs(self):
        page = Mock()
        page.locator.return_value.first.is_visible.return_value = False
        page.goto.return_value = SimpleNamespace(status=200)
        context = Mock()
        context.new_page.return_value = page
        context.cookies.return_value = [{"name": "a", "value": "b"}]
        browser = Mock()
        browser.new_context.return_value = context
        playwright = Mock()
        playwright.chromium.launch.return_value = browser
        return page, context, browser, playwright

    def _namespace(self, playwright, **overrides):
        class PlaywrightContext:
            def __enter__(self):
                return playwright

            def __exit__(self, *exc_info):
                return False

        constants = dict(
            PAGE_TIMEOUT_MS=45000,
            BROWSER_LAUNCH_TIMEOUT_MS=30000,
            NAVIGATION_SETTLE_MS=0,
            ACTION_SETTLE_MS=0,
            CLICK_RESULT_WAIT_MS=0,
            VISIBILITY_TIMEOUT_MS=0,
            CHALLENGE_WAIT_MS=3000,
            CHALLENGE_POLL_MS=1000,
        )
        constants.update(overrides)
        return functions(
            "enricher/services/cookies.py", {"get_cookies_via_browser"},
            sync_playwright=lambda: PlaywrightContext(),
            logger=logging.getLogger(__name__),
            **constants,
        )

    def test_challenge_clearing_is_polled_then_cookies_collected(self):
        page, context, browser, playwright = self._stubs()
        page.title.side_effect = ["DDoS-Guard", "Картотека арбитражных дел"]
        page.content.side_effect = [
            "<html>Checking your browser...</html>",
            "<html>kad.arbitr.ru search form</html>",
        ]
        ns = self._namespace(playwright)
        data = ns["get_cookies_via_browser"](
            "https://kad.arbitr.ru/", None, "UA", headless=True
        )
        self.assertEqual(data["cookies"], {"a": "b"})
        self.assertGreaterEqual(page.wait_for_timeout.call_count, 1)
        # headless пробрасывается именно параметром запуска, а не флагом-аргументом
        self.assertIs(playwright.chromium.launch.call_args.kwargs["headless"], True)
        # Профиль: вьюпорт 1920x1080, локаль ru-RU, stealth init-script задан
        new_context_kwargs = browser.new_context.call_args.kwargs
        self.assertEqual(new_context_kwargs["viewport"], {"width": 1920, "height": 1080})
        self.assertEqual(new_context_kwargs["locale"], "ru-RU")
        context.add_init_script.assert_called_once()
        self.assertIn("webdriver", context.add_init_script.call_args.args[0])
        browser.close.assert_called_once()
        context.close.assert_called_once()

    def test_challenge_that_never_clears_raises_with_title(self):
        page, context, browser, playwright = self._stubs()
        page.title.side_effect = lambda: "DDoS-Guard"
        page.content.side_effect = lambda: "<html>Checking your browser</html>"
        ns = self._namespace(playwright, CHALLENGE_WAIT_MS=2000)
        with self.assertRaises(RuntimeError) as raised:
            ns["get_cookies_via_browser"](
                "https://kad.arbitr.ru/", None, "UA", headless=True
            )
        self.assertIn("DDoS-Guard challenge", str(raised.exception))
        self.assertIn("DDoS-Guard", str(raised.exception))  # title в сообщении
        browser.close.assert_called_once()
        context.close.assert_called_once()

    def test_headless_is_default(self):
        page, context, browser, playwright = self._stubs()
        page.title.return_value = "Картотека"
        page.content.return_value = "<html>kad</html>"
        ns = self._namespace(playwright)
        ns["get_cookies_via_browser"]("https://kad.arbitr.ru/", None, "UA")
        self.assertIs(playwright.chromium.launch.call_args.kwargs["headless"], True)

    def test_goto_is_domcontentloaded_with_strict_timeout(self):
        source = (ROOT / "enricher/services/cookies.py").read_text()
        self.assertIn("wait_until='domcontentloaded'", source)
        self.assertNotIn("networkidle", source.split("def get_cookies_via_browser")[1].split("def load_cookies")[0])


# ---------------------------------------------------------------------------
# parser.refresh_cookies: один повтор после CookieRefreshTimeout
# ---------------------------------------------------------------------------

class ParserRefreshRetryTests(unittest.TestCase):
    def _namespace(self, browser, saved, counter_file):
        class CookieRefreshTimeout(TimeoutError):
            pass

        class CookieRefreshError(RuntimeError):
            pass

        mp_proxy = SimpleNamespace(
            get_context=lambda _method: multiprocessing.get_context("fork")
        )
        return functions(
            "core/parser.py",
            {"refresh_cookies", "_refresh_worker", "_terminate_process"},
            multiprocessing=mp_proxy,
            wait_connections=wait_connections,
            os=os, signal=signal, logging=logging, time=time,
            PROCESS_TERMINATE_GRACE_SECONDS=0.2,
            _refresh_guard=threading.Lock(),
            get_cookies_via_browser=browser,
            logger=logging.getLogger("parser.retry.test"),
            CookieRefreshTimeout=CookieRefreshTimeout,
            CookieRefreshError=CookieRefreshError,
            save_cookies=saved, COOKIES_FILE="unused",
            COOKIE_REFRESH_TIMEOUT=60,
            COOKIE_REFRESH_RETRY_DELAY_SECONDS=0,
            START_URL="https://kad.arbitr.ru/", USER_AGENT="UA",
            platform=platform, PROXY_URL=None,
            parse_proxy_url=lambda proxy_url: None,
            redact_proxy_error=lambda error, proxy_url: str(error),
            _counter_file=counter_file,
        )

    @staticmethod
    def _bump(counter_file):
        try:
            n = int(Path(counter_file).read_text().strip() or "0")
        except (OSError, ValueError):
            n = 0
        Path(counter_file).write_text(str(n + 1))
        return n + 1

    def test_timeout_is_retried_once_and_then_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            counter = os.path.join(tmp, "calls.txt")

            def browser(**kwargs):
                if self._bump(counter) == 1:
                    time.sleep(30)  # первая попытка висит > бюджета 0.5 c
                return {"cookies": {"session": "fresh"}, "cookiesRaw": []}

            saved = Mock()
            ns = self._namespace(browser, saved, counter)
            began = time.monotonic()
            with self.assertLogs("parser.retry.test", level="ERROR") as logs:
                ns["refresh_cookies"](0.5)
            self.assertLess(time.monotonic() - began, 10)
            saved.assert_called_once()
            self.assertEqual(int(Path(counter).read_text()), 2)
            self.assertTrue(any("повторная попытка" in line for line in logs.output))

    def test_non_timeout_error_is_not_retried(self):
        with tempfile.TemporaryDirectory() as tmp:
            counter = os.path.join(tmp, "calls.txt")

            def browser(**kwargs):
                self._bump(counter)
                return {"cookies": {}, "cookiesRaw": []}

            saved = Mock()
            ns = self._namespace(browser, saved, counter)
            with self.assertRaises(RuntimeError):
                ns["refresh_cookies"](5)
            self.assertEqual(int(Path(counter).read_text()), 1)
            saved.assert_not_called()


# ---------------------------------------------------------------------------
# checker._fetch_claim_amount: HTTP 451 -> refresh_cookies -> повтор
# ---------------------------------------------------------------------------

class Checker451Tests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: sys.modules.get(k)
            for k in ("services", "services.case_details", "services.cases", "services.cookies")
        }
        self.details = types.ModuleType("services.case_details")
        services = types.ModuleType("services")
        services.case_details = self.details
        sys.modules["services"] = services
        sys.modules["services.case_details"] = self.details
        self.fetch_cookies_seen = []

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def _namespace(self, refresh):
        return functions(
            "core/checker.py", {"_fetch_claim_amount"},
            logger=logging.getLogger(__name__),
            refresh_cookies=refresh,
            _build_case_details_context=lambda: ({"session": "fresh"}, {}, None),
        )

    def test_451_refreshes_cookies_and_retries_card(self):
        calls = {"n": 0}

        def fetch(url, **kw):
            calls["n"] += 1
            # Копия: checker после refresh обновляет dict кук вызывающего
            # кода на месте, поэтому храним снимок на момент вызова.
            seen = kw.get("cookies")
            self.fetch_cookies_seen.append(dict(seen) if isinstance(seen, dict) else seen)
            if calls["n"] == 1:
                raise RuntimeError("HTTP 451 while fetching case details")
            return "<html>card</html>"

        self.details.fetch_case_html = fetch
        self.details.parse_case_details = lambda html: {"claim_amount": 123.5}
        refresh = Mock()
        ns = self._namespace(refresh)
        result = ns["_fetch_claim_amount"](
            "/Card/1", ({"session": "stale"}, {}, None)
        )
        self.assertEqual(result, "123.5")
        refresh.assert_called_once_with()
        self.assertEqual(calls["n"], 2)
        self.assertEqual(self.fetch_cookies_seen[0], {"session": "stale"})
        self.assertEqual(self.fetch_cookies_seen[1], {"session": "fresh"})

    def test_451_with_failed_refresh_skips_claim_not_raise(self):
        self.details.fetch_case_html = Mock(
            side_effect=RuntimeError("HTTP 451 while fetching case details")
        )
        self.details.parse_case_details = lambda html: {"claim_amount": 1.0}
        refresh = Mock(side_effect=RuntimeError("refresh boom"))
        ns = self._namespace(refresh)
        with self.assertLogs(level="WARNING"):
            result = ns["_fetch_claim_amount"](
                "/Card/1", ({"session": "stale"}, {}, None)
            )
        self.assertIsNone(result)
        refresh.assert_called_once_with()

    def test_other_errors_still_return_none_without_refresh(self):
        self.details.fetch_case_html = Mock(side_effect=RuntimeError("boom"))
        self.details.parse_case_details = lambda html: {"claim_amount": 1.0}
        refresh = Mock()
        ns = self._namespace(refresh)
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(
                ns["_fetch_claim_amount"]("/Card/1", ({"s": 1}, {}, None))
            )
        refresh.assert_not_called()


# ---------------------------------------------------------------------------
# /health: диагностика без раскрытия credentials прокси
# ---------------------------------------------------------------------------

class HealthCheckTests(unittest.TestCase):
    SECRET = "s3cr3t-pa55"

    def setUp(self):
        self._saved_modules = {
            k: sys.modules.get(k)
            for k in ("config", "core.parser", "services", "services.cases", "services.cookies")
        }
        self._cookies_path = str(ROOT / "requirements.txt")  # существует

        config_mod = types.ModuleType("config")
        config_mod.PROXY_URL = f"http://user:{self.SECRET}@proxy.example:1234"
        sys.modules["config"] = config_mod

        parser_mod = types.ModuleType("core.parser")
        parser_mod.COOKIES_FILE = self._cookies_path
        sys.modules["core.parser"] = parser_mod

        services = types.ModuleType("services")
        cases_mod = types.ModuleType("services.cases")
        cookies_mod = types.ModuleType("services.cookies")
        cookies_mod.load_cookies = lambda path: {"sid": "x"}
        cases_mod.build_cases_request = lambda **kw: (
            "https://kad.arbitr.ru/Kad/SearchInstances", {}, {"Page": 1}, None
        )
        self.cases_mod = cases_mod
        services.cases = cases_mod
        services.cookies = cookies_mod
        sys.modules["services"] = services
        sys.modules["services.cases"] = cases_mod
        sys.modules["services.cookies"] = cookies_mod
        self.ns = functions(
            "bot/handlers.py", {"_run_health_checks"}, os=os,
        )

    def tearDown(self):
        for key, value in self._saved_modules.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def test_health_reports_masked_proxy_and_expired_cookies(self):
        class DdosGuardChallengeError(Exception):
            pass

        def fetch(*args):
            raise DdosGuardChallengeError("DDoS-Guard stub instead of results")

        self.cases_mod.fetch_cases_html = fetch
        lines = self.ns["_run_health_checks"]()
        joined = "\n".join(lines)
        self.assertIn("proxy.example:1234", joined)
        self.assertNotIn(self.SECRET, joined)
        self.assertIn("ПРОТУХЛИ", joined)

    def test_health_reports_valid_cookies(self):
        self.cases_mod.fetch_cases_html = lambda *args: "<html>ok</html>"
        lines = self.ns["_run_health_checks"]()
        joined = "\n".join(lines)
        self.assertIn("валидны", joined)
        self.assertNotIn(self.SECRET, joined)


class BudgetAlignmentTests(unittest.TestCase):
    def test_refresh_timeout_defaults_are_aligned(self):
        parser_src = (ROOT / "core/parser.py").read_text()
        config_src = (ROOT / "config.py").read_text()
        self.assertIn('COOKIE_REFRESH_TIMEOUT", "180"', parser_src)
        self.assertIn('COOKIE_REFRESH_TIMEOUT", "180"', config_src)
        self.assertIn("COOKIE_REFRESH_RETRY_DELAY_SECONDS", parser_src)


if __name__ == "__main__":
    unittest.main()
