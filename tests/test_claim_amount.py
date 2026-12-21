"""Регрессии по цене иска: «Сумма исковых требований» с карточки KAD.

Баг: AI-резюме писало «цена иска неизвестна», хотя на карточке дела
(вкладка «Карточки», событие «Заявление») есть строка
«Сумма исковых требований 301088,24» — парсер искал только подпись
«Цена иска», которой на карточке нет.

Офлайн: сеть, Telegram, браузер и GigaChat не нужны.
"""
import ast
import logging
import re
import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace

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


class SumIskovykhTrebovaniyTests(unittest.TestCase):
    def setUp(self):
        try:
            from bs4 import BeautifulSoup
        except ImportError:
            self.skipTest("beautifulsoup4 не установлен")
        self.ns = functions(
            "enricher/services/case_details.py",
            {"parse_case_details", "_extract_claim_amount"},
            re=re, BeautifulSoup=BeautifulSoup,
        )

    def parse(self, html):
        return self.ns["parse_case_details"](html)

    def test_example_case_a60_70632_2026(self):
        # Точный фрагмент строки события «Заявление» с карточки дела
        # А60-70632/2026 (https://kad.arbitr.ru/Card/e4824237-29ff-4444-a1fc-c5be8d8ead78).
        html = (
            "<html><body><div>"
            "Заявление № б/н от 10.11.2026 . Сумма исковых требований 301088,24"
            "</div></body></html>"
        )
        result = self.parse(html)
        self.assertEqual(result["claim_amount"], 301088.24)
        self.assertIsInstance(result["claim_amount"], float)
        self.assertEqual(result["claimAmount"], 301088.24)

    def test_thousands_and_nbsp_separators(self):
        for raw, expected in (
            ("Сумма исковых требований 301 088,24", 301088.24),
            ("Сумма исковых требований 301\xa0088,24", 301088.24),
            ("Сумма исковых требований 1 000 000", 1000000.0),
            ("Сумма исковых требований 500000.00 руб.", 500000.0),
        ):
            with self.subTest(raw=raw):
                result = self.parse(f"<html><body><p>{raw}</p></body></html>")
                self.assertEqual(result["claim_amount"], expected)

    def test_json_claimsum_fallback(self):
        result = self.parse(
            '<html><body><script>{"ClaimSum": 301088.24}</script></body></html>'
        )
        self.assertEqual(result["claim_amount"], 301088.24)

    def test_legacy_cena_iska_still_works(self):
        result = self.parse(
            "<html><body><p>Цена иска: 250 000 руб.</p></body></html>"
        )
        self.assertEqual(result["claim_amount"], 250000.0)

    def test_no_amount_is_none(self):
        result = self.parse("<html><body><p>Заявление № б/н</p></body></html>")
        self.assertIsNone(result["claim_amount"])

    def test_colon_and_split_cells(self):
        # Реальная разметка: подпись и сумма в разных ячейках / с двоеточием.
        for html in (
            "<html><body><p>Сумма исковых требований: 301088,24</p></body></html>",
            "<html><body><table><tr><td>Сумма исковых требований:</td>"
            "<td>301088,24</td></tr></table></body></html>",
            "<html><body><div>Сумма исковых требований<br>"
            "<b>301088,24</b></div></body></html>",
            "<html><body><p>Сумма исковых требований&nbsp;301&nbsp;088,24</p></body></html>",
        ):
            with self.subTest(html=html):
                self.assertEqual(self.parse(html)["claim_amount"], 301088.24)

    def test_a60_78372_2026_additional_info_in_chrono_item(self):
        # А60-78372/2026, карточка 8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856:
        # сумма — в span.additional-info события «Исковое заявление».
        # Чужие события (апелляция с чужой суммой, заявление без суммы)
        # не должны подменять/ломать извлечение.
        html = """
        <html><body>
          <div class="b-chrono-item">
            <span class="js-judges-rollover">Апелляция</span>
            <span class="additional-info">Сумма исковых требований 999 999,99</span>
          </div>
          <div class="b-chrono-item">
            <span class="js-judges-rollover">Заявление</span>
            <span class="additional-info">Заявление № 1 от 01.12.2026</span>
          </div>
          <div class="b-chrono-item b-chrono-item-first">
            <span class="js-judges-rollover">Исковое заявление</span>
            <span class="additional-info">Заявление № б/н от 10.12.2026 . Сумма исковых требований 106470,21</span>
          </div>
        </body></html>
        """
        self.assertEqual(self.parse(html)["claim_amount"], 106470.21)

    def test_a60_70632_2026_additional_info_in_chrono_item(self):
        html = """
        <html><body>
          <div class="b-chrono-item">
            <span class="js-judges-rollover">Исковое заявление</span>
            <span class="additional-info">Заявление № б/н от 10.11.2026 . Сумма исковых требований 301088,24</span>
          </div>
        </body></html>
        """
        self.assertEqual(self.parse(html)["claim_amount"], 301088.24)

    def test_claimsum_exact_json_regex(self):
        for payload in ('{"ClaimSum": 301088.24}', '{"ClaimSum":301088.24}'):
            with self.subTest(payload=payload):
                html = f"<html><body><script>{payload}</script></body></html>"
                self.assertEqual(self.parse(html)["claim_amount"], 301088.24)

    def test_instance_documents_json_chronology(self):
        # InstanceDocumentsPage: хронология инстанции приходит JSON'ом
        # (Result.Items[]), сумма — в AdditionalInfo «Искового заявления».
        payload = {
            "Success": True,
            "Result": {
                "InstanceId": "18f27000-830a-414c-9938-e59197b51ca0",
                "Items": [
                    {"DecisionTypeName": "Определение",
                     "AdditionalInfo": "Штрихкод 0032192223"},
                    {"DecisionTypeName": "Заявление",
                     "AdditionalInfo": "Заявление № б/н от 10.12.2026 .",
                     "ContentTypes": ["Заявление о зачете"]},
                    {"DecisionTypeName": "Заявление",
                     "AdditionalInfo": "Заявление № б/н от 10.12.2026 . Сумма исковых требований 106470,21",
                     "ContentTypes": ["Исковое заявление"]},
                ],
            },
        }
        import json as _json

        self.assertEqual(
            self.parse(_json.dumps(payload, ensure_ascii=False))["claim_amount"],
            106470.21,
        )
        # Экранированная кириллица (\uXXXX) — как в реальном JSON-ответе.
        self.assertEqual(
            self.parse(_json.dumps(payload, ensure_ascii=True))["claim_amount"],
            106470.21,
        )

    def test_instance_documents_json_skips_other_statement(self):
        # «Заявление о зачете» без суммы стоит раньше «Искового» —
        # превью-сумму чужого события брать нельзя.
        payload = {
            "Result": {"Items": [
                {"ContentTypes": ["Заявление о зачете"],
                 "AdditionalInfo": "Сумма исковых требований 999 999,99"},
                {"ContentTypes": ["Исковое заявление"],
                 "AdditionalInfo": "Заявление № б/н от 10.11.2026 . Сумма исковых требований 301088,24"},
            ]}
        }
        import json as _json

        self.assertEqual(
            self.parse(_json.dumps(payload, ensure_ascii=False))["claim_amount"],
            301088.24,
        )


class FetchCaseHtmlVerifyTests(unittest.TestCase):
    """Карточка должна качаться с тем же CA-бандлом, что и поиск."""

    def test_fetch_case_html_passes_ssl_verify(self):
        calls = {}

        class FakeResponse:
            text = "<html>card</html>"

            def raise_for_status(self):
                pass

        class FakeSession:
            def get(self, url, **kwargs):
                calls["url"] = url
                calls.update(kwargs)
                return FakeResponse()

        class HTTPError(Exception):
            response = None

        ns = functions(
            "enricher/services/case_details.py", {"fetch_case_html"},
            session=FakeSession(), DEFAULT_TIMEOUT=(1, 2),
            SSL_VERIFY="/path/to/russian_ca.crt",
            requests=SimpleNamespace(HTTPError=HTTPError),
        )
        html = ns["fetch_case_html"]("https://kad.arbitr.ru/Card/1", {}, {}, None)
        self.assertEqual(html, "<html>card</html>")
        self.assertEqual(calls["verify"], "/path/to/russian_ca.crt")

    def test_fetch_case_html_decodes_bytes_as_utf8(self):
        # resp.text при отсутствующем charset может дать mojibake —
        # тело декодируется из байтов самими функциями fetch_*.
        calls = {}

        class FakeResponse:
            content = "<html>Сумма исковых требований 106470,21</html>".encode("utf-8")
            text = "mojibake"

            def raise_for_status(self):
                pass

        class FakeSession:
            def get(self, url, **kwargs):
                calls["url"] = url
                calls.update(kwargs)
                return FakeResponse()

        ns = functions(
            "enricher/services/case_details.py", {"fetch_case_html"},
            session=FakeSession(), DEFAULT_TIMEOUT=(1, 2), SSL_VERIFY=True,
            requests=SimpleNamespace(HTTPError=type("HTTPError", (Exception,), {})),
        )
        html = ns["fetch_case_html"]("https://kad.arbitr.ru/Card/1", {}, {}, None)
        self.assertIn("Сумма исковых требований", html)

    def test_fetch_case_chronology_hits_instance_documents_page(self):
        calls = {}

        class FakeResponse:
            content = b'{"Result": {"Items": []}}'
            text = "{}"

            def status_code(self):
                return 200

            def raise_for_status(self):
                pass

        class FakeSession:
            def get(self, url, **kwargs):
                calls["url"] = url
                calls.update(kwargs)
                return FakeResponse()

        ns = functions(
            "enricher/services/case_details.py", {"fetch_case_chronology"},
            session=FakeSession(), DEFAULT_TIMEOUT=(1, 2),
            SSL_VERIFY="/path/to/russian_ca.crt",
            requests=SimpleNamespace(HTTPError=type("HTTPError", (Exception,), {})),
        )
        text = ns["fetch_case_chronology"](
            "8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856",
            "18f27000-830a-414c-9938-e59197b51ca0",
            {"session": "x"}, {}, None,
        )
        self.assertEqual(calls["url"], "https://kad.arbitr.ru/Kad/InstanceDocumentsPage")
        self.assertEqual(calls["params"]["caseId"], "8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856")
        self.assertEqual(calls["params"]["id"], "18f27000-830a-414c-9938-e59197b51ca0")
        self.assertEqual(calls["verify"], "/path/to/russian_ca.crt")
        self.assertTrue(text.startswith("{"))


class AiSummaryClaimAmountTests(unittest.TestCase):
    def _namespace(self, prompts):
        class FakeGiga:
            def chat(self, prompt):
                prompts.append(prompt)
                return SimpleNamespace(choices=[SimpleNamespace(
                    message=SimpleNamespace(content="Резюме"))])

        return functions(
            "core/ai_summarizer.py", {"get_ai_summary"},
            logger=logging.getLogger(__name__),
            _get_gigachat_client=lambda: FakeGiga(),
        )

    def test_known_amount_is_in_prompt(self):
        prompts = []
        ns = self._namespace(prompts)
        ns["get_ai_summary"]("АС", "Истец", "Ответчик", "10.11.2026", 301088.24)
        self.assertIn("Цена иска: 301088.24", prompts[-1])
        self.assertIn("Обязательно укажи цену иска", prompts[-1])

    def test_unknown_amount_is_not_mentioned(self):
        prompts = []
        ns = self._namespace(prompts)
        ns["get_ai_summary"]("АС", "Истец", "Ответчик", "10.11.2026", None)
        self.assertNotIn("Цена иска:", prompts[-1])
        self.assertNotIn("цену иска", prompts[-1])

    def test_receipt_date_is_not_a_hearing_date(self):
        prompts = []
        ns = self._namespace(prompts)
        ns["get_ai_summary"]("АС", "Истец", "Ответчик", "10.11.2026", 301088.24)
        prompt = prompts[-1]
        self.assertIn("Дата поступления заявления: 10.11.2026", prompt)
        self.assertNotIn("Дата: 10.11.2026", prompt)
        self.assertIn(
            "Не называй дату поступления датой судебного заседания.", prompt
        )
        self.assertIn("Если дата заседания не указана — не упоминай её.", prompt)
        self.assertIn(
            "Если цена иска не указана — не пиши «неизвестна», "
            "просто не упоминай сумму.",
            prompt,
        )

    def test_full_prompt_is_logged_at_debug(self):
        prompts = []
        ns = self._namespace(prompts)
        with self.assertLogs(level="DEBUG") as logs:
            ns["get_ai_summary"]("АС", "Истец", "Ответчик", "10.11.2026", None)
        self.assertTrue(
            any("GigaChat prompt:" in line for line in logs.output),
            logs.output,
        )


class FetchClaimAmountTests(unittest.TestCase):
    def setUp(self):
        self._saved = {
            k: sys.modules.get(k)
            for k in ("services", "services.case_details", "services.cases", "services.cookies")
        }
        self.details = types.ModuleType("services.case_details")
        self.cases_mod = types.ModuleType("services.cases")
        self.cookies_mod = types.ModuleType("services.cookies")
        self.load_cookies_paths = []
        self.cases_mod.build_cases_request = lambda page=1, count=25: (
            "https://kad.arbitr.ru/Kad/SearchInstances",
            {"User-Agent": "UA", "Host": "kad.arbitr.ru"},
            {"Page": page},
            {"https": "http://proxy:1234"},
        )

        def fake_load_cookies(path):
            self.load_cookies_paths.append(path)
            return {"session": "x"}

        self.cookies_mod.load_cookies = fake_load_cookies
        services = types.ModuleType("services")
        services.case_details = self.details
        services.cases = self.cases_mod
        services.cookies = self.cookies_mod
        sys.modules["services"] = services
        sys.modules["services.case_details"] = self.details
        sys.modules["services.cases"] = self.cases_mod
        sys.modules["services.cookies"] = self.cookies_mod
        self.details.fetch_case_html = lambda url, **kw: "<html>card</html>"
        self.ns = functions(
            "core/checker.py", {"_fetch_claim_amount"},
            logger=logging.getLogger(__name__),
        )

    def tearDown(self):
        for key, value in self._saved.items():
            if value is None:
                sys.modules.pop(key, None)
            else:
                sys.modules[key] = value

    def test_float_claim_amount_becomes_string(self):
        self.details.parse_case_details = lambda html: {"claim_amount": 301088.24}
        self.assertEqual(
            self.ns["_fetch_claim_amount"]("/Card/1", ("c", {}, None)),
            "301088.24",
        )

    def test_legacy_claim_amount_key_fallback(self):
        self.details.parse_case_details = lambda html: {"claimAmount": "1 000 000 руб."}
        self.assertEqual(
            self.ns["_fetch_claim_amount"]("/Card/1", ("c", {}, None)),
            "1 000 000 руб.",
        )

    def test_no_context_logs_warning(self):
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(self.ns["_fetch_claim_amount"]("/Card/1", None))

    def test_parse_none_logs_warning_with_diagnostics(self):
        self.details.parse_case_details = lambda html: {"claim_amount": None}
        self.details.fetch_case_html = lambda url, **kw: "<html>без суммы</html>"
        with self.assertLogs(level="WARNING") as logs:
            self.assertIsNone(
                self.ns["_fetch_claim_amount"]("/Card/1", ("c", {}, None))
            )
        self.assertTrue(any("claim_amount=None" in line for line in logs.output))

    def test_none_context_is_rebuilt_from_same_cookies_file(self):
        # Регрессия прод-лога "context=None": _fetch_claim_amount не
        # должна сдаваться с None, а перестраивает контекст тем же
        # способом, что и поиск (куки из COOKIES_FILE, headers/proxies
        # из build_cases_request).
        self.details.parse_case_details = lambda html: {"claim_amount": 106470.21}
        ns = functions(
            "core/checker.py",
            {"_fetch_claim_amount", "_build_case_details_context"},
            logger=logging.getLogger(__name__),
            COOKIES_FILE="/app/enricher/cookies.json",
        )
        self.assertEqual(
            ns["_fetch_claim_amount"]("/Card/8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856", None),
            "106470.21",
        )
        self.assertEqual(self.load_cookies_paths, ["/app/enricher/cookies.json"])

    def test_loop_rebuilds_context_before_card_fetch(self):
        # check_all_clients: контекст на старте не собрался (None —
        # кук ещё не было), после поиска он перестраивается перед
        # карточкой нового дела, а не пробрасывается None в fetch.
        import random as _random
        import sqlite3 as _sqlite3
        from unittest.mock import Mock

        builder_calls = []
        fetch_ctxs = []
        ai_claims = []

        def builder():
            builder_calls.append(1)
            return ("cookies", {}, None) if len(builder_calls) > 1 else None

        def fake_fetch(url, ctx):
            fetch_ctxs.append(ctx)
            return "106470.21" if ctx else None

        def fake_ai(*args):
            ai_claims.append(args[-1])
            return "Резюме"

        ns = functions(
            "core/checker.py", {"check_all_clients", "_case_data_from_row"},
            Dict=dict, List=list, sqlite3=_sqlite3,
            DEFAULT_CHECK_TIMEOUT_SECONDS=450,
            time=SimpleNamespace(monotonic=lambda: 0.0, sleep=Mock()),
            random=_random, logger=logging.getLogger(__name__),
            CookieExpiredError=RuntimeError,
            _build_case_details_context=builder,
            _fetch_claim_amount=fake_fetch,
            get_cases_by_client=Mock(return_value=[]),
            case_exists=lambda *a: False,
            add_case=Mock(return_value=True),
            get_ai_summary=fake_ai,
            get_all_clients=lambda _: [dict(inn="1", name="A")],
            fetch_cases_by_inn=lambda *a, **kw: [
                dict(caseNumber="А60-78372/2026", caseUrl="/Card/8868eb7f")
            ],
        )
        results, errors = ns["check_all_clients"](1, timeout_seconds=60)
        self.assertFalse(errors)
        self.assertEqual(len(builder_calls), 2)  # старт (None) + ленивый rebuild
        self.assertEqual(fetch_ctxs, [("cookies", {}, None)])
        self.assertEqual(results["A"][0]["claim_amount"], "106470.21")
        self.assertEqual(ai_claims, ["106470.21"])

    def test_chronology_fallback_when_card_has_no_label(self):
        # Начальный HTML карточки без хронологии (label_present=False) —
        # сумма добирается из InstanceDocumentsPage тем же контекстом.
        self.details.fetch_case_html = lambda url, **kw: (
            '<html><input class="js-instanceId" '
            'value="18f27000-830a-414c-9938-e59197b51ca0"></html>'
        )
        self.details.parse_case_details = lambda html: (
            {"claim_amount": 106470.21}
            if "Исковое заявление" in (html or "") or "106470" in (html or "")
            else {"claim_amount": None}
        )
        chrono_calls = []

        def fake_chronology(case_id, instance_id, cookies, headers, proxies):
            chrono_calls.append((case_id, instance_id, cookies))
            return "Заявление № б/н от 10.12.2026 . Сумма исковых требований 106470,21"

        self.details.fetch_case_chronology = fake_chronology
        result = self.ns["_fetch_claim_amount"](
            "/Card/8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856", ({"session": "x"}, {}, None)
        )
        self.assertEqual(result, "106470.21")
        self.assertEqual(chrono_calls[0][0], "8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856")
        self.assertEqual(chrono_calls[0][1], "18f27000-830a-414c-9938-e59197b51ca0")
        self.assertEqual(chrono_calls[0][2], {"session": "x"})

    def test_chronology_fetch_error_keeps_none_not_raise(self):
        self.details.fetch_case_html = lambda url, **kw: (
            '<html><input class="js-instanceId" '
            'value="18f27000-830a-414c-9938-e59197b51ca0"></html>'
        )
        self.details.parse_case_details = lambda html: {"claim_amount": None}

        def boom_chrono(case_id, instance_id, cookies, headers, proxies):
            raise RuntimeError("451")

        self.details.fetch_case_chronology = boom_chrono
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(
                self.ns["_fetch_claim_amount"](
                    "/Card/8868eb7f-a7d2-4b12-ac6c-a9aef2ab9856", ({"session": "x"}, {}, None)
                )
            )

    def test_parse_error_returns_none_not_raise(self):
        def boom(html):
            raise RuntimeError("boom")

        self.details.parse_case_details = boom
        with self.assertLogs(level="WARNING"):
            self.assertIsNone(
                self.ns["_fetch_claim_amount"]("/Card/1", ("c", {}, None))
            )


if __name__ == "__main__":
    unittest.main()
