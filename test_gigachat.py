import os
from dotenv import load_dotenv
from gigachat import GigaChat

# Загружаем ключ из .env
load_dotenv()
credentials = os.getenv("GIGACHAT_CREDENTIALS")
ca_bundle = (os.getenv("GIGACHAT_CA_BUNDLE") or "").strip() or None

print("🔑 Ключ авторизации найден, пробую подключиться...")

try:
    # Проверка SSL — по CA-бандлу из GIGACHAT_CA_BUNDLE (сертификаты
    # Минцифры), путь передаётся явно в ca_bundle_file. В verify_ssl_certs
    # уходит только bool. См. core/ai_summarizer.py.
    if ca_bundle and os.path.isfile(ca_bundle):
        print(f"🔐 SSL проверяется по CA-бандлу: {ca_bundle}")
        giga = GigaChat(
            credentials=credentials,
            ca_bundle_file=ca_bundle,
            verify_ssl_certs=True,
        )
    else:
        print(f"⚠️ CA-бандл не найден ({ca_bundle or 'GIGACHAT_CA_BUNDLE не задан'}) — "
              "проверка SSL отключена (verify_ssl_certs=False).")
        giga = GigaChat(credentials=credentials, verify_ssl_certs=False)

    # Отправляем простой тестовый запрос
    response = giga.chat("Скажи 'Привет, мир!' и больше ничего.")

    print("✅ Успех! Ответ от GigaChat:")
    print(response.choices[0].message.content)

except Exception as e:
    print(f"❌ Ошибка подключения: {e}")
