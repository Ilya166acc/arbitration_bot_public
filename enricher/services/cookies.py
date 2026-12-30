import json
import logging
import os
from threading import Lock

from playwright.sync_api import sync_playwright

logger = logging.getLogger(__name__)

# === Жёсткие тайм-ауты Playwright (миллисекунды) ===
# Без них page.goto()/click()/is_visible() могут ждать ответа бесконечно:
# именно так проверка зависла более чем на 10 часов.
PAGE_TIMEOUT_MS = int(os.getenv("PLAYWRIGHT_PAGE_TIMEOUT_MS", "60000"))
BROWSER_LAUNCH_TIMEOUT_MS = int(os.getenv("PLAYWRIGHT_LAUNCH_TIMEOUT_MS", "30000"))

# Сколько ждём, пока JS-challenge DDoS-Guard сам сбросится (выставит
# challenge-куки и перезагрузит страницу на настоящий kad.arbitr).
# Раньше после goto был один фиксированный NAVIGATION_SETTLE_MS=5 c:
# если challenge работал дольше, куки собирались ДО прохождения
# проверки — пустые/нерабочие, а поиск по challenge-странице молча
# ничего не нажимал. Теперь опрашиваем title/content до сброса.
CHALLENGE_WAIT_MS = int(os.getenv("PLAYWRIGHT_CHALLENGE_WAIT_MS", "60000"))
CHALLENGE_POLL_MS = int(os.getenv("PLAYWRIGHT_CHALLENGE_POLL_MS", "2000"))

# Бюджет мастера (core/parser.py COOKIE_REFRESH_TIMEOUT, по умолчанию
# 180 c) обязан превышать сумму внутренних капов ниже: launch 30 c +
# goto 60 c + challenge 60 c + действия ~15 c ≈ 165 c < 180 c.
# Раньше было наоборот (внутренние капы в сумме >120 c при внешнем
# тайм-ауте 120 c): родитель убивал процесс ровно на 120-й секунде,
# посреди waits — отсюда «cookie refresh times out after 120 seconds».

# Внутренний бюджет ожиданий после навигации/challenge.
NAVIGATION_SETTLE_MS = 5000
ACTION_SETTLE_MS = 1000
CLICK_RESULT_WAIT_MS = 8000
VISIBILITY_TIMEOUT_MS = 2000

# Реалистичный браузерный профиль (раньше 1366x768 выдавал метаданные).
VIEWPORT_WIDTH = 1920
VIEWPORT_HEIGHT = 1080

# Признаки незавершённого JS-challenge в title/content страницы.
_CHALLENGE_MARKERS = (
    "ddos-guard", "ddos guard", "ddosguard", "__ddg",
    "checking your browser", "just a moment", "please wait",
    "js-challenge", "cf-chl", "проверка браузера",
)


class DdosGuardChallengeError(RuntimeError):
    """JS-challenge DDoS-Guard не сбросился за отведённое время.

    Сообщение содержит title страницы на момент отказа — родительский
    процесс (core/parser.py) пишет его в основной лог.
    """


def default_headless() -> bool:
    """По умолчанию headless=True; выключенный браузер — только отладка.

    HEADLESS=false (или 0/no) — для ручной диагностики на машине с
    дисплеем. На сервере без X-сервера headed-браузер не запустится.
    """
    return os.getenv("HEADLESS", "true").strip().lower() not in ("0", "false", "no")

_cookie_write_lock = Lock()


def get_cookies_via_browser(start_url: str, proxy: dict | None, user_agent: str,
                            headless: bool = True, offscreen: bool = False) -> dict:
    with sync_playwright() as p:
        args = ['--disable-blink-features=AutomationControlled']
        if offscreen and not headless:
            args.extend(['--window-position=-32000,-32000', '--window-size=1920,1080'])

        # ВАЖНО: единственный источник правды про headless — параметр
        # headless. Раньше здесь стояло захардкоженное "headless": False,
        # а для headless=True лишь добавлялся аргумент '--headless=new':
        # Playwright запускал headed-браузер с ручным флагом, что на
        # сервере без дисплея ненадёжно и маскируется под «тайм-аут».
        launch_kwargs = {
            "headless": headless,
            "args": args,
            "timeout": BROWSER_LAUNCH_TIMEOUT_MS,
        }
        if proxy:
            launch_kwargs["proxy"] = proxy
            logger.info(f"🌐 Использую прокси: {proxy.get('server', 'unknown')}") # <--- Логирование прокси!
        else:
            logger.info("⚠️ Прокси НЕ используется, прямое подключение.")

        logger.info("Запускаю браузер для получения кук...")
        browser = p.chromium.launch(**launch_kwargs)
        context = None

        try:
            context = browser.new_context(
                user_agent=user_agent,
                locale='ru-RU',
                timezone_id='Europe/Moscow',
                ignore_https_errors=True,
                viewport={
                    "width": int(globals().get("VIEWPORT_WIDTH", 1920)),
                    "height": int(globals().get("VIEWPORT_HEIGHT", 1080)),
                },
            )
            # === Stealth (минимальный, без внешних зависимостей) ===
            # navigator.webdriver — первый признак автоматизации для
            # антиботов; прячем его и добавляем языковые/плагинные
            # признаки обычного Chrome. Если установлен пакет
            # playwright-stealth — применяем и его (best-effort: разные
            # версии имеют разное API, поэтому всё в try/except).
            try:
                context.add_init_script("""
                    Object.defineProperty(navigator, 'webdriver', {
                        get: () => false,
                    });
                    Object.defineProperty(navigator, 'languages', {
                        get: () => ['ru-RU', 'ru', 'en-US', 'en'],
                    });
                    Object.defineProperty(navigator, 'plugins', {
                        get: () => [1, 2, 3, 4, 5],
                    });
                    window.chrome = window.chrome || { runtime: {} };
                """)
            except Exception as e:
                logger.warning("Не удалось задать stealth init-script: %s", e)
            # browser.new_context() в Playwright не принимает аргумент timeout,
            # поэтому задаём жёсткий лимит 45 с на контексте и странице.
            context.set_default_timeout(PAGE_TIMEOUT_MS)
            context.set_default_navigation_timeout(PAGE_TIMEOUT_MS)
            page = context.new_page()
            page.set_default_timeout(PAGE_TIMEOUT_MS)
            page.set_default_navigation_timeout(PAGE_TIMEOUT_MS)

            # Опциональный playwright-stealth, если пакет установлен
            # (в requirements его нет — ручной init-script выше обязателен,
            # этот блок только усиливает профиль, когда пакет доступен).
            try:
                from playwright_stealth import Stealth as _StealthCls
                _StealthCls().apply_stealth_sync(page)
            except Exception:
                try:
                    from playwright_stealth import stealth_sync as _stealth_sync
                    _stealth_sync(page)
                except Exception as e:
                    logger.debug(
                        "playwright-stealth недоступен (%s) — использую ручной stealth",
                        e,
                    )

            logger.info("Перехожу на %s", start_url)
            try:
                response = page.goto(
                    start_url,
                    wait_until='domcontentloaded',
                    timeout=PAGE_TIMEOUT_MS,
                )
                if proxy and response is not None and getattr(response, "status", None) == 407:
                    raise RuntimeError("Прокси требует авторизацию (HTTP 407)")
                page.wait_for_timeout(NAVIGATION_SETTLE_MS)
            except Exception as e:
                if proxy and (
                    "407" in str(e)
                    or "proxy" in str(e).lower()
                    or "err_tunnel" in str(e).lower()
                ):
                    raise
                logger.warning("Не удалось загрузить страницу: %s", e)

            # === ЖДЁМ СБРОСА JS-CHALLENGE DDoS-GUARD ===
            # goto(wait_until='domcontentloaded') возвращается сразу после
            # загрузки interstitial-страницы, а сам challenge JS ещё
            # работает: ставит __ddg-куки и перезагружает на настоящий
            # сайт. Раньше здесь был один wait_for_timeout(5000), и при
            # медленном challenge куки собирались раньше времени.
            # Теперь опрашиваем title/content, пока не исчезнут маркеры
            # challenge (бюджет — CHALLENGE_WAIT_MS, по умолчанию 60 c;
            # время считаем суммой пауз wait_for_timeout, а не wall-clock,
            # чтобы не зависеть от доступности модуля time в этом scope).
            _challenge_wait_ms = int(globals().get("CHALLENGE_WAIT_MS", 60000) or 0)
            _challenge_poll_ms = int(globals().get("CHALLENGE_POLL_MS", 2000) or 2000)
            _challenge_markers = globals().get("_CHALLENGE_MARKERS") or (
                "ddos-guard", "ddos guard", "ddosguard", "__ddg",
                "checking your browser", "just a moment", "please wait",
                "js-challenge", "cf-chl", "проверка браузера",
            )
            _elapsed_ms = 0
            _last_title = ""
            while True:
                try:
                    _title = page.title()
                except Exception:
                    _title = ""
                try:
                    _content = page.content()
                except Exception:
                    _content = ""
                _last_title = _title if isinstance(_title, str) else str(_title or "")
                _combined = (
                    _last_title + " "
                    + (_content if isinstance(_content, str) else str(_content or ""))
                ).lower()
                if not any(m in _combined for m in _challenge_markers):
                    break
                if _elapsed_ms >= _challenge_wait_ms:
                    logger.error(
                        "⛔ DDoS-Guard challenge не сбросился за %d мс "
                        "(title=%r, прокси=%s)",
                        _challenge_wait_ms, _last_title,
                        proxy.get("server", "нет") if proxy else "нет (прямое)",
                    )
                    _err_cls = globals().get("DdosGuardChallengeError") or RuntimeError
                    raise _err_cls(
                        "DDoS-Guard challenge не сбросился за "
                        f"{_challenge_wait_ms} мс (title={_last_title!r})"
                    )
                logger.info(
                    "⏳ DDoS-Guard challenge ещё активен (title=%r), жду сброса...",
                    _last_title,
                )
                page.wait_for_timeout(_challenge_poll_ms)
                _elapsed_ms += _challenge_poll_ms
            logger.info("Challenge пройден/сброшен (title=%r)", _last_title)

            # === УЛЬТИМАТИВНАЯ ОЧИСТКА ОТ БАННЕРОВ (НАШ ФИКС) ===
            try:
                page.evaluate("""
                    const selectors = ['.b-promo_notification-popup_wrapper', '.b-promo_notification-popup', '.b-promo_notification', '.modal-backdrop', '[class*="overlay"]', '[class*="popup"]'];
                    selectors.forEach(sel => {
                        document.querySelectorAll(sel).forEach(el => el.remove());
                    });
                    document.body.style.overflow = 'auto';
                """)
                page.wait_for_timeout(1000)
            except Exception as e:
                logger.warning("Ошибка при очистке баннеров: %s", e)

            # === ИМИТАЦИЯ И ПОИСК (НАШ ФИКС) ===
            try:
                page.mouse.move(500, 300)
                page.mouse.click(500, 300)
                page.wait_for_timeout(ACTION_SETTLE_MS)
                page.mouse.wheel(0, 500)
                page.wait_for_timeout(ACTION_SETTLE_MS)

                find_btn = page.locator('button[type="submit"]', has_text="Найти")
                if find_btn.first.is_visible(timeout=VISIBILITY_TIMEOUT_MS):
                    # force=True обходит любые невидимые преграды
                    find_btn.first.click(force=True) 
                    logger.info("Нажали кнопку 'Найти', ждем загрузки результатов...")
                    
                    try:
                        page.wait_for_selector('a.num_case, .b-found-nothing', timeout=CLICK_RESULT_WAIT_MS)
                        logger.info("Результаты поиска успешно загрузились!")
                    except Exception:
                        logger.warning("Не дождались таблицы результатов.")
                        
                    page.wait_for_timeout(3000)
            except Exception as e:
                logger.warning("Ошибка при поиске: %s", e)

            logger.info("Собираю куки...")
            cookie_list = context.cookies()
            cookie_dict = {c['name']: c['value'] for c in cookie_list}
            logger.info("Собрано кук: %d", len(cookie_dict))
            return {"cookies": cookie_dict, "cookiesRaw": cookie_list}

        except Exception as e:
            # Challenge не сбросился: пробрасываем наверх (вместе с title
            # в сообщении), а не возвращаем пустые куки — иначе родитель
            # сохранит бесполезный challenge-набор или потеряет причину.
            if "DDoS-Guard challenge" in str(e):
                raise
            if proxy and (
                "407" in str(e)
                or "proxy" in str(e).lower()
                or "err_tunnel" in str(e).lower()
            ):
                raise
            logger.error("Критическая ошибка внутри Playwright: %s", e)
            return {"cookies": {}, "cookiesRaw": []}
        finally:
            for resource, name in ((context, "контекст"), (browser, "браузер")):
                if resource is None:
                    continue
                try:
                    resource.close()
                except Exception as e:
                    logger.warning("Не удалось закрыть %s Playwright: %s", name, e)
            logger.info("Браузер закрыт.")


def load_cookies(file_path: str) -> dict:
    with open(file_path, 'r', encoding='utf-8') as f:
        data = json.load(f)
    # Всегда возвращаем именно словарь кук (может быть пустым)
    return data.get('cookies', {})

def save_cookies(file_path: str, data: dict) -> None:
    """Атомарно сохраняет куки в файл, чтобы избежать чтения полусырого файла."""
    tmp_path = os.fspath(file_path) + ".tmp"
    with _cookie_write_lock:
        try:
            with open(tmp_path, 'w', encoding='utf-8') as f:
                json.dump(data, f, ensure_ascii=False, indent=2)
            os.replace(tmp_path, file_path)
        finally:
            if os.path.exists(tmp_path):
                os.remove(tmp_path)
