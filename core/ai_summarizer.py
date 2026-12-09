"""AI-резюме судебных дел на основе GigaChat."""
import logging
import os
import threading

from gigachat import GigaChat

logger = logging.getLogger(__name__)

# Строка-заглушка сохранена для обратной совместимости импортов, но больше
# не возвращается: при недоступности GigaChat get_ai_summary возвращает None,
# а в БД пишется NULL (ai_summary), чтобы резюме можно было перегенерировать
# позже, а UI показывал «Резюме недоступно».
AI_SUMMARY_FALLBACK = "Резюме временно недоступно."

# Синглтон клиента GigaChat: создание клиента на каждое дело дорого
# (авторизация/токены) и упирается в rate-limit. Один клиент на процесс.
_gigachat_client: GigaChat | None = None
_gigachat_client_lock = threading.Lock()


def _get_gigachat_client() -> GigaChat:
    """Возвращает единственный клиент GigaChat (ленивая инициализация).

    verify_ssl_certs читается из окружения: если задан GIGACHAT_CA_BUNDLE
    (путь к CA-бандлу, например сертификаты Минцифры), проверяем SSL по нему,
    иначе — стандартная проверка (True). Никогда не отключаем проверку
    молча (раньше было verify_ssl_certs=False).
    """
    global _gigachat_client
    if _gigachat_client is None:
        with _gigachat_client_lock:
            if _gigachat_client is None:
                _gigachat_client = GigaChat(
                    credentials=os.getenv("GIGACHAT_CREDENTIALS"),
                    verify_ssl_certs=os.getenv("GIGACHAT_CA_BUNDLE", True),
                )
    return _gigachat_client


def get_ai_summary(court, plaintiff, defendant, receipt_date) -> str | None:
    """Возвращает краткое резюме судебного дела от GigaChat или None.

    При любой ошибке (тайм-аут, 429 rate-limit, недоступность сервиса,
    неверные credentials, пустой ответ) возвращает None, а не строку-заглушку:
    вызывающий код сохранит NULL в ai_summary, и резюме можно будет
    перегенерировать позже. Исключения наружу не пробрасываются.
    """
    try:
        giga = _get_gigachat_client()
        prompt = (
            "Ты — юридический ассистент. Составь краткое резюме (1-2 предложения) "
            f"по судебному делу. Истец: {plaintiff}, Ответчик: {defendant}, "
            f"Суд: {court}, Дата: {receipt_date}. Верни только текст резюме, "
            "без выдумывания фактов."
        )
        response = giga.chat(prompt)
        text = (response.choices[0].message.content or "").strip()
        return text or None
    except Exception as e:
        # 429 (rate limit) и любые другие сбои: не падаем, не пишем мусор
        # в БД — возвращаем None для повторной попытки позже.
        logger.warning("⚠️ GigaChat недоступен, ai_summary=None: %s", e)
        return None
