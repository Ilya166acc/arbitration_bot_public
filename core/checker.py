import logging
import os
import random
import sqlite3
import time
from typing import List, Dict

from database.db import get_all_clients, case_exists, add_case
from core.parser import fetch_cases_by_inn, CookieExpiredError
from core.ai_summarizer import get_ai_summary

logger = logging.getLogger(__name__)

# Предохранитель от «бесконечной» проверки: даже если в базе оказались
# тысячи клиентов, один запуск не должен идти часами.
# Значение по умолчанию берётся из окружения (как в bot/handlers.py),
# но вызывающий код передаёт CHECK_TIMEOUT_SECONDS явно.
DEFAULT_CHECK_TIMEOUT_SECONDS = int(os.getenv("CHECK_TIMEOUT_SECONDS", "450"))


def check_all_clients(
    user_id: int,
    max_clients: int = 20,
    timeout_seconds: float | None = None,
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
    """
    if timeout_seconds is None:
        timeout_seconds = DEFAULT_CHECK_TIMEOUT_SECONDS
    deadline = time.monotonic() + timeout_seconds

    clients = get_all_clients(user_id)
    result = {}
    errors = []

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

        new_cases = []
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
                # Если дело уже есть в базе — пропускаем
                if case_exists(user_id, case_number):
                    continue

                # Собираем данные дела
                case_data = {
                    "case_number": case_number,
                    "client_inn": inn,
                    "court": case.get("court") or "—",
                    "plaintiff": ", ".join(case.get("plaintiffs") or []),
                    "defendant": ", ".join(case.get("respondents") or []),
                    "claim_amount": None,
                    "receipt_date": case.get("date") or "—",
                    "url": case.get("caseUrl"),
                    "ai_summary": None,
                }

                # AI-резюме нового дела (GigaChat). При недоступности
                # сервиса get_ai_summary вернёт None, а не исключение —
                # в БД сохранится NULL, резюме можно перегенерировать позже.
                ai_summary = get_ai_summary(
                    case_data["court"],
                    case_data["plaintiff"],
                    case_data["defendant"],
                    case_data["receipt_date"],
                )
                case_data["ai_summary"] = ai_summary

                # Сохраняем в базу и добавляем в список
                if add_case(user_id, case_data):
                    new_cases.append(case_data)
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

        if new_cases:
            # setdefault: у двух клиентов может совпадать название,
            # раньше вторая запись затирала результаты первой.
            result.setdefault(name, []).extend(new_cases)

    return result, errors
