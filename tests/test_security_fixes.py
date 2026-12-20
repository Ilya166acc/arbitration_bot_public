"""Offline regression tests; no Telegram, browser or KAD access required."""
import ast
import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from html import escape
import json
import logging
import multiprocessing
from multiprocessing.connection import wait as wait_connections
import os
from pathlib import Path
import platform
import random
import re
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
from threading import Lock
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]


def functions(path, names, **namespace):
    tree = ast.parse((ROOT / path).read_text())
    tree.body = [node for node in tree.body if isinstance(
        node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in names]
    for node in tree.body:
        node.decorator_list = []
    exec(compile(tree, str(path), 'exec'), namespace)
    return namespace


class SecurityFixTests(unittest.TestCase):
    def test_inn_checksums_and_html(self):
        ns = functions('bot/handlers.py', {'is_valid_inn', 'html_value'}, escape=escape)
        for inn in ('7707083893', '500100732259'):
            self.assertTrue(ns['is_valid_inn'](inn))
            self.assertFalse(ns['is_valid_inn'](inn[:-1] + str((int(inn[-1]) + 1) % 10)))
        for inn in ('<b>123</b>', '１２３４５６７８９０', '123', ''):
            self.assertFalse(ns['is_valid_inn'](inn))
        self.assertEqual(ns['html_value']('<b>A&B_*'), '&lt;b&gt;A&amp;B_*')
        self.assertEqual(ns['html_value'](None), '—')

    def test_add_inn_and_name(self):
        """`/add <ИНН> <Название>`: имя с пробелами, период всегда 30 дней."""
        add_client = Mock(return_value=True)
        ns = functions('bot/handlers.py', {'cmd_add', 'is_valid_inn', 'html_value'},
                       asyncio=asyncio, Message=object, CommandObject=object, escape=escape,
                       add_client=add_client)

        def call(args):
            message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
            asyncio.run(ns['cmd_add'](message, SimpleNamespace(args=args)))
            return message

        # Пустой вызов и неверный ИНН (в т.ч. битая контрольная сумма).
        for args in ('', '   ', '123', '<b>123</b>', '7707083894 ООО «Ромашка»'):
            message = call(args)
            add_client.assert_not_called()
            self.assertTrue(message.answer.called)

        # Название из нескольких слов сохраняется целиком, days_back = 30.
        call('7707083893 ООО «Ромашка» и Ко')
        self.assertEqual(
            add_client.call_args.args,
            (1, '7707083893', 'ООО «Ромашка» и Ко', 30),
        )

        # Обратная совместимость: только ИНН -> название по умолчанию.
        call('7707083893')
        self.assertEqual(
            add_client.call_args.args,
            (1, '7707083893', 'Клиент (ИНН 7707083893)', 30),
        )

    def test_challenge_retry_empty_results_and_pagination(self):
        class CookieExpiredError(Exception):
            pass
        refresh = Mock()
        clock = Mock()
        get_cases = Mock()
        ns = functions('core/parser.py', {'fetch_cases_by_inn'},
                       COOKIES_FILE='unused', datetime=datetime, timedelta=timedelta,
                       ZoneInfo=ZoneInfo, logger=logging.getLogger(__name__),
                       get_cases=get_cases, CookieExpiredError=CookieExpiredError,
                       refresh_cookies=refresh, time=clock, random=random)
        for html in ('', '<html>DDoS-Guard</html>'):
            get_cases.return_value = ([], {}, {}, None, 1, html)
            with self.assertRaises(CookieExpiredError):
                ns['fetch_cases_by_inn']('7707083893')
        self.assertEqual(refresh.call_count, 2)
        get_cases.return_value = ([], {}, {}, None, 1, 'Дела не найдены')
        self.assertEqual(ns['fetch_cases_by_inn']('7707083893'), [])
        clock.reset_mock()
        get_cases.side_effect = [([{'caseNumber': 'A'}], {}, {}, None, 2, 'num_case'),
                                ([{'caseNumber': 'B'}], {}, {}, None, 2, 'num_case')]
        self.assertEqual(len(ns['fetch_cases_by_inn']('7707083893')), 2)
        delay = clock.sleep.call_args.args[0]
        self.assertTrue(2 <= delay <= 4)

    def test_atomic_cookie_file(self):
        ns = functions('enricher/services/cookies.py', {'save_cookies', 'load_cookies'},
                       os=os, json=json, _cookie_write_lock=Lock())
        with tempfile.TemporaryDirectory() as directory:
            path = os.path.join(directory, 'cookies.json')
            ns['save_cookies'](path, {'cookies': {'session': 'old'}})
            ns['save_cookies'](path, {'cookies': {'session': 'new'}})
            self.assertEqual(ns['load_cookies'](path), {'session': 'new'})
            self.assertFalse(os.path.exists(path + '.tmp'))

    def test_checker_nullable_fields_and_client_delay(self):
        clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock())
        add_case = Mock(return_value=True)
        ns = functions('core/checker.py', {'check_all_clients', '_case_data_from_row'}, Dict=dict, List=list,
                       sqlite3=sqlite3,
                       _build_case_details_context=lambda: None,
                       _fetch_claim_amount=lambda *a, **kw: None,
                       get_cases_by_client=lambda *a, **kw: [],
                       DEFAULT_CHECK_TIMEOUT_SECONDS=450,
                       get_all_clients=lambda _: [dict(inn='1', name='A'), dict(inn='2', name='B')],
                       fetch_cases_by_inn=lambda *a, **kw: [dict(caseNumber='X', plaintiffs=None, respondents=None)],
                       case_exists=lambda *a: False, add_case=add_case, time=clock,
                       get_ai_summary=lambda *a, **kw: 'Резюме ИИ',
                       random=random, logger=logging.getLogger(__name__), CookieExpiredError=RuntimeError)
        results, errors = ns['check_all_clients'](1)
        self.assertFalse(errors)
        self.assertEqual(results['A'][0]['court'], '—')
        self.assertEqual(results['A'][0]['receipt_date'], '—')
        self.assertEqual(results['A'][0]['plaintiff'], '')
        clock.sleep.assert_called_once()

    def test_checker_saves_null_ai_summary_when_gigachat_unavailable(self):
        clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock())
        add_case = Mock(return_value=True)
        ns = functions('core/checker.py', {'check_all_clients', '_case_data_from_row'}, Dict=dict, List=list,
                       sqlite3=sqlite3,
                       _build_case_details_context=lambda: None,
                       _fetch_claim_amount=lambda *a, **kw: None,
                       get_cases_by_client=lambda *a, **kw: [],
                       DEFAULT_CHECK_TIMEOUT_SECONDS=450,
                       get_all_clients=lambda _: [dict(inn='1', name='A')],
                       fetch_cases_by_inn=lambda *a, **kw: [dict(caseNumber='X')],
                       case_exists=lambda *a: False, add_case=add_case, time=clock,
                       get_ai_summary=lambda *a, **kw: None,
                       random=random, logger=logging.getLogger(__name__), CookieExpiredError=RuntimeError)

        results, errors = ns['check_all_clients'](1)

        self.assertFalse(errors)
        self.assertIsNone(add_case.call_args.args[1]['ai_summary'])  # в БД уйдёт NULL
        self.assertIsNone(results['A'][0]['ai_summary'])

    def test_checker_continues_when_database_error_occurred(self):
        clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock())
        add_case = Mock(return_value=True)
        ns = functions('core/checker.py', {'check_all_clients', '_case_data_from_row'}, Dict=dict, List=list,
                       _build_case_details_context=lambda: None,
                       _fetch_claim_amount=lambda *a, **kw: None,
                       get_cases_by_client=lambda *a, **kw: [],
                       DEFAULT_CHECK_TIMEOUT_SECONDS=450,
                       sqlite3=sqlite3,
                       get_all_clients=lambda _: [dict(inn='1', name='A')],
                       fetch_cases_by_inn=lambda *a, **kw: [dict(caseNumber='X'), dict(caseNumber='Y')],
                       case_exists=lambda *a: False,
                       add_case=add_case, time=clock,
                       get_ai_summary=lambda *a, **kw: None,
                       random=random, logger=logging.getLogger(__name__), CookieExpiredError=RuntimeError)

        def flaky_add(user_id, case_data):
            if case_data['case_number'] == 'X':
                raise sqlite3.OperationalError('database is locked')
            return True

        ns['add_case'] = flaky_add
        results, errors = ns['check_all_clients'](1)

        self.assertTrue(any('Ошибка БД' in error for error in errors))
        self.assertEqual([case['case_number'] for case in results['A']], ['Y'])

    def test_checker_stops_at_deadline(self):
        # deadline считается от первого monotonic(); второй клиент
        # проверяется уже после истечения бюджета времени.
        ticks = iter([0.0, 0.0, 1000.0])
        fetch = Mock(return_value=[])
        ns = functions('core/checker.py', {'check_all_clients', '_case_data_from_row'}, Dict=dict, List=list,
                       _build_case_details_context=lambda: None,
                       _fetch_claim_amount=lambda *a, **kw: None,
                       get_cases_by_client=lambda *a, **kw: [],
                       DEFAULT_CHECK_TIMEOUT_SECONDS=450,
                       sqlite3=sqlite3,
                       get_all_clients=lambda _: [dict(inn='1', name='A'), dict(inn='2', name='B')],
                       fetch_cases_by_inn=fetch,
                       case_exists=lambda *a: False, add_case=Mock(return_value=True),
                       time=SimpleNamespace(monotonic=lambda: next(ticks), sleep=Mock()),
                       get_ai_summary=lambda *a, **kw: None,
                       random=random, logger=logging.getLogger(__name__), CookieExpiredError=RuntimeError)

        results, errors = ns['check_all_clients'](1, timeout_seconds=60)

        self.assertEqual(results, {})
        self.assertEqual(fetch.call_count, 1)  # второго клиента не начинаем
        self.assertTrue(any('тайм-аут' in error for error in errors))

    def test_checker_client_limit_defaults_to_twenty(self):
        tree = ast.parse((ROOT / 'core/checker.py').read_text())
        check = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == 'check_all_clients'
        )
        defaults = {arg.arg: default for arg, default in
                    zip(check.args.args[-len(check.args.defaults):], check.args.defaults)}
        self.assertEqual(ast.literal_eval(defaults['max_clients']), 20)
        self.assertIn('timeout_seconds', defaults)


class ReliabilityTests(unittest.TestCase):
    """Регрессии по зависаниям: тайм-ауты Playwright, фоновые проверки, cleanup."""

    # ---------- Playwright: тайм-ауты и закрытие браузера ----------

    @staticmethod
    def _browser_stubs():
        page = Mock()
        page.locator.return_value.first.is_visible.return_value = False
        context = Mock()
        context.new_page.return_value = page
        context.cookies.return_value = [{'name': 'a', 'value': 'b'}]
        browser = Mock()
        browser.new_context.return_value = context
        playwright = Mock()
        playwright.chromium.launch.return_value = browser
        return page, context, browser, playwright

    @staticmethod
    def _cookie_namespace(playwright):
        class PlaywrightContext:
            def __enter__(self):
                return playwright

            def __exit__(self, *exc_info):
                return False

        return functions(
            'enricher/services/cookies.py', {'get_cookies_via_browser'},
            sync_playwright=lambda: PlaywrightContext(),
            logger=logging.getLogger(__name__),
            PAGE_TIMEOUT_MS=45000,
            BROWSER_LAUNCH_TIMEOUT_MS=30000,
            NAVIGATION_SETTLE_MS=3000,
            ACTION_SETTLE_MS=500,
            CLICK_RESULT_WAIT_MS=4000,
            VISIBILITY_TIMEOUT_MS=2000,
        )

    def test_playwright_default_timeouts_and_strict_goto(self):
        page, context, browser, playwright = self._browser_stubs()
        ns = self._cookie_namespace(playwright)
        data = ns['get_cookies_via_browser']('https://kad.arbitr.ru/', None, 'UA', headless=True)

        self.assertEqual(data['cookies'], {'a': 'b'})
        self.assertNotIn('timeout', browser.new_context.call_args.kwargs)
        context.set_default_timeout.assert_called_once_with(45000)
        context.set_default_navigation_timeout.assert_called_once_with(45000)
        page.set_default_timeout.assert_called_once_with(45000)
        page.set_default_navigation_timeout.assert_called_once_with(45000)
        self.assertEqual(page.goto.call_args.kwargs['timeout'], 45000)
        self.assertEqual(playwright.chromium.launch.call_args.kwargs['timeout'], 30000)
        browser.close.assert_called_once()
        context.close.assert_called_once()

    def test_playwright_timeout_defaults_are_strict(self):
        source = (ROOT / 'enricher/services/cookies.py').read_text()
        self.assertIn('context.set_default_timeout(PAGE_TIMEOUT_MS)', source)
        self.assertIn('context.set_default_navigation_timeout(PAGE_TIMEOUT_MS)', source)
        self.assertIn('page.set_default_timeout(PAGE_TIMEOUT_MS)', source)
        self.assertIn('page.set_default_navigation_timeout(PAGE_TIMEOUT_MS)', source)
        self.assertIn('PLAYWRIGHT_PAGE_TIMEOUT_MS", "60000"', source)
        self.assertIn('PLAYWRIGHT_LAUNCH_TIMEOUT_MS", "30000"', source)
        self.assertIn('page.goto(', source)
        self.assertIn('timeout=PAGE_TIMEOUT_MS', source)

    def test_playwright_browser_closed_on_critical_error(self):
        page, context, browser, playwright = self._browser_stubs()
        context.cookies.side_effect = RuntimeError('target closed')
        ns = self._cookie_namespace(playwright)
        data = ns['get_cookies_via_browser']('https://kad.arbitr.ru/', None, 'UA')

        self.assertEqual(data, {'cookies': {}, 'cookiesRaw': []})
        browser.close.assert_called_once()
        context.close.assert_called_once()

    # ---------- Обновление кук: жёсткий тайм-аут и multiprocessing ----------

    @staticmethod
    def _parser_namespace(browser, *, guard=None, saved=None, grace_seconds=0.2):
        class CookieRefreshTimeout(TimeoutError):
            pass

        class CookieRefreshError(RuntimeError):
            pass

        # В оффлайн-тестах функции загружаются через ast/exec, поэтому для
        # запуска реального дочернего процесса используем fork-контекст.
        mp_proxy = SimpleNamespace(
            get_context=lambda _method: multiprocessing.get_context('fork')
        )
        ns = functions(
            'core/parser.py',
            {'refresh_cookies', '_refresh_worker', '_terminate_process'},
            multiprocessing=mp_proxy,
            wait_connections=wait_connections,
            os=os,
            signal=signal,
            logging=logging,
            PROCESS_TERMINATE_GRACE_SECONDS=grace_seconds,
            _refresh_guard=guard if guard is not None else threading.Lock(),
            get_cookies_via_browser=browser,
            logger=logging.getLogger(__name__),
            CookieRefreshTimeout=CookieRefreshTimeout,
            CookieRefreshError=CookieRefreshError,
            save_cookies=saved if saved is not None else Mock(),
            COOKIES_FILE='unused',
            COOKIE_REFRESH_TIMEOUT=60,
            START_URL='https://kad.arbitr.ru/',
            USER_AGENT='UA',
            platform=platform,
            PROXY_URL=None,
            parse_proxy_url=lambda proxy_url: None,
            redact_proxy_error=lambda error, proxy_url: str(error),
        )
        return ns, CookieRefreshTimeout, CookieRefreshError

    def test_cookie_refresh_uses_spawn_daemon_process_and_releases_lock_in_finally(self):
        source = (ROOT / 'core/parser.py').read_text()
        self.assertIn('multiprocessing.get_context("spawn")', source)
        self.assertIn('daemon=True', source)
        self.assertIn('proc.terminate()', source)
        self.assertIn('proc.kill()', source)
        self.assertIn('_refresh_guard.release()', source)
        self.assertNotIn('ThreadPoolExecutor', source)

    def test_refresh_worker_does_not_touch_refresh_guard(self):
        # В дочернем процессе (spawn) _refresh_guard не захвачен;
        # любой вызов release() в _refresh_worker привёл бы к RuntimeError.
        tree = ast.parse((ROOT / 'core/parser.py').read_text())
        worker_node = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == '_refresh_worker'
        )
        worker_names = {
            node.id for node in ast.walk(worker_node) if isinstance(node, ast.Name)
        }
        self.assertNotIn('_refresh_guard', worker_names)

        # Прямой запуск _refresh_worker с незахваченным _refresh_guard
        # (имитация дочернего spawn-процесса) не должен падать.
        guard = threading.Lock()
        parent_conn, child_conn = multiprocessing.Pipe(duplex=False)
        ns, _, _ = self._parser_namespace(
            lambda **kwargs: {'cookies': {'sid': 'ok'}},
            guard=guard,
        )
        # Не вызываем os.setsid() и не мутируем root-логгер процесса test runner.
        ns['os'] = SimpleNamespace(getenv=os.getenv)
        ns['logging'] = SimpleNamespace(
            getLogger=lambda *a, **kw: SimpleNamespace(handlers=[object()]),
            basicConfig=Mock(),
        )
        try:
            ns['_refresh_worker'](child_conn, True, False, None)
            self.assertEqual(parent_conn.recv(), {'ok': True, 'data': {'cookies': {'sid': 'ok'}}})
            self.assertFalse(guard.locked())
        finally:
            parent_conn.close()

    def test_refresh_guard_released_even_if_terminate_raises(self):
        guard = threading.Lock()
        ns, _, _ = self._parser_namespace(
            lambda **kwargs: {'cookies': {'sid': 'ok'}},
            guard=guard,
        )
        ns['_terminate_process'] = Mock(side_effect=RuntimeError('cleanup boom'))
        with self.assertRaisesRegex(RuntimeError, 'cleanup boom'):
            ns['refresh_cookies'](5)
        self.assertTrue(guard.acquire(blocking=False))
        guard.release()

    def test_cookie_refresh_hard_timeout_kills_process_and_releases_lock(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            pid_file = os.path.join(tmpdir, 'grandchild.pid')

            def hanging_browser(**kwargs):
                # Игнорируем SIGTERM, чтобы проверить принудительный SIGKILL.
                signal.signal(signal.SIGTERM, signal.SIG_IGN)
                child = subprocess.Popen(['sleep', '60'])
                with open(pid_file, 'w', encoding='utf-8') as f:
                    f.write(str(child.pid))
                time.sleep(60)
                return {'cookies': {'session': 'x'}}

            saved = Mock()
            guard = threading.Lock()
            ns, CookieRefreshTimeout, _ = self._parser_namespace(
                hanging_browser, guard=guard, saved=saved, grace_seconds=0.2,
            )

            began = time.monotonic()
            with self.assertRaises(TimeoutError) as ctx:
                ns['refresh_cookies'](0.4)
            elapsed = time.monotonic() - began
            self.assertLess(elapsed, 3.0)
            self.assertIsInstance(ctx.exception, CookieRefreshTimeout)
            saved.assert_not_called()

            # Главный фикс lock poisoning: после убийства зависшего процесса
            # _refresh_guard сразу освобождён.
            self.assertTrue(guard.acquire(blocking=False))
            guard.release()

            # Дочерний процесс (имитация Chromium) тоже убит.
            if os.path.exists(pid_file):
                grandchild_pid = int(Path(pid_file).read_text().strip())
                time.sleep(0.1)
                with self.assertRaises(ProcessLookupError):
                    os.kill(grandchild_pid, 0)

            # Следующая попытка обновления не блокируется и проходит успешно.
            ns['get_cookies_via_browser'] = lambda **kwargs: {'cookies': {'session': 'fresh'}}
            ns['refresh_cookies'](5)
            saved.assert_called_once_with('unused', {'cookies': {'session': 'fresh'}})
            self.assertTrue(guard.acquire(blocking=False))
            guard.release()

    def test_cookie_refresh_blocks_concurrent_call_while_active(self):
        guard = threading.Lock()
        saved = Mock()
        ns, CookieRefreshTimeout, _ = self._parser_namespace(
            lambda **kwargs: {'cookies': {'session': 'ok'}},
            guard=guard,
            saved=saved,
        )
        # Имитируем активную попытку обновления в другом потоке.
        self.assertTrue(guard.acquire(blocking=False))
        try:
            with self.assertRaises(CookieRefreshTimeout) as ctx:
                ns['refresh_cookies'](5)
            self.assertIn('Предыдущая попытка обновления кук', str(ctx.exception))
        finally:
            guard.release()

    def test_cookie_refresh_handles_worker_crash_without_hanging(self):
        def crashing_browser(**kwargs):
            os._exit(137)

        guard = threading.Lock()
        saved = Mock()
        ns, _, CookieRefreshError = self._parser_namespace(
            crashing_browser, guard=guard, saved=saved,
        )
        began = time.monotonic()
        with self.assertRaises(CookieRefreshError):
            ns['refresh_cookies'](10)
        self.assertLess(time.monotonic() - began, 3.0)
        saved.assert_not_called()
        self.assertTrue(guard.acquire(blocking=False))
        guard.release()

    def test_cookie_refresh_rejects_empty_cookies(self):
        saved = Mock()
        guard = threading.Lock()
        ns, _, CookieRefreshError = self._parser_namespace(
            lambda **kwargs: {'cookies': {}, 'cookiesRaw': []},
            guard=guard,
            saved=saved,
        )
        with self.assertRaises(CookieRefreshError):
            ns['refresh_cookies'](10)
        saved.assert_not_called()
        self.assertTrue(guard.acquire(blocking=False))
        guard.release()

    # ---------- Пагинация ----------

    def test_pagination_is_capped(self):
        clock = Mock()
        get_cases = Mock(return_value=([{'caseNumber': 'A'}], {}, {}, None, 999, 'num_case'))

        def refresh():  # куки валидны — обновление не требуется
            raise AssertionError('refresh_cookies не должен вызываться')

        ns = functions(
            'core/parser.py', {'fetch_cases_by_inn'},
            COOKIES_FILE='unused', datetime=datetime, timedelta=timedelta,
            ZoneInfo=ZoneInfo, logger=logging.getLogger(__name__),
            get_cases=get_cases, CookieExpiredError=RuntimeError,
            refresh_cookies=refresh, time=clock, random=random,
        )

        cases = ns['fetch_cases_by_inn']('7707083893', max_pages=3)

        self.assertEqual(len(cases), 3)
        self.assertEqual(get_cases.call_count, 3)  # 999 страниц не листаем

    def test_cookie_refresh_timeout_is_not_retried(self):
        get_cases = Mock(return_value=([], {}, {}, None, 1, ''))
        refresh = Mock(side_effect=TimeoutError('обновление кук не завершилось за 60 с'))
        ns = functions(
            'core/parser.py', {'fetch_cases_by_inn'},
            COOKIES_FILE='unused', datetime=datetime, timedelta=timedelta,
            ZoneInfo=ZoneInfo, logger=logging.getLogger(__name__),
            get_cases=get_cases, CookieExpiredError=RuntimeError,
            refresh_cookies=refresh, time=Mock(), random=random,
        )

        with self.assertRaises(TimeoutError):
            ns['fetch_cases_by_inn']('7707083893')

        self.assertEqual(refresh.call_count, 1)

    # ---------- Проверка клиентов ----------

    def test_checker_aborts_on_cookie_refresh_timeout(self):
        clock = SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock())
        fetch = Mock(side_effect=TimeoutError('куки не обновились за 60 с'))
        ns = functions(
            'core/checker.py', {'check_all_clients', '_case_data_from_row'}, Dict=dict, List=list,
                       _build_case_details_context=lambda: None,
                       _fetch_claim_amount=lambda *a, **kw: None,
                       get_cases_by_client=lambda *a, **kw: [],
            DEFAULT_CHECK_TIMEOUT_SECONDS=450,
            get_all_clients=lambda _: [dict(inn='1', name='A'), dict(inn='2', name='B')],
            fetch_cases_by_inn=fetch,
            case_exists=lambda *a: False,
            add_case=Mock(return_value=True),
            time=clock,
            random=random,
            logger=logging.getLogger(__name__),
            CookieExpiredError=RuntimeError,
        )

        results, errors = ns['check_all_clients'](1)

        self.assertEqual(results, {})
        self.assertEqual(fetch.call_count, 1)  # второго клиента уже не проверяем
        self.assertTrue(any('тайм-аут' in error for error in errors))

    def test_cmd_check_timeout_reports_and_releases_lock(self):
        gate = threading.Event()

        def hanging_check(user_id, timeout_seconds=None):
            gate.wait(30)  # «зависшая» проверка: снимаем вручную в конце теста
            return {}, []

        locks = defaultdict(asyncio.Lock)
        busy_flags = defaultdict(threading.Event)
        pool = ThreadPoolExecutor(max_workers=2)
        ns = functions(
            'bot/handlers.py', {'cmd_check', '_check_in_thread'},
            Message=object,
            CommandObject=object,
            asyncio=asyncio,
            logger=logging.getLogger(__name__),
            _user_locks=locks,
            _user_busy=busy_flags,
            _scrape_pool=pool,
            CHECK_TIMEOUT_SECONDS=0.1,
            check_all_clients=hanging_check,
            html_value=lambda value: escape(str(value)),
            send_long_message=AsyncMock(),
            set_last_check_time=Mock(),
            format_new_cases_report=lambda results: 'отчёт',
        )
        check_lock = locks[1]
        busy = busy_flags[1]
        message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())

        def run(coro):
            # asyncio.run() при закрытии ждёт default executor, а он занят
            # «зависшей» проверкой — поэтому закрываем цикл без ожидания.
            loop = asyncio.new_event_loop()
            try:
                return loop.run_until_complete(coro)
            finally:
                loop.close()

        run(ns['cmd_check'](message))

        answers = ' '.join(str(call.args[0]) for call in message.answer.call_args_list)
        self.assertIn('Проверка прервана из-за тайм-аута', answers)
        self.assertFalse(check_lock.locked())  # lock не утекает
        self.assertTrue(busy.is_set())  # поток ещё жив

        second = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
        run(ns['cmd_check'](second))
        self.assertIn('уже выполняется', second.answer.call_args.args[0])

        gate.set()
        try:
            for _ in range(200):
                if not busy.is_set():
                    break
                time.sleep(0.05)
            self.assertFalse(busy.is_set())
            self.assertFalse(check_lock.locked())
        finally:
            pool.shutdown(wait=True)

    def test_cmd_check_uses_dedicated_scrape_pool(self):
        tree = ast.parse((ROOT / 'bot/handlers.py').read_text())
        pool_assign = next(
            (node for node in tree.body if isinstance(node, ast.Assign)
             and any(getattr(target, 'id', None) == '_scrape_pool' for target in node.targets)),
            None,
        )
        self.assertIsNotNone(pool_assign, 'нужен выделенный _scrape_pool')
        self.assertEqual(pool_assign.value.keywords[0].arg, 'max_workers')
        self.assertEqual(ast.literal_eval(pool_assign.value.keywords[0].value), 2)

        cmd_check = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == 'cmd_check'
        )
        source = ast.unparse(cmd_check)
        # Скрапинг идёт в выделенный пул, а не в default executor (asyncio.to_thread).
        self.assertIn('asyncio.wait_for', source)
        self.assertIn('run_in_executor(_scrape_pool', source)
        self.assertIn('timeout=CHECK_TIMEOUT_SECONDS', source)
        self.assertNotIn('to_thread(_check_in_thread', source)

    def test_per_user_locks_and_flags(self):
        tree = ast.parse((ROOT / 'bot/handlers.py').read_text())
        source = ast.unparse(tree)
        self.assertIn('_user_locks', source)
        self.assertIn('_user_busy', source)
        self.assertIn('defaultdict(asyncio.Lock)', source)
        # Без глобальной «одной на всех» блокировки.
        self.assertNotIn('_check_lock =', source)

    def test_scheduled_check_sends_reports_outside_lock(self):
        tree = ast.parse((ROOT / 'bot/handlers.py').read_text())
        scheduled = next(
            node for node in tree.body
            if isinstance(node, ast.AsyncFunctionDef) and node.name == 'scheduled_check'
        )
        sends = [
            node for node in ast.walk(scheduled)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in {'send_message', 'answer'}
        ]
        self.assertFalse(sends, 'отправка должна идти через _send_report_to_user вне lock')
        source = ast.unparse(scheduled)
        self.assertIn('_send_report_to_user', source)
        # сохраняем отчёты в список внутри lock
        self.assertIn('reports', source)

    def test_send_report_skips_users_who_blocked_bot(self):
        class TelegramForbiddenError(Exception):
            pass

        class TelegramNetworkError(Exception):
            pass

        calls = []

        async def forbidden(user_id, text, parse_mode=None):
            calls.append((user_id, parse_mode))
            raise TelegramForbiddenError('bot was blocked by the user')

        bot = SimpleNamespace(send_message=forbidden)
        ns = functions(
            'bot/handlers.py', {'_send_report_to_user'},
            Bot=object,
            asyncio=asyncio,
            logger=logging.getLogger(__name__),
            TelegramForbiddenError=TelegramForbiddenError,
            TelegramNetworkError=TelegramNetworkError,
            html_value=lambda value: escape(str(value)),
            split_report=lambda text: [text],
        )

        # Не поднимает исключение и не повторяет отправку без parse_mode.
        asyncio.run(ns['_send_report_to_user'](bot, 1, 'отчёт'))
        self.assertEqual(calls, [(1, 'HTML')])

    def test_scheduler_timezone_misfire_and_catch_up(self):
        source = (ROOT / 'main.py').read_text()
        self.assertIn('ZoneInfo("Europe/Moscow")', source)
        self.assertIn('timezone=TZ', source)
        self.assertIn('misfire_grace_time=6 * 3600', source)
        self.assertIn('asyncio.create_task(scheduled_check(bot))', source)
        self.assertIn('get_last_check_time', source)
        self.assertIn('CHECK_INTERVAL_DAYS', source)

    def test_proxy_config_error_blocks_startup(self):
        from core.proxy import ProxyConfigError as RealProxyConfigError
        source = (ROOT / 'main.py').read_text()
        self.assertIn('ProxyConfigError', source)
        self.assertIn('ALLOW_DIRECT_CONNECTION', source)
        self.assertTrue(issubclass(RealProxyConfigError, Exception))

    def test_db_retry_and_atomic_delete(self):
        source = (ROOT / 'database/db.py').read_text()
        self.assertIn('def _retry(', source)
        self.assertIn('_RETRY_ATTEMPTS', source)
        self.assertIn('busy_timeout', source)

        tree = ast.parse(source)
        delete = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == 'delete_client_with_cases'
        )
        delete_source = ast.unparse(delete)
        self.assertIn('DELETE FROM cases', delete_source)
        self.assertIn('DELETE FROM clients', delete_source)
        # Одна транзакция: BEGIN ... commit(), откат при ошибке.
        self.assertIn('BEGIN', delete_source)
        self.assertIn('conn.commit()', delete_source)
        self.assertIn('conn.rollback()', delete_source)

    def test_meta_table_and_last_check_helpers(self):
        models = (ROOT / 'database/models.py').read_text()
        self.assertIn('meta', models)
        self.assertIn('CREATE TABLE IF NOT EXISTS meta', models)
        self.assertIn('TEXT PRIMARY KEY', models)
        db_source = (ROOT / 'database/db.py').read_text()
        self.assertIn('def get_last_check_time()', db_source)
        self.assertIn('def set_last_check_time(', db_source)

    def test_gigachat_singleton_and_ca_bundle(self):
        source = (ROOT / 'core/ai_summarizer.py').read_text()
        self.assertIn('_gigachat_client', source)
        # Путь к CA-бандлу берётся из окружения и уходит в ca_bundle_file,
        # а не в verify_ssl_certs (строка там трактовалась бы как True).
        self.assertIn('os.getenv("GIGACHAT_CA_BUNDLE")', source)
        self.assertIn('ca_bundle_file=ca_bundle', source)
        self.assertIn('os.path.isfile(ca_bundle)', source)
        self.assertNotIn('os.getenv("GIGACHAT_CA_BUNDLE", True)', source)
        tree = ast.parse(source)
        ssl_values = [
            ast.unparse(kw.value) for node in ast.walk(tree)
            if isinstance(node, ast.Call)
            and any(isinstance(kw, ast.keyword) and kw.arg == 'verify_ssl_certs'
                    for kw in node.keywords)
            for kw in node.keywords if kw.arg == 'verify_ssl_certs'
        ]
        self.assertTrue(ssl_values, 'GigaChat должен получать verify_ssl_certs')
        # Только bool: True с бандлом, False — fallback с WARNING.
        self.assertEqual(sorted(ssl_values), ['False', 'True'])
        cases = (ROOT / 'enricher/services/cases.py').read_text()
        self.assertNotIn('else False', cases)
        self.assertIn('SSL_VERIFY: bool | str = KAD_CA_BUNDLE if KAD_CA_BUNDLE else True', cases)

    # ---------- Запросы к сайту суда ----------

    def test_kad_requests_are_bounded_and_retried(self):
        source = (ROOT / 'enricher/services/cases.py').read_text()
        tree = ast.parse(source)
        fetch = next(
            node for node in tree.body
            if isinstance(node, ast.FunctionDef) and node.name == 'fetch_cases_html'
        )
        posts = [
            node for node in ast.walk(fetch)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == 'post'
        ]
        self.assertTrue(posts, 'fetch_cases_html должен отправлять запрос через сессию')
        self.assertTrue(any(kw.arg == 'timeout' for kw in posts[0].keywords))
        verify_kw = next((kw for kw in posts[0].keywords if kw.arg == 'verify'), None)
        self.assertIsNotNone(verify_kw, 'fetch_cases_html должен явно передавать verify')
        self.assertIn('KAD_CA_BUNDLE', source)
        self.assertIn('SSL_VERIFY: bool | str = KAD_CA_BUNDLE if KAD_CA_BUNDLE else True', source)
        self.assertIn('urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)', source)
        self.assertIn('Retry(', source)
        self.assertIn('status_forcelist=RETRY_STATUSES', source)
        self.assertIn('allowed_methods=frozenset({"GET", "POST", "HEAD"})', source)


class CustomerRequirementsTests(unittest.TestCase):
    """Регрессии по 4 требованиям заказчика: /add, /check <N>, claim_amount, GigaChat SSL."""

    # ---------- /add <ИНН> <Название> ----------

    def test_cmd_help_documents_new_formats(self):
        source = (ROOT / 'bot/handlers.py').read_text()
        self.assertIn('/add <code>&lt;ИНН&gt; &lt;Название&gt;</code>', source)
        self.assertIn('/check <code>&lt;N&gt;</code>', source)
        self.assertNotIn('&lt;ИНН&gt; [дни]', source)

    # ---------- /check <N> ----------

    def test_cmd_check_parses_optional_days(self):
        seen = {}
        pool = ThreadPoolExecutor(max_workers=1)

        def fake_check(user_id, timeout_seconds=None, override_days_back=None):
            seen['override'] = override_days_back
            return {}, []

        ns = functions(
            'bot/handlers.py', {'cmd_check', '_check_in_thread'},
            Message=object, CommandObject=object, asyncio=asyncio,
            logger=logging.getLogger(__name__),
            _user_locks=defaultdict(asyncio.Lock),
            _user_busy=defaultdict(threading.Event),
            _scrape_pool=pool,
            CHECK_TIMEOUT_SECONDS=30,
            check_all_clients=fake_check,
            html_value=lambda value: escape(str(value)),
            send_long_message=AsyncMock(),
            set_last_check_time=Mock(),
            format_new_cases_report=lambda results, title=None: title or 'отчёт',
        )

        def call(args):
            seen.clear()
            message = SimpleNamespace(from_user=SimpleNamespace(id=1), answer=AsyncMock())
            asyncio.run(ns['cmd_check'](message, SimpleNamespace(args=args)))
            return message

        try:
            # /check -> режим «только новые»
            call('')
            self.assertIsNone(seen['override'])

            # /check <N> -> все дела за N дней
            for days in (1, 30, 365):
                call(str(days))
                self.assertEqual(seen['override'], days)

            # Мусор в аргументе -> проверка не запускается.
            for args in ('0', '366', 'abc', '10 20', '-5'):
                message = call(args)
                self.assertNotIn('override', seen)
                self.assertTrue(message.answer.called)
        finally:
            pool.shutdown(wait=True)

    def _checker_namespace(self, **overrides):
        namespace = dict(
            Dict=dict, List=list, sqlite3=sqlite3,
            DEFAULT_CHECK_TIMEOUT_SECONDS=450,
            time=SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock()),
            random=random, logger=logging.getLogger(__name__),
            CookieExpiredError=RuntimeError,
            _build_case_details_context=lambda: None,
            _fetch_claim_amount=lambda *a, **kw: None,
            get_cases_by_client=Mock(return_value=[]),
            case_exists=lambda *a: False,
            add_case=Mock(return_value=True),
            get_ai_summary=lambda *a, **kw: 'Резюме ИИ',
        )
        namespace.update(overrides)
        return functions('core/checker.py', {'check_all_clients', '_case_data_from_row'},
                         **namespace)

    def test_check_default_mode_reports_only_new_cases(self):
        add_case = Mock(return_value=True)
        get_saved = Mock(return_value=[dict(case_number='OLD')])
        fetch = Mock(return_value=[dict(caseNumber='OLD'), dict(caseNumber='NEW')])
        ns = self._checker_namespace(
            get_all_clients=lambda _: [dict(inn='1', name='A', days_back=7)],
            fetch_cases_by_inn=fetch,
            case_exists=lambda user_id, number: number == 'OLD',
            add_case=add_case,
            get_cases_by_client=get_saved,
        )

        results, errors = ns['check_all_clients'](1)

        self.assertFalse(errors)
        # В отчёт попадает только новое дело, период — days_back клиента.
        self.assertEqual([c['case_number'] for c in results['A']], ['NEW'])
        self.assertEqual(fetch.call_args.kwargs['days_back'], 7)
        self.assertEqual(
            [call.args[1]['case_number'] for call in add_case.call_args_list], ['NEW']
        )
        get_saved.assert_not_called()  # в режиме /check БД на чтение не нужна

    def test_check_override_days_back_reports_all_cases(self):
        add_case = Mock(return_value=True)
        fetch = Mock(return_value=[dict(caseNumber='OLD'), dict(caseNumber='NEW')])
        stored = dict(
            case_number='OLD', court='АС Москвы', plaintiff='ООО А', defendant='ООО Б',
            claim_amount='500 000 руб.', receipt_date='01.01.2026',
            url='https://kad.arbitr.ru/Card/old', ai_summary='старое резюме',
        )

        ns = self._checker_namespace(
            get_all_clients=lambda _: [dict(inn='1', name='A', days_back=7)],
            fetch_cases_by_inn=fetch,
            case_exists=lambda user_id, number: number == 'OLD',
            add_case=add_case,
            get_cases_by_client=lambda *a, **kw: [stored],
        )

        results, errors = ns['check_all_clients'](1, override_days_back=90)

        self.assertFalse(errors)
        # В отчёте оба дела (в т.ч. уже сохранённое), из БД берётся резюме.
        self.assertEqual([c['case_number'] for c in results['A']], ['OLD', 'NEW'])
        self.assertEqual(results['A'][0]['ai_summary'], 'старое резюме')
        self.assertEqual(results['A'][0]['claim_amount'], '500 000 руб.')
        # override важнее days_back клиента.
        self.assertEqual(fetch.call_args.kwargs['days_back'], 90)
        # В БД сохраняется только новое дело.
        self.assertEqual(
            [call.args[1]['case_number'] for call in add_case.call_args_list], ['NEW']
        )

    # ---------- claim_amount ----------

    def test_claim_amount_is_passed_to_ai_and_saved(self):
        add_case = Mock(return_value=True)
        ai_calls = []

        def fake_ai(*args, **kwargs):
            ai_calls.append(args)
            return 'Резюме'

        ns = self._checker_namespace(
            _build_case_details_context=lambda: ('cookies', {}, None),
            _fetch_claim_amount=lambda url, ctx: '1 000 000 руб.' if ctx else None,
            get_all_clients=lambda _: [dict(inn='1', name='A')],
            fetch_cases_by_inn=lambda *a, **kw: [dict(caseNumber='X', caseUrl='/Card/1')],
            add_case=add_case,
            get_ai_summary=fake_ai,
        )

        results, errors = ns['check_all_clients'](1)

        self.assertFalse(errors)
        self.assertEqual(add_case.call_args.args[1]['claim_amount'], '1 000 000 руб.')
        self.assertEqual(results['A'][0]['claim_amount'], '1 000 000 руб.')
        self.assertEqual(ai_calls[0][-1], '1 000 000 руб.')

    def test_claim_amount_errors_do_not_break_case(self):
        ns = functions('core/checker.py', {'_fetch_claim_amount'},
                       logger=logging.getLogger(__name__))

        # Нет URL / нет контекста / недоступен enricher — просто None.
        self.assertIsNone(ns['_fetch_claim_amount'](None, ('c', {}, None)))
        self.assertIsNone(ns['_fetch_claim_amount']('/Card/1', None))
        self.assertIsNone(ns['_fetch_claim_amount']('/Card/1', ('c', {}, None)))

    def test_case_details_extracts_claim_amount(self):
        class Node:
            def __init__(self, text, sibling=None):
                self._text = text
                self._sibling = sibling

            def get_text(self, separator=' ', strip=False):
                return self._text

            def find_next_sibling(self):
                return self._sibling

        def soup(nodes):
            return SimpleNamespace(find_all=lambda tags: nodes)

        ns = functions('enricher/services/case_details.py', {'_extract_claim_amount'}, re=re)

        # Значение в соседней ячейке таблицы.
        value = Node('1 000 000 руб.')
        self.assertEqual(
            ns['_extract_claim_amount'](soup([Node('Цена иска:', sibling=value)])),
            '1 000 000 руб.',
        )
        # Значение в той же ячейке.
        self.assertEqual(
            ns['_extract_claim_amount'](soup([Node('Цена иска: 250 000 руб.')])),
            '250 000 руб.',
        )
        # Нет цены иска / мусорный длинный узел.
        self.assertIsNone(ns['_extract_claim_amount'](soup([Node('Истец: ООО А')])))
        self.assertIsNone(
            ns['_extract_claim_amount'](soup([Node('Цена иска: ' + 'x' * 300)]))
        )

    def test_ai_summary_prompt_mentions_claim_amount(self):
        prompts = []

        class FakeGiga:
            def chat(self, prompt):
                prompts.append(prompt)
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content=' Резюме '))])

        ns = functions('core/ai_summarizer.py', {'get_ai_summary'},
                       logger=logging.getLogger(__name__),
                       _get_gigachat_client=lambda: FakeGiga())

        self.assertEqual(
            ns['get_ai_summary']('АС Москвы', 'ООО А', 'ООО Б', '01.02.2026', '1 000 000 руб.'),
            'Резюме',
        )
        self.assertIn('Цена иска: 1 000 000 руб.', prompts[-1])
        self.assertIn('Обязательно укажи цену иска', prompts[-1])

        # Без цены иска соответствующая часть промпта опускается.
        ns['get_ai_summary']('АС Москвы', 'ООО А', 'ООО Б', '01.02.2026', None)
        self.assertNotIn('Цена иска:', prompts[-1])

    def test_report_shows_claim_amount(self):
        ns = functions('bot/handlers.py', {'format_new_cases_report', 'html_value'},
                       escape=escape)
        report = ns['format_new_cases_report'](
            {'ООО А': [dict(case_number='А40-1/2026', court='АС Москвы', plaintiff='ООО А',
                            defendant='ООО Б', receipt_date='01.02.2026',
                            url='https://kad.arbitr.ru/Card/1',
                            claim_amount='1 000 000 руб.', ai_summary='Резюме')]},
            '🔔 <b>Все дела за 30 дн.</b>',
        )
        self.assertIn('Все дела за 30 дн.', report)
        self.assertIn('💰 Цена иска: 1 000 000 руб.', report)

    # ---------- GigaChat SSL ----------

    def test_gigachat_client_uses_ca_bundle_file(self):
        created = []
        fake_client = SimpleNamespace()

        def fake_gigachat(**kwargs):
            created.append(kwargs)
            return fake_client

        def build():
            return functions(
                'core/ai_summarizer.py', {'_get_gigachat_client'},
                os=os, logger=logging.getLogger('core.ai_summarizer'),
                GigaChat=fake_gigachat, threading=threading,
                _gigachat_client=None, _gigachat_client_lock=threading.Lock(),
            )

        with tempfile.TemporaryDirectory() as directory:
            bundle = os.path.join(directory, 'russian_trusted_root_ca.crt')
            Path(bundle).write_text('cert')

            ns = build()
            with unittest.mock.patch.dict(
                os.environ,
                {'GIGACHAT_CA_BUNDLE': bundle, 'GIGACHAT_CREDENTIALS': 'key'},
            ):
                ns['_get_gigachat_client']()
                ns['_get_gigachat_client']()

            self.assertEqual(created[-1]['ca_bundle_file'], bundle)
            self.assertIs(created[-1]['verify_ssl_certs'], True)
            self.assertEqual(len(created), 1)  # синглтон: клиент создан один раз
            self.assertIs(ns['_gigachat_client'], fake_client)

            # Файла нет -> WARNING и fallback на verify_ssl_certs=False.
            ns = build()
            with unittest.mock.patch.dict(
                os.environ,
                {'GIGACHAT_CA_BUNDLE': os.path.join(directory, 'missing.crt'),
                 'GIGACHAT_CREDENTIALS': 'key'},
            ):
                with self.assertLogs('core.ai_summarizer', level='WARNING'):
                    ns['_get_gigachat_client']()

            self.assertNotIn('ca_bundle_file', created[-1])
            self.assertIs(created[-1]['verify_ssl_certs'], False)

    # ---------- прочие мелочи ----------

    def test_requirements_include_pdfminer(self):
        self.assertIn('pdfminer.six', (ROOT / 'requirements.txt').read_text())
        self.assertIn(
            'from pdfminer.high_level import extract_text_to_fp',
            (ROOT / 'enricher/services/case_details.py').read_text(),
        )

    def test_cookie_results_wait_uses_constant(self):
        source = (ROOT / 'enricher/services/cookies.py').read_text()
        self.assertIn('CLICK_RESULT_WAIT_MS', source.split('wait_for_selector')[0])
        self.assertIn(
            "wait_for_selector('a.num_case, .b-found-nothing', timeout=CLICK_RESULT_WAIT_MS)",
            source,
        )
        self.assertNotIn("timeout=15000", source)

    def test_loader_has_no_broken_main_block(self):
        source = (ROOT / 'core/loader.py').read_text()
        self.assertNotIn('load_clients_from_csv()', source)


if __name__ == '__main__':
    unittest.main()
