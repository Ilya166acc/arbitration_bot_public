"""AI-резюме судебных дел на основе GigaChat."""
import logging
import os

from gigachat import GigaChat

logger = logging.getLogger(__name__)

# Строка-заглушка, если GigaChat недоступен (тайм-аут, ошибка сети,
# неверный ключ и т.п.) — проверка дел не должна падать из-за ИИ.
AI_SUMMARY_FALLBACK = "Резюме временно недоступно."


def get_ai_summary(court, plaintiff, defendant, receipt_date) -> str:
    """Возвращает краткое резюме судебного дела от GigaChat.

    При любой ошибке (тайм-аут, недоступность сервиса, неверные
    credentials) возвращает строку-заглушку, а не исключение.
    """
    try:
        # verify_ssl_certs=False: для локальной разработки могут
        # потребоваться сертификаты Минцифры.
        giga = GigaChat(
            credentials=os.getenv("GIGACHAT_CREDENTIALS"),
            verify_ssl_certs=False,
        )
        prompt = (
            "Ты — юридический ассистент. Составь краткое резюме (1-2 предложения) "
            f"по судебному делу. Истец: {plaintiff}, Ответчик: {defendant}, "
            f"Суд: {court}, Дата: {receipt_date}. Верни только текст резюме, "
            "без выдумывания фактов."
        )
        response = giga.chat(prompt)
        text = (response.choices[0].message.content or "").strip()
        return text or AI_SUMMARY_FALLBACK
    except Exception as e:
        logger.warning("⚠️ GigaChat недоступен, ставлю заглушку: %s", e)
        return AI_SUMMARY_FALLBACK
