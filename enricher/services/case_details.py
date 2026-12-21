import hashlib
import io
import logging
import re

import requests
from bs4 import BeautifulSoup
from pdfminer.high_level import extract_text_to_fp
from pdfminer.layout import LAParams
from playwright.sync_api import sync_playwright

from services.cases import DEFAULT_TIMEOUT, SSL_VERIFY, session
from services.cookies import BROWSER_LAUNCH_TIMEOUT_MS, PAGE_TIMEOUT_MS

logger = logging.getLogger(__name__)


def fetch_case_html(case_url: str, cookies: dict, headers: dict, proxies: dict,
                    timeout: float | tuple[float, float] | None = None) -> str:
    """Скачивает страницу дела с тайм-аутом и повторами (см. services.cases).

    verify обязан быть SSL_VERIFY (KAD_CA_BUNDLE), как в поиске
    (services.cases.fetch_cases_html): без него requests проверяет
    сертификат kad.arbitr.ru по certifi, а в Docker задан российский
    CA (KAD_CA_BUNDLE=/usr/local/share/ca-certificates/
    russian_trusted_root_ca.crt) — проверка падала, карточку скачать
    не удавалось, и claim_amount оставался None при рабочем поиске.
    """
    timeout = timeout or DEFAULT_TIMEOUT
    # globals().get — чтобы функция работала и при AST-извлечении в тестах
    # без SSL_VERIFY/logger в namespace (тогда verify=True, как раньше).
    ssl_verify = globals().get("SSL_VERIFY", True)
    try:
        resp = session.get(case_url, cookies=cookies, headers=headers, proxies=proxies, timeout=timeout, verify=ssl_verify)
        resp.raise_for_status()
    except requests.HTTPError as e:
        status = getattr(getattr(e, 'response', None), 'status_code', None)
        if status == 451:
            print("----------------------------------------")
            print("HTTP 451 from kad.arbitr.ru. Запустите обновление кук: python main.py --mode update-cookies")
            print("----------------------------------------")
            raise RuntimeError("HTTP 451 while fetching case details")
        raise
    # Декодируем тело сами (UTF-8, fallback CP1251): resp.text при
    # отсутствующем charset может дать mojibake, и тогда фраза
    # «Сумма исковых требований» в уже полученной строке не найдётся.
    _content = getattr(resp, "content", None)
    if isinstance(_content, (bytes, bytearray)):
        try:
            text = bytes(_content).decode("utf-8")
        except UnicodeDecodeError:
            text = bytes(_content).decode("cp1251", errors="replace")
    else:
        text = resp.text or ""
    _log = globals().get("logger")
    if _log is not None:
        _log.info(
            "fetch_case_html: HTTP %s, %d байт (%s)",
            getattr(resp, "status_code", None), len(text or ""), case_url,
        )
    return text


def fetch_case_chronology(case_id: str, instance_id: str, cookies: dict, headers: dict, proxies: dict,
                          timeout: float | tuple[float, float] | None = None) -> str:
    """Загружает хронологию инстанции отдельным AJAX-запросом.

    Начальный HTML карточки (fetch_case_html) хронологию не содержит:
    в браузере её подгружает kad_card.js — showInstantionSuccess
    рендерит ответ через шаблон #cardChrono ({{each Result}} по
    Result.Items). Тот же JSON отдаёт
    GET /Kad/InstanceDocumentsPage?id=<instanceId>&caseId=<caseId>
    &perPage=30&page=1. У события «Исковое заявление» поле
    AdditionalInfo содержит «Заявление № … Сумма исковых требований …».
    """
    timeout = timeout or DEFAULT_TIMEOUT
    ssl_verify = globals().get("SSL_VERIFY", True)
    req_headers = dict(headers or {})
    req_headers.setdefault("Accept", "application/json, text/javascript, */*")
    req_headers["X-Requested-With"] = "XMLHttpRequest"
    if case_id:
        req_headers.setdefault("Referer", f"https://kad.arbitr.ru/Card/{case_id}")
    try:
        resp = session.get(
            "https://kad.arbitr.ru/Kad/InstanceDocumentsPage",
            params={"id": instance_id, "caseId": case_id, "perPage": 30, "page": 1},
            cookies=cookies, headers=req_headers, proxies=proxies,
            timeout=timeout, verify=ssl_verify,
        )
        resp.raise_for_status()
    except requests.HTTPError as e:
        status = getattr(getattr(e, 'response', None), 'status_code', None)
        if status == 451:
            print("----------------------------------------")
            print("HTTP 451 from kad.arbitr.ru. Запустите обновление кук: python main.py --mode update-cookies")
            print("----------------------------------------")
            raise RuntimeError("HTTP 451 while fetching case chronology")
        raise
    _content = getattr(resp, "content", None)
    if isinstance(_content, (bytes, bytearray)):
        try:
            text = bytes(_content).decode("utf-8")
        except UnicodeDecodeError:
            text = bytes(_content).decode("cp1251", errors="replace")
    else:
        text = resp.text or ""
    _log = globals().get("logger")
    if _log is not None:
        _log.info(
            "fetch_case_chronology: HTTP %s, %d байт (caseId=%s, instanceId=%s)",
            getattr(resp, "status_code", None), len(text or ""), case_id, instance_id,
        )
    return text


def _extract_claim_amount(soup) -> str | None:
    """Достаёт «Цену иска» из карточки дела.

    Сначала ищем узел с подписью «Цена иска» и берём значение из него самого
    (после двоеточия) или из соседнего узла; если разметка незнакома —
    fallback на регулярное выражение по тексту узла.
    """
    # На карточке дела KAD сумма иска указана не как «Цена иска», а в
    # событии «Заявление»: «Сумма исковых требований 301088,24».
    label_pattern = r'(?:цена\s+иска|сумма\s+исковых\s+требований)'
    value_pattern = r'(?:цена\s+иска|сумма\s+исковых\s+требований)\s*[:\-—]?\s*([0-9][0-9\s\u00a0.,]*\s*(?:руб\S*|₽)?)'

    def clean(raw: str) -> str:
        # Схлопываем пробелы, срезаем мусорную пунктуацию по краям,
        # но не трогаем «руб.» в конце значения.
        return ' '.join(str(raw).split()).lstrip(' .,;').rstrip(' ,;')

    for node in soup.find_all(['td', 'th', 'dt', 'dd', 'li', 'span', 'div', 'p']):
        try:
            text = node.get_text(' ', strip=True)
        except Exception:
            continue
        if not text or len(text) > 160 or not re.search(label_pattern, text, re.IGNORECASE):
            continue

        match = re.search(value_pattern, text, re.IGNORECASE)
        if match:
            value = clean(match.group(1))
            if value:
                return value

        sibling = node.find_next_sibling()
        if sibling is not None:
            value = clean(sibling.get_text(' ', strip=True))
            if value and not re.search(label_pattern, value, re.IGNORECASE):
                return value

    return None


def parse_case_details(html: str) -> dict:
    soup = BeautifulSoup(html, 'html.parser')

    # Цена иска (используется в AI-резюме дела).
    # На вкладке «Карточки» KAD сумма лежит в событии «Заявление»:
    # «Заявление № б/н от 10.11.2026 . Сумма исковых требований 301088,24».
    # Раньше искалась только подпись «Цена иска», которой на карточке
    # нет, поэтому claim_amount всегда был None и AI писал
    # «цена иска неизвестна».
    def _normalize_to_float(raw):
        if raw is None:
            return None
        normalized = re.sub(r'[\s\u00a0]', '', str(raw)).replace(',', '.')
        normalized = re.sub(r'(?:руб\.?|₽)$', '', normalized, flags=re.IGNORECASE)
        if not normalized.strip(' .'):
            return None
        try:
            return float(normalized)
        except (TypeError, ValueError):
            return None

    def _claim_from_text(text):
        if not text:
            return None
        candidates = [text]
        stripped = re.sub(r'<[^>]+>', ' ', text)
        if stripped != text:
            candidates.append(stripped)
        for candidate in candidates:
            match = re.search(
                r"Сумма исковых требований\s*([\d\s\xa0]+(?:[.,]\d+)?)",
                candidate, re.IGNORECASE,
            ) or re.search(
                r"Сумма исковых требований\s*[:\-—]?\s*([\d\s\xa0]+(?:[.,]\d+)?)",
                candidate, re.IGNORECASE,
            )
            if match:
                return _normalize_to_float(match.group(1))
        return None

    def _decoded_variants(text):
        # Варианты текста после раскодирования \uXXXX-escapes, HTML-сущностей
        # (&nbsp; и т.п.) и mojibake (UTF-8, прочитанный как latin-1/cp1251):
        # хронология может прийти JSON-строкой с экранированной кириллицей.
        variants = []
        if not text:
            return variants
        try:
            decoded = re.sub(
                r'\\u([0-9a-fA-F]{4})',
                lambda m: chr(int(m.group(1), 16)), text,
            )
        except Exception:
            decoded = text
        if decoded != text:
            variants.append(decoded)
        try:
            import html as _html_module

            unescaped = _html_module.unescape(decoded)
            if unescaped != decoded and unescaped not in variants:
                variants.append(unescaped)
        except Exception:
            pass
        for enc in ("latin-1", "cp1251"):
            try:
                fixed = text.encode(enc).decode("utf-8")
            except Exception:
                continue
            if fixed != text and fixed not in variants:
                variants.append(fixed)
        return variants

    def _claim_from_json(data_text):
        # Ответ InstanceDocumentsPage: {"Result": {"Items": [...]}}, у
        # события «Исковое заявление» сумма — в AdditionalInfo.
        stripped = (data_text or "").strip()
        if stripped[:1] not in ("{", "["):
            return None
        try:
            import json as _json

            data = _json.loads(stripped)
        except Exception:
            return None
        items = []

        def _walk(node):
            if isinstance(node, dict):
                if "AdditionalInfo" in node or "additionalInfo" in node:
                    items.append(node)
                for value in node.values():
                    _walk(value)
            elif isinstance(node, list):
                for value in node:
                    _walk(value)

        _walk(data)

        def _label(item):
            parts = []
            for key in ("DecisionTypeName", "DocumentTypeName", "Name", "EventTypeName"):
                if item.get(key):
                    parts.append(str(item[key]))
            for key in ("ContentTypes", "contentTypes"):
                content_types = item.get(key)
                if isinstance(content_types, list):
                    parts.extend(str(x) for x in content_types)
                elif content_types:
                    parts.append(str(content_types))
            return " ".join(parts)

        for want_iskovoe in (True, False):
            for item in items:
                if want_iskovoe and "Исковое заявление" not in _label(item):
                    continue
                for key in ("AdditionalInfo", "additionalInfo"):
                    info = item.get(key)
                    if not info:
                        continue
                    value = _claim_from_text(str(info))
                    if value is None:
                        for variant in _decoded_variants(str(info)):
                            value = _claim_from_text(variant)
                            if value is not None:
                                break
                    if value is not None:
                        return value
        return None

    claim_amount = None
    html_text = html or ''

    # Точное место суммы на карточке: событие «Исковое заявление»
    # (<div class="b-chrono-item ..."> с
    # <span class="js-judges-rollover">Исковое заявление</span>), внутри —
    # <span class="additional-info">«Заявление № б/н от 10.12.2026 .
    # Сумма исковых требований 106470,21»</span>. Ищем сначала именно там:
    # у других событий «Заявление» суммы может не быть, и пустое событие
    # не должно ни ломать поиск, ни подменять сумму другого события.
    for _item in soup.select('.b-chrono-item'):
        _judges = _item.select_one('.js-judges-rollover')
        if _judges is None:
            continue
        if 'Исковое заявление' not in _judges.get_text(' ', strip=True):
            continue
        _additional = _item.select_one('.additional-info')
        if _additional is None:
            continue
        _match = re.search(
            r"Сумма исковых требований\s*([\d\s\xa0]+(?:[.,]\d+)?)",
            _additional.get_text(' ', strip=True), re.IGNORECASE,
        )
        if _match:
            claim_amount = _normalize_to_float(_match.group(1))
            break

    if claim_amount is None:
        # Тот же span.additional-info вне именно такого события.
        for _additional in soup.select('.additional-info'):
            _match = re.search(
                r"Сумма исковых требований\s*([\d\s\xa0]+(?:[.,]\d+)?)",
                _additional.get_text(' ', strip=True), re.IGNORECASE,
            )
            if _match:
                claim_amount = _normalize_to_float(_match.group(1))
                break

    if claim_amount is None:
        # JSON хронологии (InstanceDocumentsPage) — целиком или в <script>.
        claim_amount = _claim_from_json(html_text)

    if claim_amount is None:
        # Экранированная кириллица (\u0421\u0443…) или mojibake в сыром тексте.
        for _variant in _decoded_variants(html_text):
            claim_amount = _claim_from_text(_variant)
            if claim_amount is not None:
                break

    if claim_amount is None:
        for _variant in _decoded_variants(soup.get_text(' ', strip=True)):
            claim_amount = _claim_from_text(_variant)
            if claim_amount is not None:
                break

    if claim_amount is None:
        match = re.search(
            r"Сумма исковых требований\s*([\d\s\xa0]+(?:[.,]\d+)?)",
            html_text, re.IGNORECASE,
        )
        if not match:
            # В сыром HTML сумма может быть разорвана тегами или &nbsp; —
            # тогда ищем по уже распарсенному тексту карточки.
            match = re.search(
                r"Сумма исковых требований\s*([\d\s\xa0]+(?:[.,]\d+)?)",
                soup.get_text(' ', strip=True), re.IGNORECASE,
            )
        if match:
            claim_amount = _normalize_to_float(match.group(1))

    if claim_amount is None:
        # Тот же поиск по тексту карточки, но с необязательным двоеточием
        # после подписи («Сумма исковых требований: 301088,24») — в сыром
        # HTML подпись и сумма могут быть в разных ячейках/тегах.
        match = re.search(
            r"Сумма исковых требований\s*[:\-—]?\s*([\d\s\xa0]+(?:[.,]\d+)?)",
            soup.get_text(' ', strip=True), re.IGNORECASE,
        )
        if match:
            claim_amount = _normalize_to_float(match.group(1))

    if claim_amount is None:
        # Fallback: JSON-поле ClaimSum в HTML карточки.
        claimsum_match = re.search(r'"ClaimSum"\s*:\s*([\d.]+)', html_text)
        if claimsum_match:
            claim_amount = _normalize_to_float(claimsum_match.group(1))

    if claim_amount is None:
        # Fallback: числовые поля ClaimSum/claimSum/claim_amount в HTML/JSON.
        for field in ('ClaimSum', 'claimSum', 'claim_amount', 'claimAmount'):
            json_match = re.search(
                r'["\']?' + field + r'["\']?\s*[:=]\s*["\']?\s*'
                r'([\d][\d\s\xa0]*(?:[.,]\d+)?)',
                html_text, re.IGNORECASE,
            )
            if json_match:
                claim_amount = _normalize_to_float(json_match.group(1))
                if claim_amount is not None:
                    break

    # Legacy-подпись «Цена иска» (строковое значение сохранялось раньше).
    legacy_claim_amount = _extract_claim_amount(soup)
    if claim_amount is None and legacy_claim_amount:
        claim_amount = _normalize_to_float(legacy_claim_amount)

    # Диагностика извлечения (видна при LOG_LEVEL=DEBUG): что именно
    # parse_case_details вернул по цене иска для этой карточки.
    _log = globals().get("logger")
    if _log is not None:
        _log.debug("parse_case_details: claim_amount=%r", claim_amount)

    # Длительность заседания: li.case-dur
    duration = None
    dur_li = soup.select_one('li.case-dur')
    if dur_li:
        duration = dur_li.get_text(strip=True)

    # Хронология дела: блок #chrono_list_content, элементы .b-chrono-item-header
    chronology = []
    chrono_root = soup.select_one('#chrono_list_content')
    if chrono_root:
        for item in chrono_root.select('.b-chrono-item-header'):
            inst_title_el = item.select_one('.l-col > strong')
            inst_title = inst_title_el.get_text(strip=True) if inst_title_el else None
            reg_date_el = item.select_one('.l-col .b-reg-date')
            reg_date = reg_date_el.get_text(strip=True) if reg_date_el else None
            incoming_num_el = item.select_one('.l-col .b-reg-incoming_num')
            incoming_num = incoming_num_el.get_text(strip=True) if incoming_num_el else None
            case_num_el = item.select_one('.r-col .b-case-instance-number')
            case_num = case_num_el.get_text(strip=True) if case_num_el else None
            court_name_el = item.select_one('.r-col .instantion-name a')
            court_name = court_name_el.get_text(strip=True) if court_name_el else None
            result_el = item.select_one('.r-col .b-case-result')
            result_name = None
            result_link = None
            if result_el:
                result_name = result_el.get_text(' ', strip=True)
                a = result_el.find('a')
                if a and a.has_attr('href'):
                    result_link = a['href']
            chronology.append({
                'instance': inst_title,
                'date': reg_date,
                'incomingNumber': incoming_num,
                'caseNumber': case_num,
                'court': court_name,
                'result_name': result_name,
                'resultUrl': result_link,
            })

    # Статья/категория дела: dt.b-iblock__header.b-iblock__header_card > span
    article = None
    header_dt = soup.select_one('dt.b-iblock__header.b-iblock__header_card')
    if header_dt:
        span = header_dt.find('span')
        if span:
            article = span.get_text(' ', strip=True)

    # Участники: блок #gr_case_partps по колонкам
    third_parties, other_parties = [], []
    parts_root = soup.select_one('#gr_case_partps')
    if parts_root:
        def collect(td_class: str) -> list:
            vals: list[str] = []
            # Проходим по всем li в соответствующей колонке
            for li in parts_root.select(f'td.{td_class} ul li'):
                # Удаляем скрытый блок с подробностями, чтобы он не попадал в основной текст
                hidden = li.select_one('span.js-rolloverHtml')
                if hidden:
                    hidden.extract()
                # Берем имя участника из ссылки, если есть, иначе из текста li
                a = li.find('a')
                text = a.get_text(' ', strip=True) if a else li.get_text(' ', strip=True)
                if text:
                    vals.append(text)
            return vals
        third_parties = collect('third')
        other_parties = collect('others')

    return {
        'duration': duration,
        # 'claim_amount' — float|None (сумма исковых требований);
        # 'claimAmount' оставлен для обратной совместимости: то же
        # число, а если его распарсить не удалось — legacy-строка.
        'claim_amount': claim_amount,
        'claimAmount': claim_amount if claim_amount is not None else legacy_claim_amount,
        'chronology': chronology,
        'article': article,
        'thirdParties': third_parties,
        'otherParties': other_parties,
    }


def fetch_pdf_text(url: str, cookies: dict | None = None, proxies: dict | None = None, headers: dict | None = None, timeout: int = 60) -> str | None:
    if not url:
        print('[pdf] empty url')
        return None

    # 1) Попытка пройти антибот и скачать PDF напрямую через requests
    # try:
    pdf_bytes = _fetch_pdf_via_antibot(url, cookies=cookies, headers=headers, proxies=proxies, timeout=timeout)
    # print(pdf_bytes)
    if pdf_bytes:
        try:
            bio = io.BytesIO(pdf_bytes)
            out = io.StringIO()
            extract_text_to_fp(bio, out, laparams=LAParams(), output_type='text', codec=None)
            text = (out.getvalue() or '').strip()
            return text or None
        except Exception as e1:
            print(f"[pdf] antibot flow error: {e1}")



def _parse_proxy_for_playwright(proxies: dict | None) -> dict | None:
    if not proxies:
        return None
    http = proxies.get('http') or proxies.get('https')
    if not http:
        return None
    # http://user:pass@host:port
    try:
        from urllib.parse import urlparse
        p = urlparse(http)
        proxy = {
            'server': f"{p.scheme}://{p.hostname}:{p.port}",
        }
        if p.username:
            proxy['username'] = p.username
        if p.password:
            proxy['password'] = p.password
        return proxy
    except Exception:
        return None


def _fetch_pdf_via_playwright(url: str, proxies: dict | None, cookies: dict | None) -> bytes | None:
    """Достаёт PDF через браузер.

    Все операции ограничены PAGE_TIMEOUT_MS, а браузер и контекст
    закрываются в finally: раньше при любом исключении процесс Chromium
    оставался в памяти (утечка) и мог зависнуть навсегда.
    """
    proxy_cfg = _parse_proxy_for_playwright(proxies)
    with sync_playwright() as p:
        browser = p.chromium.launch(
            headless=False, proxy=proxy_cfg, timeout=BROWSER_LAUNCH_TIMEOUT_MS
        )
        context = None
        try:
            context = browser.new_context()
            context.set_default_timeout(PAGE_TIMEOUT_MS)
            # Прокидываем куки из cookies.json в контекст браузера
            try:
                if cookies:
                    context.add_cookies([
                        {
                            'name': k,
                            'value': v,
                            'domain': 'kad.arbitr.ru',
                            'path': '/',
                        }
                        for k, v in cookies.items()
                    ])
            except Exception as e:
                print(f"[pdf] add_cookies error: {e}")
            # Патчим createObjectURL, чтобы поймать blob PDF, который viewer создаёт для <embed>
            try:
                context.add_init_script("""
                    (() => {
                      const orig = URL.createObjectURL;
                      window.__pdfCapturedBlobs = [];
                      URL.createObjectURL = function(obj) {
                        try {
                          if (obj && obj.type && String(obj.type).toLowerCase().includes('pdf')) {
                            window.__pdfCapturedBlobs.push(obj);
                          }
                        } catch(e) {}
                        return orig.apply(this, arguments);
                      };
                    })();
                """)
            except Exception:
                pass

            page = context.new_page()
            page.set_default_timeout(PAGE_TIMEOUT_MS)

            # 1) Слушаем сетевые ответы и забираем application/pdf напрямую
            captured_pdf_bytes: list[bytes] = []

            def _on_response(resp):
                try:
                    ct = (resp.headers.get('content-type') or '').lower()
                    url_l = resp.url.lower()
                    if 'application/pdf' in ct or url_l.endswith('.pdf'):
                        body = resp.body()
                        if body:
                            captured_pdf_bytes.append(body)
                except Exception:
                    pass

            context.on('response', _on_response)
            page.on('response', _on_response)

            # Открываем и ждём, чтобы прошли редиректы и инициализировался PDF viewer
            page.goto(url, wait_until='load', timeout=PAGE_TIMEOUT_MS)
            try:
                page.wait_for_load_state('networkidle', timeout=PAGE_TIMEOUT_MS)
            except Exception as e:
                print(f"[pdf] networkidle wait skipped: {e}")
            page.wait_for_timeout(2000)

            # Если поймали PDF по сети — используем его
            if captured_pdf_bytes:
                pdf_bytes = captured_pdf_bytes[0]
                try:
                    with open('downloaded_result_playwright.pdf', 'wb') as f:
                        f.write(pdf_bytes)
                except Exception:
                    pass
                return pdf_bytes

            # 2) Фолбэк: вытащить PDF-blob из viewer (через ранее заинжекченный хук)
            try:
                b64 = page.evaluate("""
                    async () => {
                      try {
                        const blobs = window.__pdfCapturedBlobs || [];
                        if (!blobs.length) return null;
                        const blob = blobs[0];
                        const buf = await blob.arrayBuffer();
                        let binary = '';
                        const bytes = new Uint8Array(buf);
                        const chunkSize = 0x8000;
                        for (let i = 0; i < bytes.length; i += chunkSize) {
                          binary += String.fromCharCode.apply(null, bytes.subarray(i, i + chunkSize));
                        }
                        return btoa(binary);
                      } catch (e) {
                        return null;
                      }
                    }
                """)
                if b64:
                    import base64
                    pdf_bytes = base64.b64decode(b64)
                    try:
                        with open('downloaded_result_playwright.pdf', 'wb') as f:
                            f.write(pdf_bytes)
                    except Exception:
                        pass
                    return pdf_bytes
            except Exception:
                pass

            # 3) Последний фолбэк: печать страницы в PDF (может не совпадать с исходным PDF)
            pdf_bytes = page.pdf(print_background=True, prefer_css_page_size=True)
            print(f"[pdf] page.pdf bytes={len(pdf_bytes) if pdf_bytes else 0}")
            try:
                with open('downloaded_page_print.pdf', 'wb') as f:
                    f.write(pdf_bytes or b'')
            except Exception as se:
                print(f"[pdf] save error: {se}")
            return pdf_bytes or None
        finally:
            for resource, name in ((context, "контекст"), (browser, "браузер")):
                if resource is None:
                    continue
                try:
                    resource.close()
                except Exception as e:
                    print(f"[pdf] не удалось закрыть {name}: {e}")


def _fetch_pdf_via_antibot(url: str, cookies: dict | None, headers: dict | None, proxies: dict | None, timeout: int) -> bytes | None:
    # Если сразу отдают PDF — просто вернуть
    resp0 = session.get(url, cookies=cookies, headers=headers, proxies=proxies or {}, timeout=timeout, allow_redirects=True)
    # print(resp0.text)
    ct0 = (resp0.headers.get('Content-Type') or '').lower()
    if 'application/pdf' in ct0 and resp0.ok:
        return resp0.content
    html = resp0.text or ''

    # Парсим token и salto из приманки
    m_token = re.search(r'id=["\']token["\'][^>]*value=["\'](\d+)["\']', html, re.I)
    m_salto = re.search(r'id=["\']salto["\'][^>]*>([^<]+)<', html, re.I)
    if not (m_token and m_salto):
        raise RuntimeError('antibot fields not found')
    token = m_token.group(1)
    salto = m_salto.group(1)
    hash_value = hashlib.md5((token + salto).encode('utf-8')).hexdigest()

    # Сформировать заголовки под отправку формы
    post_headers = {
        'User-Agent': 'Mozilla/5.0 ... Chrome/140 Safari/537.36',
        'Accept': 'application/pdf,application/octet-stream;q=0.9,*/*;q=0.8',
        'Content-Type': 'application/x-www-form-urlencoded',
        'Referer': url,
        'Origin': 'https://kad.arbitr.ru',
    }

    data = {'token': token, 'hash': hash_value}
    resp = session.post(url, data=data, cookies=cookies, headers=post_headers, proxies=proxies or {}, timeout=timeout, allow_redirects=True)
    ct = (resp.headers.get('Content-Type') or '').lower()
    if 'application/pdf' in ct and resp.ok:
        return resp.content
    return None