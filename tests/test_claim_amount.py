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

    def test_claimsum_exact_json_regex(self):
        for payload in ('{"ClaimSum": 301088.24}', '{"ClaimSum":301088.24}'):
            with self.subTest(payload=payload):
                html = f"<html><body><script>{payload}</script></body></html>"
                self.assertEqual(self.parse(html)["claim_amount"], 301088.24)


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
        self._saved = {k: sys.modules.get(k) for k in ("services", "services.case_details")}
        self.details = types.ModuleType("services.case_details")
        services = types.ModuleType("services")
        services.case_details = self.details
        sys.modules["services"] = services
        sys.modules["services.case_details"] = self.details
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
