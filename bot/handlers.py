import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
import logging
import os
import threading
from html import escape

from aiogram.filters.command import CommandObject
from aiogram import Bot, Router
from aiogram.exceptions import TelegramForbiddenError, TelegramNetworkError
from aiogram.filters import CommandStart, Command
from aiogram.types import Message

from database.db import (
    get_all_clients,
    add_client,
    delete_client_with_cases,
    get_client_by_inn,
    get_cases_by_client,  # <--- Добавлен недостающий импорт для /report
    get_all_user_ids,
    set_last_check_time,
)
from core.loader import load_clients_from_csv
from core.checker import check_all_clients

logger = logging.getLogger(__name__)

# Максимальное время на одну проверку. asyncio.wait_for не умеет убивать
# поток с Playwright, но он гарантирует, что бот перестанет ждать и
# ответит пользователю, а не зависнет на часы.
# 450 секунд — запас для медленных прокси (обновление кук + обход DDoS-Guard).
CHECK_TIMEOUT_SECONDS = int(os.getenv("CHECK_TIMEOUT_SECONDS", "450"))

# Выделенный пул потоков для скрапинга (Playwright/браузер).
# max_workers=2: не больше двух одновременных проверок, и «зависшие»
# потоки Playwright не занимают дефолтный executor, которым пользуются
# DB-операции (asyncio.to_thread) — они остаются отзывчивыми.
_scrape_pool = ThreadPoolExecutor(max_workers=2)

# Per-user блокировки: проверка одного пользователя не блокирует
# проверки других (раньше была одна глобальная _check_lock — один
# медленный пользователь задерживал всех).
_user_locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

# Per-user флаги занятости. Нужны потому, что после тайм-аута поток
# check_all_clients продолжает работу: снимает флаг только он сам,
# поэтому новый /check для ТОГО ЖЕ пользователя не запустит второй
# браузер параллельно первому, а другие пользователи не ждут.
_user_busy: dict[int, threading.Event] = defaultdict(threading.Event)


def _check_in_thread(user_id: int, override_days_back: int | None = None):
    """Выполняет блокирующую проверку и всегда снимает флаг занятости.

    Снимает флаг именно поток-исполнитель (finally), поэтому исключение или
    отмена ожидания со стороны event loop не оставляют проверку «залоченной»
    навсегда. CHECK_TIMEOUT_SECONDS передаётся в checker как дедлайн.

    override_days_back передаётся только в режиме /check <N>: плановая
    проверка и /check без аргумента идут по days_back клиента из БД.
    """
    try:
        if override_days_back is None:
            return check_all_clients(user_id, timeout_seconds=CHECK_TIMEOUT_SECONDS)
        return check_all_clients(
            user_id,
            timeout_seconds=CHECK_TIMEOUT_SECONDS,
            override_days_back=override_days_back,
        )
    finally:
        busy = _user_busy.get(user_id)
        if busy is not None:
            busy.clear()


def html_value(value: object) -> str:
    return escape(str(value) if value is not None else "—")


def is_valid_inn(inn: str) -> bool:
    if not inn.isascii() or not inn.isdigit() or len(inn) not in (10, 12):
        return False
    digits = list(map(int, inn))

    def checksum(weights: tuple[int, ...]) -> int:
        return sum(digit * weight for digit, weight in zip(digits, weights)) % 11 % 10

    if len(inn) == 10:
        return digits[9] == checksum((2, 4, 10, 3, 5, 9, 4, 6, 8))
    return (
        digits[10] == checksum((7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
        and digits[11] == checksum((3, 7, 2, 4, 10, 3, 5, 9, 4, 6, 8))
    )


def _run_health_checks() -> list[str]:
    """Синхронная диагностика KAD: прокси, файл кук, валидность кук.

    Возвращает человекочитаемые строки (без HTML — экранирует вызывающий
    код). Никаких автоматических исправлений: это диагностика, куки при
    необходимости обновит ближайший /check. Импорты ленивые, чтобы
    функция работала и при извлечении в offline-тестах с подменой модулей.
    """
    lines: list[str] = []

    # --- Прокси (только masked-сервер, без credentials) ---
    proxy_url = None
    parse_proxy_url = None
    redact_proxy_error = None
    try:
        from config import PROXY_URL
        from core.proxy import parse_proxy_url as _parse_proxy_url
        from core.proxy import redact_proxy_error as _redact_proxy_error

        proxy_url = PROXY_URL
        parse_proxy_url = _parse_proxy_url
        redact_proxy_error = _redact_proxy_error
        proxy_settings = parse_proxy_url(proxy_url)
        if proxy_settings is not None:
            lines.append(f"Прокси: настроен ({proxy_settings.server})")
        else:
            lines.append("Прокси: не задан (прямое соединение)")
    except Exception as e:
        # ProxyConfigError не содержит credentials (см. core/proxy.py).
        lines.append(f"Прокси: ОШИБКА КОНФИГУРАЦИИ — {e}")

    def _safe(error: object) -> str:
        text = redact_proxy_error(error, proxy_url) if redact_proxy_error else str(error)
        return text[:200]

    # --- Файл кук ---
    cookies: dict = {}
    cookies_loaded = False
    try:
        from core.parser import COOKIES_FILE
        from services.cookies import load_cookies

        if os.path.exists(COOKIES_FILE):
            cookies = load_cookies(COOKIES_FILE) or {}
            cookies_loaded = True
            lines.append(f"Куки: файл найден, ключей: {len(cookies)}")
        else:
            lines.append(f"Куки: файл отсутствует ({COOKIES_FILE}) — создастся при /check")
    except Exception as e:
        lines.append(f"Куки: не удалось прочитать — {type(e).__name__}: {_safe(e)}")

    # --- Валидность кук: один поисковый запрос без автоматического refresh ---
    if cookies_loaded and cookies:
        try:
            from services.cases import build_cases_request, fetch_cases_html

            search_url, headers, payload, proxies = build_cases_request(
                page=1, count=1, sides=[]
            )
            fetch_cases_html(search_url, cookies, headers, payload, proxies)
            lines.append("Куки: валидны (SearchInstances ответил, заглушки нет)")
        except Exception as e:
            name = type(e).__name__
            message = str(e)
            if "451" in message or "CookieExpired" in name or "DdosGuard" in name:
                lines.append(
                    "Куки: ПРОТУХЛИ или сайт отдаёт заглушку DDoS-Guard "
                    "(451/challenge) — ближайший /check обновит их автоматически"
                )
            elif "Proxy" in name or "407" in message:
                lines.append(f"Прокси: ОШИБКА ПОДКЛЮЧЕНИЯ — {_safe(e)}")
            else:
                lines.append(f"Куки: не удалось проверить ({name}: {_safe(e)})")
    elif cookies_loaded:
        lines.append("Куки: файл пустой — валидность не проверялась, обновятся при /check")

    return lines


router = Router()
MAX_MESSAGE_LENGTH = 3800

# Сеть до api.telegram.org периодически рвётся (Connection reset by peer).
# Такой сбой не должен обрывать отправку отчёта и ронять обработчик:
# до трёх попыток с паузой 3 секунды.
SEND_MAX_ATTEMPTS = 3
SEND_RETRY_DELAY_SECONDS = 3


def split_report(text: str, max_len: int = MAX_MESSAGE_LENGTH) -> list[str]:
    if len(text) <= max_len:
        return [text]

    parts = []
    current = ""
    for block in text.split("\n  • "):
        if current:
            candidate = current + "\n  • " + block
        else:
            candidate = block

        if len(candidate) > max_len:
            if current:
                parts.append(current)
            current = "  • " + block
        else:
            current = candidate

    if current:
        parts.append(current)

    return parts


async def _answer_with_retry(message: Message, text: str,
                             parse_mode: str | None = "HTML") -> None:
    """Отправляет одно сообщение, повторяя попытку при сетевых сбоях Telegram.

    После SEND_MAX_ATTEMPTS неудач исключение пробрасывается выше: его
    залогирует вызывающий код или глобальный обработчик ошибок в main.py.
    """
    last_error: Exception | None = None

    for attempt in range(1, SEND_MAX_ATTEMPTS + 1):
        try:
            await message.answer(text, parse_mode=parse_mode)
            return
        except TelegramNetworkError as e:
            last_error = e
            logger.warning(
                "🌐 Сетевая ошибка Telegram (попытка %d/%d): %s",
                attempt, SEND_MAX_ATTEMPTS, e,
            )
            if attempt < SEND_MAX_ATTEMPTS:
                await asyncio.sleep(SEND_RETRY_DELAY_SECONDS)

    logger.error(
        "❌ Не удалось отправить сообщение после %d попыток: %s",
        SEND_MAX_ATTEMPTS, last_error,
    )
    raise last_error


async def send_long_message(message: Message, text: str) -> None:
    parts = split_report(text)
    total = len(parts)

    for i, part in enumerate(parts, start=1):
        if total > 1:
            header = f"📄 <b>Часть {html_value(i)}/{html_value(total)}</b>\n\n"
        else:
            header = ""

        try:
            # Ретраи при сетевых сбоях уже внутри _answer_with_retry.
            await _answer_with_retry(message, header + part, parse_mode="HTML")
        except TelegramNetworkError:
            # Сеть так и не восстановилась за 3 попытки — пробрасываем,
            # чтобы сбой был залогирован, а не проглочен молча.
            raise
        except Exception as e:
            # TelegramBadRequest и прочие ошибки разметки: повторяем без HTML,
            # чтобы текст отчёта всё равно дошёл до пользователя.
            logger.warning(
                "⚠️ Не удалось отправить сообщение с HTML (%s). "
                "Повторяю без parse_mode.", e,
            )
            await _answer_with_retry(message, header + part, parse_mode=None)

        if i < total:
            await asyncio.sleep(0.5)


@router.message(CommandStart())
async def cmd_start(message: Message):
    await message.answer(
        f"👋 Здравствуйте, {html_value(message.from_user.full_name)}!\n\n"
        "Я — бот для мониторинга арбитражных дел.\n\n"
        "Что я умею:\n"
        "• /add — добавить клиента\n"
        "• /clients — показать список клиентов\n"
        "• /check — запустить проверку вручную\n"
        "• /health — проверить прокси и куки (диагностика)\n"
        "• /report — прислать последний отчёт\n"
        "• /help — справка\n\n"
        "Проверки запускаются автоматически по расписанию.",
        parse_mode="HTML"
    )


@router.message(Command("help"))
async def cmd_help(message: Message):
    await message.answer(
        "📖 <b>Справка по командам</b>\n\n"
        "/start — приветствие\n"
        "/clients — список отслеживаемых клиентов\n"
        "/add <code>&lt;ИНН&gt; &lt;Название&gt;</code> — добавить клиента\n"
        "/del <code>&lt;ИНН&gt;</code> — удалить клиента\n"
        "/load — загрузить клиентов из CSV\n"
        "/check — только новые дела (за 30 дней)\n"
        "/check <code>&lt;N&gt;</code> — все дела за последние N дней\n"
        "/health — диагностика: прокси, куки, доступность kad.arbitr.ru\n"
        "/report — последний отчёт\n"
        "/help — эта справка",
        parse_mode="HTML"
    )


@router.message(Command("health"))
async def cmd_health(message: Message):
    await message.answer("🩺 Проверяю прокси, куки и доступность kad.arbitr.ru...")
    try:
        lines = await asyncio.to_thread(_run_health_checks)
    except Exception as e:
        logger.exception("Ошибка /health проверки")
        lines = [f"Не удалось выполнить проверку: {e}"]
    text = "🩺 <b>Состояние kad.arbitr.ru</b>\n\n" + "\n".join(
        f"• {html_value(line)}" for line in lines
    )
    await message.answer(text, parse_mode="HTML")


@router.message(Command("clients"))
async def cmd_clients(message: Message):
    user_id = message.from_user.id
    clients = await asyncio.to_thread(get_all_clients, user_id)
    if not clients:
        await message.answer("👥 Список клиентов пуст.\n\nДобавьте командой /add или загрузите через /load.")
        return

    text = f"👥 <b>Клиенты ({html_value(len(clients))})</b>\n\n"
    for c in clients:
        text += f"• {html_value(c['name'])} — ИНН <code>{html_value(c['inn'])}</code> (за {html_value(c['days_back'])} дн.)\n"

    await send_long_message(message, text)


@router.message(Command("load"))
async def cmd_load(message: Message):
    user_id = message.from_user.id
    await message.answer("📂 Загружаю клиентов из CSV...")
    # pandas.read_csv + пачка INSERT'ов: блокирующая работа, уводим в поток.
    result = await asyncio.to_thread(load_clients_from_csv, user_id)

    if "error" in result:
        await message.answer(f"❌ {html_value(result['error'])}", parse_mode="HTML")
        return

    text = (
        f"✅ <b>Загрузка завершена</b>\n\n"
        f"Добавлено: {html_value(result['added'])}\n"
        f"Пропущено (уже были): {html_value(result['skipped'])}\n"
        f"Всего в базе: {html_value(result['total_in_db'])}\n"
    )
    if result["errors"]:
        text += f"\n⚠️ Ошибки:\n" + "\n".join(html_value(error) for error in result["errors"])

    await message.answer(text, parse_mode="HTML")


@router.message(Command("add"))
async def cmd_add(message: Message, command: CommandObject):
    user_id = message.from_user.id
    raw = (command.args or "").strip()

    if not raw:
        await message.answer(
            "📝 <b>Формат:</b> <code>/add &lt;ИНН&gt; &lt;Название&gt;</code>\n"
            "Пример: <code>/add 7707083893 ООО «Ромашка»</code>",
            parse_mode="HTML"
        )
        return

    # Первое слово — ИНН, всё остальное — название (может содержать пробелы).
    parts = raw.split(maxsplit=1)
    inn = parts[0].strip()
    name = " ".join(parts[1].split()).strip() if len(parts) > 1 else ""

    if not is_valid_inn(inn):
        await message.answer(f"❌ Неверный ИНН: <code>{html_value(inn)}</code>", parse_mode="HTML")
        return

    # Обратная совместимость: /add <ИНН> без названия.
    if not name:
        name = f"Клиент (ИНН {inn})"

    # Период пользователем не задаётся: в БД пишем 30 дней по умолчанию,
    # а конкретный период задаётся при проверке (/check <N>).
    days_back = 30

    # Одиночный INSERT в локальный SQLite занимает микросекунды —
    # ради него не стоит прыгать в поток; тяжёлый I/O вынесен отдельно.
    if await asyncio.to_thread(add_client, user_id, inn, name, days_back):
        await message.answer(
            f"✅ Клиент добавлен: <b>{html_value(name)}</b> "
            f"(ИНН <code>{html_value(inn)}</code>, за {html_value(days_back)} дн.)",
            parse_mode="HTML"
        )
    else:
        await message.answer(f"ℹ️ Клиент с ИНН <code>{html_value(inn)}</code> уже есть.", parse_mode="HTML")


@router.message(Command("del"))
async def cmd_del(message: Message, command: CommandObject):
    user_id = message.from_user.id
    args = (command.args or "").split()
    if len(args) != 1:
        await message.answer("📝 <b>Формат:</b> <code>/del &lt;ИНН&gt;</code>", parse_mode="HTML")
        return

    inn = args[0].strip()
    client = await asyncio.to_thread(get_client_by_inn, user_id, inn)

    if not client:
        await message.answer(f"❌ Клиент с ИНН <code>{html_value(inn)}</code> не найден.", parse_mode="HTML")
        return

    # Атомарное удаление клиента и его дел в одной транзакции
    # (раньше было два отдельных DELETE — между ними мог быть сбой).
    cases_deleted = await asyncio.to_thread(delete_client_with_cases, user_id, inn)

    await message.answer(
        f"🗑 Удалён клиент <b>{html_value(client['name'])}</b> (ИНН <code>{html_value(inn)}</code>)\nУдалено дел: {html_value(cases_deleted)}",
        parse_mode="HTML"
    )


@router.message(Command("check"))
async def cmd_check(message: Message, command: CommandObject | None = None):
    user_id = message.from_user.id

    # /check — только новые дела; /check <N> — все дела за последние N дней.
    override_days_back = None
    raw = (command.args or "").strip() if command is not None else ""
    if raw:
        tokens = raw.split()
        if len(tokens) > 1 or not tokens[0].isdigit():
            await message.answer(
                "📝 <b>Формат:</b> <code>/check</code> — только новые дела,\n"
                "<code>/check &lt;N&gt;</code> — все дела за последние N дней "
                "(1–365).",
                parse_mode="HTML"
            )
            return
        override_days_back = int(tokens[0])
        if not 1 <= override_days_back <= 365:
            await message.answer("❌ Период должен быть от 1 до 365 дней.")
            return

    lock = _user_locks[user_id]
    busy = _user_busy[user_id]

    # Проверка блокировки (если уже идет проверка этого пользователя или
    # предыдущая ещё завершается в фоне после тайм-аута)
    if lock.locked() or busy.is_set():
        await message.answer("⏳ Проверка уже выполняется. Пожалуйста, подождите.")
        return

    # Захватываем per-user блокировку и запускаем проверку.
    # async with гарантирует release даже при исключении/отмене — дедлока нет.
    async with lock:
        if busy.is_set():
            # Пока ждали блокировку, её мог занять другой обработчик.
            await message.answer("⏳ Проверка уже выполняется. Пожалуйста, подождите.")
            return

        busy.set()
        if override_days_back is None:
            await message.answer("🔍 Запускаю проверку. Это может занять несколько минут...")
        else:
            await message.answer(
                f"🔍 Запускаю проверку за {html_value(override_days_back)} дн. "
                "Это может занять несколько минут..."
            )

        loop = asyncio.get_running_loop()
        try:
            results, errors = await asyncio.wait_for(
                loop.run_in_executor(_scrape_pool, _check_in_thread, user_id, override_days_back),
                timeout=CHECK_TIMEOUT_SECONDS,
            )
        except asyncio.TimeoutError:
            # Поток с Playwright может продолжать работу, поэтому busy
            # остаётся выставленным до его фактического завершения.
            logger.warning(
                "⏱ Проверка не уложилась в %s с и была прервана.", CHECK_TIMEOUT_SECONDS
            )
            await message.answer(
                "⏰ Проверка прервана из-за тайм-аута "
                f"({html_value(CHECK_TIMEOUT_SECONDS)} сек.). "
                "Часть клиентов могла остаться непроверенной — попробуйте позже.",
                parse_mode="HTML",
            )
            return
        except Exception as e:
            # Поток мог вообще не запуститься — снимаем флаг, чтобы /check
            # не оказался заблокированным навсегда.
            busy.clear()
            logger.exception("Критическая ошибка при запуске проверки")
            await message.answer(f"❌ Критическая ошибка при запуске: {html_value(e)}", parse_mode="HTML")
            return

        # Отмечаем время последней проверки для догоняющего запуска в main.py.
        try:
            await asyncio.to_thread(set_last_check_time)
        except Exception:
            logger.exception("Не удалось сохранить last_check_time")

        # Если во время проверки были ошибки, выводим их (экранируем HTML).
        if errors:
            error_text = "⚠️ Во время проверки возникли ошибки:\n" + "\n".join(html_value(e) for e in errors)
            await send_long_message(message, error_text)

        if not results:
            if not errors:
                if override_days_back is None:
                    await message.answer("✅ Проверка завершена. Новых дел не найдено.")
                else:
                    await message.answer(
                        "✅ Проверка завершена. Дел за "
                        f"{html_value(override_days_back)} дн. не найдено."
                    )
            return

        # Формируем отчет: в режиме /check <N> в нём все дела за период.
        if override_days_back is None:
            text = format_new_cases_report(results)
        else:
            text = format_new_cases_report(
                results,
                f"🔔 <b>Все дела за {html_value(override_days_back)} дн.</b>",
            )

        await send_long_message(message, text)


def format_new_cases_report(results: dict, title: str | None = None) -> str:
    """Форматирует отчёт о новых делах (общий для /check и планировщика).

    Включает AI-резюме дела; если ai_summary is None (GigaChat был
    недоступен, в БД сохранён NULL) — показывает «Резюме недоступно».

    title: заголовок отчёта; для /check <N> передаётся «Все дела за N дн.».
    """
    total_new = sum(len(cases) for cases in results.values())
    if title is None:
        title = "🔔 <b>Новые дела за проверку</b>"
    text = f"{title} (всего: {html_value(total_new)})\n\n"

    for client_name, cases in results.items():
        text += f"👤 <b>{html_value(client_name)}</b>\n"
        for case in cases:
            text += (
                f"  • Дело № {html_value(case['case_number'])}\n"
                f"    Суд: {html_value(case['court'])}\n"
                f"    Истец: {html_value(case['plaintiff'])}\n"
                f"    Ответчик: {html_value(case['defendant'])}\n"
                f"    Поступило: {html_value(case['receipt_date'])}\n"
            )
            claim_amount = case.get("claim_amount")
            if claim_amount:
                text += f"    💰 Цена иска: {html_value(claim_amount)}\n"
            ai_summary = case.get("ai_summary")
            if ai_summary is not None:
                text += f"    🤖 <b>Резюме ИИ:</b> {html_value(ai_summary)}\n"
            else:
                text += "    🤖 <b>Резюме ИИ:</b> Резюме недоступно\n"
            text += f"    🔗 {html_value(case['url'])}\n\n"

    return text


async def _send_report_to_user(bot: Bot, user_id: int, text: str) -> None:
    """Отправляет отчёт пользователю через bot.send_message.

    Длинный текст разбивается через split_report; при ошибке разметки
    повторяет отправку без parse_mode (как send_long_message).
    Если пользователь заблокировал бота (TelegramForbiddenError) —
    молча пропускаем его, без ретраев и без падения планировщика.
    """
    parts = split_report(text)
    total = len(parts)

    for i, part in enumerate(parts, start=1):
        if total > 1:
            header = f"📄 <b>Часть {html_value(i)}/{html_value(total)}</b>\n\n"
        else:
            header = ""

        try:
            await bot.send_message(user_id, header + part, parse_mode="HTML")
        except TelegramForbiddenError:
            logger.info(
                "🚫 Пользователь %s заблокировал бота — отчёт пропущен.", user_id
            )
            return
        except TelegramNetworkError:
            raise
        except Exception as e:
            logger.warning(
                "⚠️ Не удалось отправить сообщение с HTML (%s). "
                "Повторяю без parse_mode.", e,
            )
            try:
                await bot.send_message(user_id, header + part, parse_mode=None)
            except TelegramForbiddenError:
                logger.info(
                    "🚫 Пользователь %s заблокировал бота — отчёт пропущен.", user_id
                )
                return

        if i < total:
            await asyncio.sleep(0.5)


async def scheduled_check(bot: Bot) -> None:
    """Еженедельная проверка всех пользователей по расписанию (APScheduler).

    Логика коллизий та же, что и в /check, но per-user: _user_locks[user_id]
    не даёт запустить две проверки одного пользователя параллельно, а
    _user_busy[user_id] удерживается потоком-исполнителем до его
    завершения даже после тайм-аута ожидания. Отправка сообщений
    происходит ВНЕ блокировки: отчёты собираются в список внутри
    `async with lock:`, а отправляются после выхода из него, чтобы
    медленная сеть Telegram не держала лок и не блокировала /check.
    """
    user_ids = await asyncio.to_thread(get_all_user_ids)
    if not user_ids:
        logger.info("📅 Планировщик: нет пользователей с клиентами — проверка пропущена.")
        return

    # Сколько проверок реально завершилось: если все пользователи были
    # заняты (идёт /check) и ни одной проверки не было, last_check_time
    # не обновляем, иначе догоняющий запуск отложится ещё на интервал.
    checks_completed = 0

    for user_id in user_ids:
        lock = _user_locks[user_id]
        busy = _user_busy[user_id]

        # Проверка блокировки (идёт ручной /check этого пользователя или
        # предыдущая проверка ещё завершается в фоне после тайм-аута)
        if lock.locked() or busy.is_set():
            logger.info(
                "📅 Планировщик: проверка уже выполняется, user_id=%s пропущен.",
                user_id,
            )
            continue

        reports: list[str] = []
        completed = False
        async with lock:
            if busy.is_set():
                # Пока ждали блокировку, её мог занять другой обработчик.
                continue

            busy.set()
            logger.info("📅 Планировщик: запускаю проверку для user_id=%s", user_id)

            loop = asyncio.get_running_loop()
            try:
                results, errors = await asyncio.wait_for(
                    loop.run_in_executor(_scrape_pool, _check_in_thread, user_id),
                    timeout=CHECK_TIMEOUT_SECONDS,
                )
            except asyncio.TimeoutError:
                # Поток с Playwright продолжает работу — busy остаётся
                # выставленным до его завершения.
                logger.warning(
                    "⏱ Планировщик: проверка user_id=%s не уложилась в %s с.",
                    user_id, CHECK_TIMEOUT_SECONDS,
                )
                continue
            except Exception:
                busy.clear()
                logger.exception(
                    "❌ Планировщик: ошибка проверки для user_id=%s", user_id
                )
                continue

            completed = True

            # Собираем отчёты внутри блокировки, отправляем — снаружи.
            if errors:
                error_text = (
                    "⚠️ Во время проверки возникли ошибки:\n"
                    + "\n".join(html_value(e) for e in errors)
                )
                reports.append(error_text)

            if not results:
                if not errors:
                    reports.append("✅ Проверка завершена. Новых дел не найдено.")
            else:
                reports.append(format_new_cases_report(results))

        if completed:
            checks_completed += 1

        # Вне блокировки: отправка не держит per-user лок.
        # Сбой отправки одному пользователю не должен прерывать
        # проверку и отправку отчётов остальным.
        for report_text in reports:
            try:
                await _send_report_to_user(bot, user_id, report_text)
            except TelegramForbiddenError:
                logger.info(
                    "🚫 Планировщик: пользователь %s заблокировал бота — пропущен.",
                    user_id,
                )
                break
            except Exception:
                logger.exception(
                    "❌ Планировщик: не удалось отправить отчёт user_id=%s", user_id
                )

    # Отмечаем время последней проверки для догоняющего запуска в main.py.
    # Если ни одна проверка не завершилась (все были заняты), не трогаем
    # last_check_time — иначе догоняющий запуск отложится на интервал.
    if not checks_completed:
        logger.info("📅 Планировщик: ни одна проверка не выполнена — last_check_time не обновляю.")
        return

    try:
        await asyncio.to_thread(set_last_check_time)
    except Exception:
        logger.exception("Не удалось сохранить last_check_time")


@router.message(Command("report"))
async def cmd_report(message: Message):
    user_id = message.from_user.id
    # SQLite-запросы синхронные: выносим их из event loop.
    clients = await asyncio.to_thread(get_all_clients, user_id)
    
    if not clients:
        await message.answer("👥 Список клиентов пуст. Сначала добавьте их через /add или /load.")
        return

    text = "📊 <b>Ваш текущий отчёт по делам из базы</b>\n\n"
    has_cases = False

    for client in clients:
        cases = await asyncio.to_thread(get_cases_by_client, user_id, client["inn"])
        
        if cases:
            has_cases = True
            text += f"👤 <b>{html_value(client['name'])}</b> (ИНН <code>{html_value(client['inn'])}</code>)\n"
            for case in cases:
                text += (
                    f"  • Дело № {html_value(case['case_number'])}\n"
                    f"    Суд: {html_value(case['court'])}\n"
                    f"    Поступило: {html_value(case['receipt_date'])}\n"
                )
                ai_summary = case.get("ai_summary")
                if ai_summary is not None:
                    text += f"    🤖 <b>Резюме ИИ:</b> {html_value(ai_summary)}\n"
                else:
                    text += "    🤖 <b>Резюме ИИ:</b> Резюме недоступно\n"
                text += f"    🔗 {html_value(case['url'])}\n\n"

    if not has_cases:
        await message.answer("В базе пока нет сохранённых дел. Запустите /check, чтобы найти их.")
        return

    await send_long_message(message, text)
