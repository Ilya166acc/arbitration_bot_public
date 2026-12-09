import os
from dotenv import load_dotenv
from gigachat import GigaChat

# Загружаем ключ из .env
load_dotenv()
credentials = os.getenv("GIGACHAT_CREDENTIALS")

print("🔑 Ключ авторизации найден, пробую подключиться...")

try:
    # Инициализируем клиент. Проверка SSL — по GIGACHAT_CA_BUNDLE, если задан
    # (сертификаты Минцифры), иначе стандартная (True).
    giga = GigaChat(credentials=credentials, verify_ssl_certs=os.getenv("GIGACHAT_CA_BUNDLE", True))

    # Отправляем простой тестовый запрос
    response = giga.chat("Скажи 'Привет, мир!' и больше ничего.")
    
    print("✅ Успех! Ответ от GigaChat:")
    print(response.choices[0].message.content)

except Exception as e:
    print(f"❌ Ошибка подключения: {e}")