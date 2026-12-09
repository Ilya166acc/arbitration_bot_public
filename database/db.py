"""
Функции для работы с базой данных.
Все операции привязаны к user_id (Telegram ID пользователя).

Устойчивость к гонкам: все операции обёрнуты в _retry — при
"database is locked" (SQLite busy) повторяем с экспоненциальным
бэкоффом, а не падаем. Каждое соединение дополнительно получает
PRAGMA busy_timeout=30000 и WAL.
"""
import functools
import logging
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from typing import List, Dict, Optional
from zoneinfo import ZoneInfo

from config import DATABASE_PATH

logger = logging.getLogger(__name__)

# Сколько раз повторяем операцию при "database is locked" и базовая пауза.
_RETRY_ATTEMPTS = 5
_RETRY_BASE_DELAY_SECONDS = 0.1


def _connect():
    # timeout: не ждать блокировку файла дольше 30 секунд
    conn = sqlite3.connect(DATABASE_PATH, timeout=30)
    # busy_timeout на уровне соединения: SQLite сам ждёт блокировку,
    # _retry — второй рубеж для случаев, когда busy_timeout не хватило.
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def _is_locked_error(exc: BaseException) -> bool:
    return isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower()


def _retry(func):
    """Декоратор: повторяет функцию при SQLite "database is locked".

    Экспоненциальный бэкофф: 0.1, 0.2, 0.4, 0.8, ... секунд.
    Повторяются только OperationalError с "locked" в тексте; остальные
    исключения (IntegrityError и т.д.) пробрасываются сразу.
    """
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        delay = _RETRY_BASE_DELAY_SECONDS
        last_exc: Exception | None = None
        for attempt in range(1, _RETRY_ATTEMPTS + 1):
            try:
                return func(*args, **kwargs)
            except sqlite3.OperationalError as exc:
                if not _is_locked_error(exc):
                    raise
                last_exc = exc
                if attempt == _RETRY_ATTEMPTS:
                    break
                logger.warning(
                    "🔒 SQLite locked в %s (попытка %d/%d), повтор через %.1f с: %s",
                    func.__name__, attempt, _RETRY_ATTEMPTS, delay, exc,
                )
                time.sleep(delay)
                delay *= 2
        assert last_exc is not None
        raise last_exc

    return wrapper


# ============ МЕТАДАННЫЕ (meta key/value) ============

@_retry
def get_meta(key: str) -> Optional[str]:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute("SELECT value FROM meta WHERE key = ?", (key,))
        row = cur.fetchone()
    return row[0] if row else None


@_retry
def set_meta(key: str, value: str) -> None:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )
        conn.commit()


def get_last_check_time() -> Optional[datetime]:
    """Возвращает время последней проверки (aware, Europe/Moscow) или None."""
    raw = get_meta("last_check_time")
    if not raw:
        return None
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        logger.warning("⚠️ Некорректный last_check_time в meta: %r", raw)
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=ZoneInfo("Europe/Moscow"))
    return parsed


def set_last_check_time(when: datetime | None = None) -> None:
    """Сохраняет время проверки в meta (по умолчанию — сейчас, Europe/Moscow)."""
    if when is None:
        when = datetime.now(ZoneInfo("Europe/Moscow"))
    elif when.tzinfo is None:
        when = when.replace(tzinfo=ZoneInfo("Europe/Moscow"))
    set_meta("last_check_time", when.isoformat())


# ============ РАБОТА С КЛИЕНТАМИ ============

@_retry
def add_client(user_id: int, inn: str, name: str, days_back: int = 30) -> bool:
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute(
            "INSERT INTO clients (user_id, inn, name, days_back) VALUES (?, ?, ?, ?)",
            (user_id, inn.strip(), name.strip(), days_back)
        )
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


@_retry
def get_all_clients(user_id: int) -> List[Dict]:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT id, inn, name, days_back, added_at FROM clients WHERE user_id = ? ORDER BY name",
            (user_id,)
        )
        rows = cur.fetchall()
    return [
        {"id": r[0], "inn": r[1], "name": r[2], "days_back": r[3], "added_at": r[4]}
        for r in rows
    ]


@_retry
def get_all_user_ids() -> list[int]:
    """Возвращает список уникальных user_id из таблицы clients.

    Нужно планировщику (APScheduler) для еженедельной проверки
    всех пользователей, у которых есть клиенты.
    """
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute("SELECT DISTINCT user_id FROM clients")
        rows = cur.fetchall()
    return [int(r[0]) for r in rows]


@_retry
def get_client_by_inn(user_id: int, inn: str) -> Optional[Dict]:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT id, inn, name, days_back FROM clients WHERE user_id = ? AND inn = ?",
            (user_id, inn)
        )
        row = cur.fetchone()
    if row:
        return {"id": row[0], "inn": row[1], "name": row[2], "days_back": row[3]}
    return None


@_retry
def delete_client(user_id: int, inn: str) -> bool:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute("DELETE FROM clients WHERE user_id = ? AND inn = ?", (user_id, inn))
        conn.commit()
        deleted = cur.rowcount > 0
    return deleted


@_retry
def delete_client_cases(user_id: int, inn: str) -> int:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute("DELETE FROM cases WHERE user_id = ? AND client_inn = ?", (user_id, inn))
        conn.commit()
        deleted = cur.rowcount
    return deleted


@_retry
def delete_client_with_cases(user_id: int, inn: str) -> int:
    """Атомарно удаляет клиента и все его дела в одной транзакции.

    Раньше handlers делал два отдельных DELETE (cases, затем clients):
    между ними процесс мог упасть/быть убит, оставив клиента без дел
    или дела без клиента. Здесь — один коннект, одна транзакция:
    либо удалено всё, либо ничего (rollback при ошибке).

    Возвращает число удалённых дел.
    """
    conn = _connect()
    try:
        cur = conn.cursor()
        # Явная транзакция: оба DELETE коммитятся вместе.
        cur.execute("BEGIN")
        cur.execute(
            "DELETE FROM cases WHERE user_id = ? AND client_inn = ?",
            (user_id, inn),
        )
        cases_deleted = cur.rowcount
        cur.execute(
            "DELETE FROM clients WHERE user_id = ? AND inn = ?",
            (user_id, inn),
        )
        conn.commit()
        return cases_deleted
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


# ============ РАБОТА С ДЕЛАМИ ============

@_retry
def add_case(user_id: int, case_data: Dict) -> bool:
    conn = _connect()
    cursor = conn.cursor()
    try:
        cursor.execute("""
            INSERT INTO cases 
            (user_id, case_number, client_inn, court, plaintiff, defendant, 
             claim_amount, receipt_date, url, ai_summary)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            user_id,
            case_data.get("case_number"),
            case_data.get("client_inn"),
            case_data.get("court"),
            case_data.get("plaintiff"),
            case_data.get("defendant"),
            case_data.get("claim_amount"),
            case_data.get("receipt_date"),
            case_data.get("url"),
            # None -> NULL: резюме не сгенерировалось (GigaChat недоступен),
            # запись можно будет перегенерировать позже.
            case_data.get("ai_summary"),
        ))
        conn.commit()
        return True
    except sqlite3.IntegrityError:
        return False
    finally:
        conn.close()


@_retry
def case_exists(user_id: int, case_number: str) -> bool:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute(
            "SELECT 1 FROM cases WHERE user_id = ? AND case_number = ?",
            (user_id, case_number)
        )
        exists = cur.fetchone() is not None
    return exists


@_retry
def get_cases_by_client(user_id: int, inn: str) -> List[Dict]:
    with closing(_connect()) as conn, closing(conn.cursor()) as cur:
        cur.execute("""
            SELECT case_number, court, plaintiff, defendant, claim_amount, 
                   receipt_date, url, ai_summary, found_at
            FROM cases WHERE user_id = ? AND client_inn = ? ORDER BY found_at DESC
        """, (user_id, inn))
        rows = cur.fetchall()
    return [
        {
            "case_number": r[0], "court": r[1], "plaintiff": r[2],
            "defendant": r[3], "claim_amount": r[4], "receipt_date": r[5],
            "url": r[6], "ai_summary": r[7], "found_at": r[8]
        }
        for r in rows
    ]
