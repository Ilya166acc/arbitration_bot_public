"""
Обёртка над KAD enricher для использования в нашем боте.
Автоматически обновляет куки при ошибке 451.

Ключевое требование к надёжности: ни один вызов здесь не должен висеть
бесконечно. Playwright (sync API) не умеет прерывать собственные зависшие
операции, поэтому обновление кук вынесено в отдельный дочерний процесс
(multiprocessing.Process) с жёстким тайм-аутом и принудительным
terminate()/kill(). Блокировка _refresh_guard всегда освобождается в блоке
finally основного потока.
"""
import json
import logging
import multiprocessing
from multiprocessing.connection import wait as wait_connections
import os
import platform
import random
import signal
import sys
import threading
import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

# Путь к папке enricher
ENRICHER_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "enricher"
))
if ENRICHER_DIR not in sys.path:
    sys.path.insert(0, ENRICHER_DIR)

COOKIES_FILE = os.path.join(ENRICHER_DIR, "cookies.json")

# Жёсткий лимит на обновление кук: дольше ждать бессмысленно,
# дальше начинается зависание бота (инцидент: >10 часов ожидания).
# Бюджет обязан превышать сумму внутренних капов Playwright
# (enricher/services/cookies.py: запуск 30 c + goto 60 c + ожидание
# сброса DDoS-Guard challenge 60 c + действия ~15 c ≈ 165 c).
# Раньше здесь было 60 c (а в config.py — 120 c): внутренний путь
# браузера легитимно не укладывался в бюджет, и процесс убивался
# ровно по внешнему тайм-ауту (симптом «120 секунд» в проде).
# Значения по умолчанию в parser.py и config.py теперь одинаковы (180);
# если COOKIE_REFRESH_TIMEOUT задан в .env — он должен быть >= 180.
COOKIE_REFRESH_TIMEOUT = float(os.getenv("COOKIE_REFRESH_TIMEOUT", "180"))
# Пауза перед единственным повтором refresh_cookies после тайм-аута:
# даём прокси/сайту и остаткам предыдущего Chromium разойтись.
COOKIE_REFRESH_RETRY_DELAY_SECONDS = float(
    os.getenv("COOKIE_REFRESH_RETRY_DELAY_SECONDS", "10")
)
PROCESS_TERMINATE_GRACE_SECONDS = 3.0

from config import PROXY_URL
from core.proxy import parse_proxy_url, redact_proxy_error
from services.cases import (  # type: ignore
    get_cases, CookieExpiredError, DdosGuardChallengeError, is_ddos_guard_stub,
)
from services.cookies import get_cookies_via_browser, save_cookies  # type: ignore


USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/120.0.0.0 Safari/537.36"
)
START_URL = "https://kad.arbitr.ru/"

# Внутрипроцессная блокировка: защищает от параллельных вызовов refresh_cookies()
# из разных потоков основного процесса (например, asyncio.to_thread / планировщик).
# Управляется ТОЛЬКО в родительском процессе (acquire и release в refresh_cookies);
# дочерний процесс _refresh_worker к _refresh_guard не обращается.
_refresh_guard = threading.Lock()


class CookieRefreshError(RuntimeError):
    """Playwright не смог получить куки."""


class CookieRefreshTimeout(TimeoutError):
    """Обновление кук не уложилось в отведённое время."""


def _refresh_worker(
    conn,
    headless: bool,
    offscreen: bool,
    proxy: dict | None = None,
) -> None:
    """Тело дочернего процесса: браузер + сбор кук.

    Не использует _refresh_guard: блокировка живёт и освобождается строго
    в родительском процессе (в блоке finally функции refresh_cookies).
    """
    # Создаём отдельную группу процессов (POSIX), чтобы при тайм-ауте можно
    # было убить не только воркер, но и дочерние процессы Playwright/Chromium.
    if hasattr(os, "setsid"):
        try:
            os.setsid()
        except OSError:
            pass

    if not logging.getLogger().handlers:
        logging.basicConfig(
            level=os.getenv("LOG_LEVEL", "INFO"),
            format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        )

    try:
        data = get_cookies_via_browser(
            start_url=START_URL,
            proxy=proxy,
            user_agent=USER_AGENT,
            headless=headless,
            offscreen=offscreen,
        )
        payload = {"ok": True, "data": data}
    except Exception as exc:
        # Передаём сериализуемые поля: исключения Playwright могут быть не-picklable.
        payload = {
            "ok": False,
            "error": str(exc),
            "error_type": type(exc).__name__,
            "is_timeout": (
                isinstance(exc, TimeoutError)
                or "timeout" in type(exc).__name__.lower()
            ),
        }

    try:
        conn.send(payload)
    except Exception:
        # Основной процесс уже мог закрыть канал по тайм-ауту.
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _terminate_process(proc) -> None:
    """Гарантированно завершает дочерний процесс (terminate -> kill -> join).

    На POSIX дополнительно завершает всю группу процессов воркера, если его
    пришлось убивать принудительно, чтобы не оставлять осиротевший Chromium.
    """
    if proc is None:
        return

    try:
        alive = proc.is_alive()
    except ValueError:
        # Процесс уже закрыт (proc.close() вызывался ранее).
        return

    pid = getattr(proc, "pid", None)
    pgid = None
    if alive and pid and hasattr(os, "getpgid") and hasattr(os, "killpg"):
        try:
            candidate_pgid = os.getpgid(pid)
            if candidate_pgid == pid and candidate_pgid != os.getpgid(0):
                pgid = candidate_pgid
        except OSError:
            pgid = None

    if alive:
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except OSError:
                pass
        try:
            proc.terminate()
        except OSError:
            pass

        proc.join(timeout=PROCESS_TERMINATE_GRACE_SECONDS)

        if proc.is_alive():
            if pgid is not None:
                try:
                    os.killpg(pgid, signal.SIGKILL)
                except OSError:
                    pass
            try:
                proc.kill()
            except OSError:
                pass
            proc.join(timeout=5)

        # Добиваем возможные оставшиеся процессы Chromium в группе воркера.
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGKILL)
            except OSError:
                pass
    elif pid is not None:
        proc.join(timeout=1)

    if not proc.is_alive():
        try:
            proc.close()
        except (AttributeError, ValueError):
            pass


def refresh_cookies(timeout: float | None = None, _is_retry: bool = False) -> None:
    """Обновляет cookies.json через Playwright в отдельном процессе с жёстким тайм-аутом.

    Работает в дочернем daemon-процессе `multiprocessing.Process`: если
    Playwright зависает дольше `timeout` секунд, процесс принудительно
    убивается через `proc.terminate()` / `proc.kill()`, а `_refresh_guard`
    гарантированно освобождается в блоке `finally` основного потока.

    При CookieRefreshTimeout (родительский бюджет исчерпан) делается
    ровно один повтор после паузы COOKIE_REFRESH_RETRY_DELAY_SECONDS:
    тайм-аут на границе бюджетов (запуск+goto+challenge) — самая частая
    причина «куки не обновились», и свежая попытка нередко проходит.
    Повтор — рекурсивный вызов с _is_retry=True ПОСЛЕ освобождения
    _refresh_guard в finally, иначе второй вызов сам упрётся в guard.
    CookieRefreshError (явная ошибка воркера: прокси 407, пустые куки,
    challenge не сбросился) НЕ повторяется — причина не в бюджете.
    """
    timeout = COOKIE_REFRESH_TIMEOUT if timeout is None else timeout
    proxy_settings = parse_proxy_url(PROXY_URL)
    proxy = proxy_settings.as_playwright() if proxy_settings else None
    # Маскированный сервер прокси для логов/исключений (без credentials:
    # proxy_settings.server не содержит логина/пароля).
    proxy_label = proxy_settings.server if proxy_settings else "нет (прямое соединение)"

    proc = None
    parent_conn = None
    child_conn = None
    _guard_acquired = False
    _timeout_error: CookieRefreshTimeout | None = None

    try:
        if not _refresh_guard.acquire(blocking=False):
            raise CookieRefreshTimeout(
                "Предыдущая попытка обновления кук всё ещё не завершилась"
            )
        _guard_acquired = True

        logger.info(
            "🔁 Обновляю куки через Playwright (тайм-аут %.0f с, прокси: %s)...",
            timeout, proxy_label,
        )
        is_windows = platform.system() == "Windows"
        # По умолчанию headless=True на любой ОС (серверу дисплей не нужен).
        # Headed-режим — только явная отладка: HEADLESS=false в окружении.
        _headless_env = os.getenv("HEADLESS", "true").strip().lower()
        headless = _headless_env not in ("0", "false", "no")
        # Offscreen-окно имеет смысл только для headed-запуска на Windows.
        offscreen = (not headless) and is_windows

        # Используем 'spawn', чтобы избежать дедлоков fork() в многопоточном
        # процессе (asyncio + asyncio.to_thread) на Linux и одинаково работать
        # на Linux и Windows.
        mp_ctx = multiprocessing.get_context("spawn")
        parent_conn, child_conn = mp_ctx.Pipe(duplex=False)
        proc = mp_ctx.Process(
            target=_refresh_worker,
            args=(
                child_conn,
                headless,
                offscreen,
                proxy,
            ),
            name="cookie-refresh",
            daemon=True,
        )
        proc.start()
        # Закрываем пишущий конец канала в родителе, чтобы при аварийном
        # падении воркера сразу получить EOF на parent_conn.
        child_conn.close()
        child_conn = None

        ready = wait_connections([parent_conn, proc.sentinel], timeout=timeout)
        if not ready:
            logger.critical(
                "⛔ Playwright не уложился в %.0f с — принудительно завершаю "
                "процесс (pid=%s, прокси: %s).",
                timeout,
                proc.pid,
                proxy_label,
            )
            _terminate_process(proc)
            proc = None
            raise CookieRefreshTimeout(
                f"Обновление кук через Playwright не завершилось за "
                f"{timeout:.0f} с (прокси: {proxy_label})"
            )

        result = None
        if parent_conn in ready or parent_conn.poll():
            try:
                result = parent_conn.recv()
            except (EOFError, OSError):
                result = None

        # Даём воркеру корректно завершиться после отправки результата.
        proc.join(timeout=5)

        if not isinstance(result, dict):
            exit_code = proc.exitcode
            logger.error(
                "❌ Процесс Playwright завершился без результата (код %s).",
                exit_code,
            )
            raise CookieRefreshError(
                f"Процесс Playwright завершился без результата (код {exit_code})"
            )

        if not result.get("ok"):
            raw_error = result.get("error") or "неизвестная ошибка"
            error_type = result.get("error_type") or "Error"
            is_timeout = bool(result.get("is_timeout"))
            safe_error = (
                redact_proxy_error(raw_error, proxy_settings.url)
                if proxy_settings is not None
                else raw_error
            )

            if is_timeout:
                logger.error("❌ Playwright завершился с тайм-аутом: %s", safe_error)
                raise CookieRefreshError(
                    f"Ошибка Playwright при обновлении кук: {safe_error}"
                )

            if proxy_settings is not None:
                logger.error(
                    "❌ Прокси %s не сработал при обновлении кук: %s",
                    proxy_settings.server,
                    safe_error,
                )
                raise CookieRefreshError(
                    f"Прокси {proxy_settings.server} не сработал при обновлении кук: {safe_error}"
                )

            logger.error(
                "❌ Не удалось получить куки через Playwright (%s): %s",
                error_type,
                safe_error,
            )
            raise CookieRefreshError(
                f"Не удалось получить куки через Playwright ({error_type}): {safe_error}"
            )

        data = result.get("data")
        cookies = (data or {}).get("cookies") or {}
        if not cookies:
            raise CookieRefreshError("Playwright вернул пустой набор кук")

        save_cookies(COOKIES_FILE, data)
        logger.info("✅ Куки обновлены: %d шт.", len(cookies))
    except CookieRefreshTimeout as exc:
        # Не пробрасываем сразу: сначала finally освободит _refresh_guard,
        # и только потом (ниже) решим про повтор. CookieRefreshError сюда
        # не попадает и пробрасывается как раньше.
        _timeout_error = exc
    finally:
        try:
            for conn in (child_conn, parent_conn):
                if conn is not None:
                    try:
                        conn.close()
                    except Exception:
                        pass
            _terminate_process(proc)
        finally:
            if _guard_acquired:
                _refresh_guard.release()

    if _timeout_error is not None:
        if _is_retry:
            raise _timeout_error
        # В offline-тестах, извлекающих функцию без модуля, глобальной
        # константы может не быть — тогда повтор без паузы (globals().get),
        # в проде значение всегда задано на уровне модуля.
        _retry_delay = globals().get("COOKIE_REFRESH_RETRY_DELAY_SECONDS", 0) or 0
        logger.error(
            "❌ Обновление кук не уложилось в тайм-аут (прокси: %s) — "
            "повторная попытка через %.0f с...",
            proxy_label, float(_retry_delay),
        )
        _time_mod = globals().get("time")
        if _retry_delay and _time_mod is not None:
            _time_mod.sleep(float(_retry_delay))
        return refresh_cookies(timeout, _is_retry=True)


def fetch_cases_by_inn(inn: str, days_back: int = 30, cookies_file: str = COOKIES_FILE,
                       max_pages: int = 50) -> list:
    now = datetime.now(ZoneInfo("Europe/Moscow"))
    date_to = now.strftime("%d.%m.%Y")
    date_from = (now - timedelta(days=days_back)).strftime("%d.%m.%Y")
    logger.info(f"🔍 Ищем дела по ИНН {inn} с {date_from} по {date_to}")

    def _fetch_all_pages() -> list:
        all_cases = []
        page = 1
        while True:
            rows, _, _, _, pages_count, html = get_cases(
                cookies_file=cookies_file, page=page, count=25,
                courts=None, sides=[inn],
                date_from=date_from, date_to=date_to, include_html=True
            )
            if not rows:
                # ⚠️ Пустой rows может означать:
                # 1) дел реально нет (маркеры «ничего не найдено» или
                #    валидный пустой JSON) — нормально;
                # 2) DDoS-Guard вернул JS-challenge-заглушку (200-й stub
                #    вида «Checking your browser», в проде ~241 б.) —
                #    аномалия, куки надо обновить;
                # 3) короткий (<500 б.) ответ вообще без маркеров дел —
                #    тоже подозрительная заглушка, а не «0 дел».
                # Раньше случай (3) между 50 и 500 байтами молча давал
                # «0 дел», а в списке маркеров не было please wait/js-challenge.
                html_text = html or ""
                html_lower = html_text.lower()

                # Детектор заглушки живёт в services.cases; через
                # globals().get — функция извлекается в тестах без него.
                _detector = globals().get("is_ddos_guard_stub")
                if callable(_detector):
                    try:
                        _is_stub = bool(_detector(html_text))
                    except Exception:
                        _is_stub = False
                else:
                    _is_stub = any(m in html_lower for m in (
                        "ddos-guard", "__ddg", "ddos guard", "ddosguard",
                        "cf-chl", "checking your browser", "just a moment",
                        "please wait", "js-challenge",
                        "проверка браузера", "доступ ограничен", "captcha",
                    ))
                _error_cls = globals().get("DdosGuardChallengeError") or CookieExpiredError
                if _is_stub:
                    raise _error_cls(
                        "DDoS-Guard вернул страницу проверки вместо "
                        "результатов поиска"
                    )

                # Явные маркеры «дел нет» от самого kad.arbitr.
                empty_markers = (
                    "num_case",            # маркер строки дела в HTML
                    "дела не найдены",
                    "b-found-nothing",     # класс блока «ничего не найдено»
                    "не найдено",
                    "нет результатов",
                )
                is_legit_empty = any(m in html_lower for m in empty_markers)

                # Пустой JSON-ответ от API: {"rows":[],"totalCount":0} —
                # легальное «дел нет» (в логе тоже ~241 б., но это
                # машиночитаемый ответ, а не HTML-заглушка).
                if not is_legit_empty and html_text:
                    stripped = html_text.strip()
                    _json_mod = globals().get("json")
                    if _json_mod is not None and stripped.startswith("{") and stripped.endswith("}"):
                        try:
                            data = _json_mod.loads(stripped)
                            if isinstance(data, dict):
                                if data.get("rows") == [] or data.get("totalCount") == 0:
                                    is_legit_empty = True
                        except (ValueError, TypeError):
                            pass

                if is_legit_empty:
                    logger.info("ℹ️ По ИНН %s дел не найдено (подтверждено маркерами сайта)", inn)
                elif len(html_text.strip()) < 500:
                    # Короткий ответ без маркеров дел и без валидного
                    # пустого JSON: настоящая страница поиска KAD так
                    # не выглядит. Это stub (в т.ч. ~241 б. из прод-лога)
                    # или обрезанный ответ — обновляем куки и повторяем,
                    # а не сообщаем пользователю «0 дел».
                    raise _error_cls(
                        "Короткий пустой ответ SearchInstances "
                        f"({len(html_text.strip())} б.) без маркеров дел — "
                        "вероятно, заглушка DDoS-Guard"
                    )
                else:
                    # Контент есть, но явных маркеров нет — не роняем проверку,
                    # а логируем для диагностики. Лучше пропустить клиента,
                    # чем уронить всю проверку.
                    logger.warning(
                        "⚠️ По ИНН %s пустой результат без явных маркеров. "
                        "Первые 200 символов ответа: %r",
                        inn, html_text[:200],
                    )
            all_cases.extend(rows)

            try:
                pages_count = int(pages_count)
            except (TypeError, ValueError):
                pages_count = 1

            if page >= pages_count:
                break
            # Защита от бесконечного цикла, если сайт вернул некорректное
            # количество страниц (например, 999999). max_pages ограничивает
            # и трафик, и время проверки одного ИНН.
            if page >= max_pages:
                logger.warning(
                    "⚠️ Достигнут предел %d страниц для ИНН %s — пагинация остановлена.",
                    max_pages, inn,
                )
                break
            time.sleep(random.uniform(2.0, 4.0))
            page += 1
        return all_cases

    last_error: Exception | None = None
    for attempt in range(2):
        try:
            return _fetch_all_pages()
        except (CookieExpiredError, FileNotFoundError) as exc:
            last_error = exc
            if attempt == 0:
                logger.warning("⚠️ Куки протухли, обновляю...")
                # CookieRefreshTimeout (TimeoutError) пробрасывается наверх:
                # повторять запрос с неработающими куками бессмысленно.
                refresh_cookies()
                time.sleep(3)
            else:
                raise

    # Недостижимо, но без этого читатель может решить, что возможен return None.
    raise last_error or CookieExpiredError("Не удалось получить дела")