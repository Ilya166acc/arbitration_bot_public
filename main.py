import asyncio
import logging
import os
import subprocess
from datetime import datetime, timedelta
from typing import Any, Awaitable, Callable
from zoneinfo import ZoneInfo

from aiogram import BaseMiddleware, Bot, Dispatcher
from aiogram.enums import ParseMode
from aiogram.client.default import DefaultBotProperties
from aiogram.exceptions import TelegramNetworkError
from aiogram.types import ErrorEvent, TelegramObject
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from config import (
    ALLOWED_USER_IDS,
    BOT_TOKEN,
    CHECK_DAY_OF_WEEK,
    CHECK_HOUR,
    CHECK_INTERVAL_DAYS,
    CHECK_MINUTE,
    LOG_LEVEL,
    PROXY_URL,
)
from bot.handlers import router, scheduled_check
from core.proxy import ProxyConfigError, parse_proxy_url
from database.db import get_last_check_time
from database.models import create_tables  # <-- ИМПОРТ

logging.basicConfig(
    level=LOG_LEVEL,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger(__name__)

# Все расписания — по московскому времени, явно, а не «как повезёт»
# с локальным TZ сервера.
TZ = ZoneInfo("Europe/Moscow")


def ensure_playwright_browser():
    """Проверяет наличие Chromium и скачивает при необходимости."""
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser_path = p.chromium.executable_path
            if not os.path.exists(browser_path):
                logger.info("⏳ Chromium не найден. Скачиваю...")
                subprocess.run(
                    ["playwright", "install", "chromium"],
                    check=True,
                    timeout=900,  # установка не должна вешать запуск бота
                )
                logger.info("✅ Chromium установлен!")
    except Exception as e:
        logger.warning(f"⚠️ Ошибка проверки Playwright: {e}")


def validate_proxy_config() -> None:
    """Проверяет PROXY_URL на старте.

    Если прокси задан, но некорректен, parse_proxy_url бросает
    ProxyConfigError — бот не стартует (молча ходить напрямую с IP
    сервера вместо настроенного прокси нельзя). Исключение:
    ALLOW_DIRECT_CONNECTION=1 — тогда parse_proxy_url сам вернёт None
    с предупреждением, и старт продолжается.
    """
    try:
        parse_proxy_url(PROXY_URL)
    except ProxyConfigError as e:
        logger.error("❌ Некорректный PROXY_URL, бот не запускается: %s", e)
        raise SystemExit(1) from e


class AccessMiddleware(BaseMiddleware):
    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = data.get("event_from_user")
        user_id = user.id if user else None
        if not ALLOWED_USER_IDS or user_id not in ALLOWED_USER_IDS:
            logger.warning(f"Denied access for user_id={user_id}")
            return
        return await handler(event, data)


async def on_error(event: ErrorEvent) -> bool:
    """Глобальный обработчик ошибок aiogram.

    Сетевые сбои api.telegram.org (SSL reset, тайм-ауты) не должны
    останавливать polling: логируем и считаем обновление обработанным.
    Остальные ошибки оставляем стандартной обработке aiogram.
    """
    if isinstance(event.exception, TelegramNetworkError):
        logger.error(
            "🌐 Сетевая ошибка Telegram, polling продолжается: %s",
            event.exception,
        )
        return True
    return False


async def main():
    if not BOT_TOKEN:
        logger.error("❌ BOT_TOKEN не найден!")
        return

    # 0. Прокси: битая конфигурация = отказ в старте (см. validate_proxy_config).
    validate_proxy_config()

    # 1. Создаем/проверяем таблицы БД
    create_tables()
    logger.info("✅ База данных инициализирована")

    # 2. Запускаем бота
    logger.info("🚀 Запускаю бота...")
    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
    dp = Dispatcher()
    dp.errors.register(on_error)
    dp.update.outer_middleware(AccessMiddleware())
    dp.include_router(router)

    # 3. Еженедельный планировщик проверок (APScheduler, время московское)
    scheduler = AsyncIOScheduler(timezone=TZ)
    scheduler.add_job(
        scheduled_check,
        CronTrigger(
            day_of_week=CHECK_DAY_OF_WEEK,
            hour=CHECK_HOUR,
            minute=CHECK_MINUTE,
            timezone=TZ,
        ),
        args=(bot,),
        id="scheduled_check",
        replace_existing=True,
        # Если бот был остановлен/перезапущен в течение 6 часов после
        # планового времени, проверка всё равно выполнится (misfire),
        # а не будет молча пропущена до следующей недели.
        misfire_grace_time=6 * 3600,
    )
    scheduler.start()
    logger.info(
        "📅 Планировщик запущен: проверка по расписанию %s %s:%02d (Europe/Moscow)",
        CHECK_DAY_OF_WEEK, CHECK_HOUR, CHECK_MINUTE,
    )

    # 4. Догоняющая проверка: если последняя была давно (бот долго стоял,
    # БД свежая, last_check_time отсутствует) — запускаем сейчас, не дожидаясь
    # следующего срабатывания cron.
    try:
        last_check = await asyncio.to_thread(get_last_check_time)
    except Exception:
        logger.exception("Не удалось прочитать last_check_time из meta")
        last_check = None

    now = datetime.now(TZ)
    if last_check is None:
        logger.info("📅 Догоняющая проверка: last_check_time отсутствует — запускаю.")
        asyncio.create_task(scheduled_check(bot))
    elif now - last_check > timedelta(days=CHECK_INTERVAL_DAYS):
        logger.info(
            "📅 Догоняющая проверка: последняя была %s (старше %d дн.) — запускаю.",
            last_check.isoformat(), CHECK_INTERVAL_DAYS,
        )
        asyncio.create_task(scheduled_check(bot))
    else:
        logger.info(
            "📅 Последняя проверка: %s — догоняющая не требуется.",
            last_check.isoformat(),
        )

    await dp.start_polling(bot)


if __name__ == "__main__":
    ensure_playwright_browser()
    try:
        asyncio.run(main())
    except (KeyboardInterrupt, SystemExit):
        logger.info("🛑 Бот остановлен.")
