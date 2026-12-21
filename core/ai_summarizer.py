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

    GigaChat SDK проверяет SSL по certifi/requests, а не по системному
    хранилищу контейнера. Поэтому CA-бандл (сертификаты Минцифры) нужно
    передавать явно в ca_bundle_file — путь берётся из GIGACHAT_CA_BUNDLE
    (на Bothost это /usr/local/share/ca-certificates/russian_trusted_root_ca.crt).

    verify_ssl_certs получает только bool: строка-путь в этот аргумент больше
    не передаётся (раньше путь молча трактовался как «истина»). Если бандл не
    задан или файла нет — пишем WARNING и работаем с verify_ssl_certs=False,
    иначе GigaChat был бы недоступен на Bothost.
    """
    global _gigachat_client
    if _gigachat_client is None:
        with _gigachat_client_lock:
            if _gigachat_client is None:
                credentials = os.getenv("GIGACHAT_CREDENTIALS")
                # Dockerfile ставит KAD_CA_BUNDLE, но не GIGACHAT_CA_BUNDLE;
                # GigaChat ходит на тот же Минцифры-хост — используем
                # KAD_CA_BUNDLE как fallback-путь к тому же сертификату.
                ca_bundle = (os.getenv("GIGACHAT_CA_BUNDLE") or "").strip() or (os.getenv("KAD_CA_BUNDLE") or "").strip() or None

                if ca_bundle and os.path.isfile(ca_bundle):
                    logger.info(
                        "🔐 GigaChat: SSL проверяется по CA-бандлу %s", ca_bundle
                    )
                    _gigachat_client = GigaChat(
                        credentials=credentials,
                        ca_bundle_file=ca_bundle,
                        verify_ssl_certs=True,
                    )
                else:
                    logger.warning(
                        "⚠️ GigaChat: CA-бандл не найден (%s) — проверка SSL "
                        "отключена (verify_ssl_certs=False). Задайте "
                        "GIGACHAT_CA_BUNDLE (или KAD_CA_BUNDLE) с путём к "
                        "сертификату Минцифры.",
                        ca_bundle or "GIGACHAT_CA_BUNDLE не задан",
                    )
                    _gigachat_client = GigaChat(
                        credentials=credentials,
                        verify_ssl_certs=False,
                    )
    return _gigachat_client


def get_ai_summary(court, plaintiff, defendant, receipt_date,
                   claim_amount: str | float | None = None) -> str | None:
    """Возвращает краткое резюме судебного дела от GigaChat или None.

    claim_amount (цена иска, строка или число из карточки дела)
    добавляется в промпт только если известна; если не известна —
    строка «Цена иска: ...» в промпт не попадает, а модели прямо
    запрещено писать «неизвестна». Дата передаётся как «Дата
    поступления заявления», а не просто «Дата», чтобы модель не
    называла её датой судебного заседания.

    При любой ошибке (тайм-аут, 429 rate-limit, недоступность сервиса,
    неверные credentials, пустой ответ) возвращает None, а не строку-заглушку:
    вызывающий код сохранит NULL в ai_summary, и резюме можно будет
    перегенерировать позже. Исключения наружу не пробрасываются.
    """
    try:
        giga = _get_gigachat_client()
        claim_part = ""
        claim_instruction = ""
        if claim_amount is not None and str(claim_amount).strip():
            claim_part = f", Цена иска: {str(claim_amount).strip()}"
            claim_instruction = " Обязательно укажи цену иска, если она известна."
        prompt = (
            f"Составь краткое резюме (1-2 предложения). Истец: {plaintiff}, "
            f"Ответчик: {defendant}, Суд: {court}, "
            f"Дата поступления заявления: {receipt_date}"
            f"{claim_part}.{claim_instruction} "
            "Не называй дату поступления датой судебного заседания. "
            "Если дата заседания не указана — не упоминай её. "
            "Если цена иска не указана — не пиши «неизвестна», просто не упоминай сумму. "
            "Верни только текст резюме, без лишних слов."
        )
        # Полный промпт на DEBUG: по нему видно, как названа дата и
        # передана ли цена иска (раньше «Дата: …» читалась моделью
        # как дата заседания).
        logger.debug("GigaChat prompt: %s", prompt)
        response = giga.chat(prompt)
        text = (response.choices[0].message.content or "").strip()
        return text or None
    except Exception as e:
        # 429 (rate limit) и любые другие сбои: не падаем, не пишем мусор
        # в БД — возвращаем None для повторной попытки позже.
        logger.warning("⚠️ GigaChat недоступен, ai_summary=None: %s", e)
        return None
