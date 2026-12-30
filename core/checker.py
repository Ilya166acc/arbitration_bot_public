import logging
import os
import random
import sqlite3
import time
from typing import List, Dict

from database.db import get_all_clients, get_cases_by_client, case_exists, add_case
from core.parser import COOKIES_FILE, fetch_cases_by_inn, refresh_cookies, CookieExpiredError
from core.ai_summarizer import get_ai_summary

logger = logging.getLogger(__name__)

# Предохранитель от «бесконечной» проверки: даже если в базе оказались
# тысячи клиентов, один запуск не должен идти часами.
# Значение по умолчанию берётся из окружения (как в bot/handlers.py),
# но вызывающий код передаёт CHECK_TIMEOUT_SECONDS явно.
DEFAULT_CHECK_TIMEOUT_SECONDS = int(os.getenv("CHECK_TIMEOUT_SECONDS", "450"))


def _build_case_details_context():
    """Готовит cookies/headers/proxies для загрузки карточки дела KAD.

    Контекст — ТОТ ЖЕ, что у поиска дел (services.cases.get_cases):
    cookies из того же файла (COOKIES_FILE, в Docker
    /app/enricher/cookies.json), headers/proxies — из
    build_cases_request (headers оттуда, proxies — из
    config.PROXY_URL через parse_proxy_url внутри cases.py).

    Импорт enricher-модулей ленивый: цена иска — необязательное обогащение,
    и отсутствие зависимостей (pdfminer/playwright) не должно ронять бота.
    Возвращает None, если контекст собрать не удалось (куки ещё не
    созданы — вызывающий код перестраивает контекст лениво перед
    карточкой дела, после того как поиск обновил куки).
    """
    try:
        from services.cases import build_cases_request
        from services.cookies import load_cookies
    except ImportError as e:
        logger.warning("⚠️ Цена иска недоступна (нет enricher-зависимостей): %s", e)
        return None

    try:
        _, headers, _, proxies = build_cases_request(page=1, count=1)
    except Exception as e:
        # Не сдаёмся из-за сборки поискового payload: заголовки для
        # карточки те же, что в build_cases_request, а прокси пробуем
        # достать напрямую из config.PROXY_URL.
        logger.warning(
            "⚠️ build_cases_request не сработал (%s) — fallback "
            "headers/proxies для карточки дела",
            e,
        )
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Content-Type': 'application/json',
            'Accept': 'text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7',
            'Accept-Language': 'ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7',
            'Cache-Control': 'no-cache',
            'Host': 'kad.arbitr.ru',
        }
        proxies = None
        try:
            from config import PROXY_URL
            from core.proxy import parse_proxy_url

            proxy_settings = parse_proxy_url(PROXY_URL)
            proxies = proxy_settings.as_requests() if proxy_settings else None
        except Exception:
            proxies = None

    try:
        cookies = load_cookies(COOKIES_FILE)
    except Exception as e:
        # cookies.json может ещё не существовать на старте проверки:
        # fetch_cases_by_inn обновит куки при поиске, а контекст
        # перестроится лениво перед первой карточкой (см. ниже).
        logger.warning("⚠️ Не удалось прочитать куки (%s): %s", COOKIES_FILE, e)
        return None

    return cookies, headers, proxies


def _fetch_claim_amount(case_url, context, _allow_cookie_refresh: bool = True) -> str | None:
    """Достаёт «Цену иска» из карточки дела.

    Любая ошибка (сеть, разметка) не должна ломать обработку дела:
    логируем предупреждение и возвращаем None. Исключение — HTTP 451:
    это протухшие куки, поэтому один раз обновляем их через
    refresh_cookies(), перестраиваем контекст из свежего cookies.json
    и повторяем запрос карточки; если и повтор не помог — None.
    """
    import re as _re

    if not case_url:
        logger.warning(
            "⚠️ Цена иска не получена: case_url=%r, context=%s",
            case_url, "задан" if context is not None else "None",
        )
        return None

    if context is None:
        # Контекст, собранный в начале проверки, мог не собраться
        # (например, cookies.json ещё не было — поиск создаст/обновит
        # его позже). Не сдаёмся с context=None: перестраиваем его
        # прямо перед загрузкой карточки, тем же способом, что и
        # для поиска (тот же файл кук, build_cases_request).
        # globals().get — при AST-извлечении функции в тестах без
        # _build_case_details_context в namespace просто вернём None.
        builder = globals().get("_build_case_details_context")
        if callable(builder):
            try:
                context = builder()
            except Exception as e:
                logger.warning(
                    "⚠️ Перестройка контекста карточки дела не удалась: %s", e
                )
                context = None
        if context is None:
            logger.warning(
                "⚠️ Цена иска не получена: case_url=%r, context=None "
                "(контекст карточки дела не собран: куки/headers/proxies)",
                case_url,
            )
            return None

    try:
        from services.case_details import fetch_case_html, parse_case_details
    except ImportError as e:
        logger.warning("⚠️ Цена иска недоступна (нет services.case_details): %s", e)
        return None

    cookies, headers, proxies = context
    url = str(case_url).strip()
    if url.startswith("/"):
        url = "https://kad.arbitr.ru" + url

    html = ""
    claim_amount = None
    try:
        html = fetch_case_html(url, cookies=cookies, headers=headers, proxies=proxies)
        # HTTP-статус логирует fetch_case_html; здесь — длина карточки.
        logger.info(
            "fetch_case_html(%s): получено %d байт HTML карточки",
            url, len(html or ""),
        )
        details = parse_case_details(html) or {}
        # parse_case_details отдаёт float в 'claim_amount' («Сумма
        # исковых требований» с карточки); 'claimAmount' — legacy-ключ.
        claim_amount = details.get("claim_amount")
        if claim_amount is None:
            claim_amount = details.get("claimAmount")
        logger.debug(
            "parse_case_details(%s): claim_amount=%r", url, claim_amount
        )
        if claim_amount is None:
            # В начальном HTML карточки хронологии нет (её в браузере
            # подгружает kad_card.js из InstanceDocumentsPage) — там
            # и лежит «Сумма исковых требований» у «Искового заявления».
            _case_match = _re.search(r"/Card/([0-9A-Za-z-]{36})", url)
            _instance_match = (
                _re.search(r'js-instanceId"[^>]*value="([^"]+)"', html or "")
                or _re.search(r'value="([^"]+)"[^>]*js-instanceId', html or "")
                or _re.search(r'b-chrono-item-header[^>]*data-id="([^"]+)"', html or "")
            )
            if _case_match and _instance_match:
                _chrono_fetch = None
                try:
                    from services.case_details import fetch_case_chronology as _chrono_fetch
                except Exception:
                    _chrono_fetch = None
                if _chrono_fetch is not None:
                    try:
                        _chrono_text = _chrono_fetch(
                            _case_match.group(1), _instance_match.group(1),
                            cookies, headers, proxies,
                        )
                        logger.info(
                            "fetch_case_chronology(%s, instance=%s): "
                            "получено %d байт хронологии",
                            _case_match.group(1), _instance_match.group(1),
                            len(_chrono_text or ""),
                        )
                        _chrono_details = parse_case_details(_chrono_text) or {}
                        if _chrono_details.get("claim_amount") is not None:
                            claim_amount = _chrono_details.get("claim_amount")
                        else:
                            claim_amount = _chrono_details.get("claimAmount")
                        logger.debug(
                            "parse_case_details(хронология %s): claim_amount=%r",
                            url, claim_amount,
                        )
                    except Exception as e:
                        logger.warning(
                            "⚠️ Не удалось получить хронологию для цены иска (%s): %s",
                            url, e,
                        )
    except Exception as e:
        # HTTP 451 с карточки — протухшие куки. Поиск мог при этом уже
        # отработать (куки протухли между поиском и карточкой), а раньше
        # цена иска просто оставалась None, и КАЖДОЕ следующее дело снова
        # получало тот же мёртвый контекст и свой 451. Теперь: один раз
        # обновляем куки, перестраиваем контекст и повторяем запрос.
        # refresh_cookies/билдер берём через globals().get — функция
        # извлекается в offline-тестах без этих имён в namespace.
        if "451" in str(e) and _allow_cookie_refresh:
            refresher = globals().get("refresh_cookies")
            if callable(refresher):
                logger.warning(
                    "⚠️ HTTP 451 на карточке дела (%s) — обновляю куки "
                    "и повторяю запрос цены иска...",
                    url,
                )
                try:
                    refresher()
                except Exception as refresh_exc:
                    logger.warning(
                        "⚠️ Не удалось обновить куки после HTTP 451 (%s): "
                        "%s — цена иска для дела пропускается",
                        url, refresh_exc,
                    )
                    return None
                rebuilt_context = None
                builder = globals().get("_build_case_details_context")
                if callable(builder):
                    try:
                        rebuilt_context = builder()
                    except Exception as build_exc:
                        logger.warning(
                            "⚠️ Перестройка контекста после обновления кук "
                            "не удалась (%s): %s",
                            url, build_exc,
                        )
                if rebuilt_context is not None:
                    # Best-effort: обновить dict кук вызывающего кода
                    # (details_context в check_all_clients) на месте,
                    # чтобы следующие дела не ходили со старыми куками.
                    try:
                        if isinstance(context[0], dict) and isinstance(rebuilt_context[0], dict):
                            context[0].update(rebuilt_context[0])
                    except Exception:
                        pass
                    return _fetch_claim_amount(
                        case_url, rebuilt_context, _allow_cookie_refresh=False
                    )
                # Билдер недоступен (offline-среда): повторяем с прежним
                # контекстом — хуже не будет (второй 451 даст ветка ниже).
                return _fetch_claim_amount(
                    case_url, context, _allow_cookie_refresh=False
                )
            logger.warning(
                "⚠️ HTTP 451 на карточке дела (%s), refresh_cookies "
                "недоступен — цена иска пропускается: %s",
                url, e,
            )
            return None
        logger.warning("⚠️ Не удалось получить цену иска (%s): %s", url, e)
        return None

    if claim_amount is not None and str(claim_amount).strip():
        logger.info("  💰 Цена иска (%s): %s", url, claim_amount)
        return str(claim_amount)
    # Карточка скачалась, но сумма не извлеклась — раньше это было
    # молчаливое None без следа в логах. Логируем минимум для
    # диагностики (размер HTML и наличие подписи), сам HTML не пишем.
    _label_present = (
        "Сумма исковых требований" in (html or "") or "ClaimSum" in (html or "")
    )
    logger.warning(
        "⚠️ Цена иска не извлечена (%s): claim_amount=None, "
        "html_len=%d, label_present=%s",
        url, len(html or ""), _label_present,
    )
    if not _label_present:
        # Диагностика для prod: что реально пришло в HTML —
        # фрагмент вокруг b-chrono/additional-info либо начало.
        _source = html or ""
        _pos = _source.find("b-chrono")
        if _pos < 0:
            _pos = _source.find("additional-info")
        if _pos >= 0:
            logger.debug(
                "fetch_case_html(%s): контекст вокруг b-chrono/"
                "additional-info: %r",
                url, _source[max(0, _pos - 250):_pos + 250],
            )
        else:
            logger.debug(
                "fetch_case_html(%s): начало HTML: %r",
                url, _source[:500],
            )
    return None


def _case_data_from_row(case: dict, inn: str) -> Dict:
    """Собирает запись дела из строки поиска KAD (без обращений к сайту)."""
    return {
        "case_number": case.get("caseNumber"),
        "client_inn": inn,
        "court": case.get("court") or "—",
        "plaintiff": ", ".join(case.get("plaintiffs") or []),
        "defendant": ", ".join(case.get("respondents") or []),
        "claim_amount": None,
        "receipt_date": case.get("date") or "—",
        "url": case.get("caseUrl"),
        "ai_summary": None,
    }


def check_all_clients(
    user_id: int,
    max_clients: int = 20,
    timeout_seconds: float | None = None,
    override_days_back: int | None = None,
) -> tuple[Dict[str, List[Dict]], List[str]]:
    """
    Проверяет всех клиентов пользователя.
    Возвращает словарь с новыми делами и список ошибок.

    Функция синхронная и всегда вызывается из рабочего потока
    (_scrape_pool в bot/handlers.py), поэтому блокирующие запросы
    не тормозят event loop.

    timeout_seconds: жёсткий дедлайн на весь запуск. Перед обработкой
    каждого клиента проверяется `time.monotonic() > deadline` — если
    дедлайн вышел, проверка прерывается, а не идёт часами.
    max_clients по умолчанию 20 (было 200): при ~20-30 с на клиента
    запуск укладывается в ~7 минут.

    override_days_back: режим /check <N>. Если задан, период берётся из
    него (а не из clients.days_back), а в отчёт попадают ВСЕ найденные дела
    за N дней, включая уже сохранённые в БД. Новые дела при этом всё равно
    сохраняются, чтобы не появиться в отчёте повторно в будущем.
    """
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_CHECK_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout_seconds

    clients = get_all_clients(user_id)
    result = {}
    errors = []

    # Контекст для карточки дела (цена иска) собираем один раз на запуск.
    details_context = _build_case_details_context()

    for index, client in enumerate(clients):
        # Строгий дедлайн: не начинаем нового клиента после истечения бюджета.
        if time.monotonic() > deadline:
            logger.warning(
                "⏱ Дедлайн проверки истёк (%.0f с) — остальные клиенты пропущены.",
                timeout_seconds,
            )
            errors.append(
                f"⚠️ Проверка прервана по тайм-ауту ({timeout_seconds:.0f} с): "
                "часть клиентов могла остаться непроверенной."
            )
            break

        if index >= max_clients:
            logger.warning(
                "Достигнут лимит клиентов на один запуск (%d) — остальные пропущены.",
                max_clients,
            )
            errors.append(
                f"⚠️ Проверены не все клиенты: лимит {max_clients} за один запуск."
            )
            break

        if index:
            time.sleep(random.uniform(2.0, 4.0))

        inn = str(client.get("inn") or "").strip()
        name = client.get("name") or inn or "—"
        if not inn:
            logger.warning("Пропускаю запись без ИНН: %s", name)
            errors.append(f"Пропущен клиент без ИНН: {name}")
            continue

        if override_days_back is not None:
            try:
                days_back = int(override_days_back)
            except (TypeError, ValueError):
                days_back = 30
        else:
            try:
                days_back = int(client.get("days_back") or 30)
            except (TypeError, ValueError):
                days_back = 30
        # Период: не меньше одного дня и не больше года.
        days_back = min(max(days_back, 1), 365)

        logger.info(f"🔍 Проверяю клиента: {name} (ИНН {inn}, за {days_back} дн.)")

        try:
            cases = fetch_cases_by_inn(inn, days_back=days_back)
        except Exception as e:
            logger.error(f"Ошибка при проверке {inn}: {e}")
            errors.append(f"Ошибка по клиенту {name} (ИНН {inn}): {e}")

            # Если это ошибка куки или тайм-аут браузера, прерываем проверку
            # остальных клиентов: иначе каждый следующий клиент снова упрётся
            # в ту же проблему и проверка будет идти часами.
            if isinstance(e, CookieExpiredError) or "HTTP 451" in str(e):
                logger.error("❌ Куки не удалось обновить. Прерываем проверку всех клиентов.")
                errors.append("⚠️ Проверка прервана: не удалось обновить куки (сайт блокирует сервер).")
                break

            if isinstance(e, TimeoutError):
                logger.error("⏱ Обновление кук не уложилось в тайм-аут. Прерываем проверку.")
                errors.append("⚠️ Проверка прервана: обновление кук не уложилось в тайм-аут.")
                break

            continue

        # Режим /check <N>: уже известные дела тоже показываем в отчёте,
        # поэтому заранее читаем сохранённые данные (резюме, цена иска).
        stored_cases: Dict[str, Dict] = {}
        if override_days_back is not None:
            try:
                stored_cases = {
                    case["case_number"]: case
                    for case in get_cases_by_client(user_id, inn)
                }
            except sqlite3.Error as e:
                logger.warning(
                    "⚠️ Не удалось прочитать сохранённые дела (ИНН %s): %s", inn, e
                )

        report_cases = []
        for case in cases:
            if not isinstance(case, dict):
                continue

            case_number = case.get("caseNumber")
            if not case_number:
                continue

            # ВЕСЬ блок обработки дела (проверка существования, AI-резюме,
            # запись в БД) обёрнут в try/except sqlite3.Error: сбой БД по
            # одному делу не должен ронять проверку всего клиента.
            try:
                # Если дело уже есть в базе — пропускаем (режим /check),
                # либо показываем в отчёте по данным из БД (режим /check <N>).
                if case_exists(user_id, case_number):
                    if override_days_back is not None:
                        report_cases.append(
                            stored_cases.get(case_number)
                            or _case_data_from_row(case, inn)
                        )
                    continue

                # Собираем данные дела
                case_data = _case_data_from_row(case, inn)

                # Цена иска из карточки дела (в результатах поиска её нет).
                # Это дополнительный сетевой запрос на каждое новое дело,
                # поэтому не тратим на него время после дедлайна.
                if time.monotonic() <= deadline:
                    # Контекст карточки — тот же, что у поиска: куки из
                    # COOKIES_FILE, headers/proxies из build_cases_request.
                    # Если в начале проверки контекст не собрался
                    # (details_context=None — например, cookies.json ещё
                    # не было и поиск создаст его при refresh_cookies),
                    # перестраиваем его прямо здесь, а не тащим None
                    # через все дела запуска.
                    if details_context is None or not details_context[0]:
                        rebuilt_context = _build_case_details_context()
                        if rebuilt_context is not None:
                            details_context = rebuilt_context
                    case_data["claim_amount"] = _fetch_claim_amount(
                        case_data["url"], details_context
                    )
                else:
                    logger.warning(
                        "⚠️ Цена иска пропущена по дедлайну проверки (%s): "
                        "claim_amount остаётся None",
                        case_number,
                    )

                # AI-резюме нового дела (GigaChat). При недоступности
                # сервиса get_ai_summary вернёт None, а не исключение —
                # в БД сохранится NULL, резюме можно перегенерировать позже.
                ai_summary = get_ai_summary(
                    case_data["court"],
                    case_data["plaintiff"],
                    case_data["defendant"],
                    case_data["receipt_date"],
                    case_data["claim_amount"],
                )
                case_data["ai_summary"] = ai_summary

                # Сохраняем в базу и добавляем в список
                if add_case(user_id, case_data):
                    report_cases.append(case_data)
                    logger.info(f"  ➕ Новое дело: {case_number}")
            except sqlite3.Error as e:
                logger.error(
                    "❌ Ошибка БД при обработке дела %s (ИНН %s): %s",
                    case_number, inn, e,
                )
                errors.append(
                    f"Ошибка БД по делу {case_number} (клиент {name}): {e}"
                )
                continue

        if report_cases:
            # setdefault: у двух клиентов может совпадать название,
            # раньше вторая запись затирала результаты первой.
            result.setdefault(name, []).extend(report_cases)

    return result, errors
