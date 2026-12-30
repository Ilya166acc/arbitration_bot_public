import os
from dotenv import load_dotenv

# Загружаем переменные из .env
load_dotenv()

# === Секреты ===
BOT_TOKEN = os.getenv("BOT_TOKEN")
GIGACHAT_CREDENTIALS = os.getenv("GIGACHAT_CREDENTIALS")
# Прокси для kad.arbitr.ru (RuCaptcha residential и совместимые).
# Пример: http://USER:PASSWORD@ru.proxy.rucaptcha.com:2334
# Для SOCKS5: socks5://USER:PASSWORD@ru.proxy.rucaptcha.com:2333
# Если переменная не задана — прямое соединение. Если задана, но
# некорректна — бот не стартует (ProxyConfigError), если только не задан
# ALLOW_DIRECT_CONNECTION=1 (тогда при битой конфигурации — прямое).
PROXY_URL = os.getenv("PROXY_URL")
# Разрешить прямое соединение при некорректном PROXY_URL (только для отладки).
ALLOW_DIRECT_CONNECTION = os.getenv("ALLOW_DIRECT_CONNECTION", "").strip() == "1"
# Список ID пользователей, которым разрешен доступ
ALLOWED_USER_IDS = [int(x.strip()) for x in os.getenv("ALLOWED_USER_IDS", "").split(",") if x.strip()]

# === Прокси (RuCaptcha residential) ===
# Формат: http://USERNAME:PASSWORD@ru.proxy.rucaptcha.com:2334
# Для SOCKS5: socks5://USERNAME:PASSWORD@ru.proxy.rucaptcha.com:2333
# Если не задан — работаем напрямую (без прокси).
PROXY_URL = os.getenv("PROXY_URL", "").strip() or None

# === Пути к файлам ===
CLIENTS_CSV = "data/clients.csv"
DATABASE_PATH = "data/bot.db"
COOKIES_PATH = "cookies.json"

# === Расписание проверок ===
# Интервал в днях (7 = раз в неделю, 3 = раз в три дня и т.д.)
CHECK_INTERVAL_DAYS = int(os.getenv("CHECK_INTERVAL_DAYS", 7))

# День недели и время запуска (для APScheduler)
# mon, tue, wed, thu, fri, sat, sun
CHECK_DAY_OF_WEEK = "mon"
CHECK_HOUR = 9
CHECK_MINUTE = 0

# === Тайм-ауты (для медленных прокси) ===
# Сколько секунд ждать обновления кук, прежде чем считать попытку неудачной.
# Должно превышать сумму внутренних капов Playwright (~165 c: запуск 30 +
# goto 60 + ожидание сброса DDoS-Guard challenge 60 + действия), иначе
# родительский тайм-аут убивает браузер посреди легитимного wait
# (симптом прода: «refresh_cookies timeout after 120 s»).
# Значение синхронизировано с дефолтом в core/parser.py; если переменная
# задана в .env, она должна быть не меньше 180.
COOKIE_REFRESH_TIMEOUT = int(os.getenv("COOKIE_REFRESH_TIMEOUT", "180"))

# === GigaChat ===
GIGACHAT_MODEL = "GigaChat"  # Lite-версия, бесплатная
GIGACHAT_TEMPERATURE = 0.1    # Чем ниже — тем строже и предсказуемее
# Путь к CA-бандлу для проверки SSL GigaChat (например, сертификаты Минцифры).
# Dockerfile задаёт KAD_CA_BUNDLE и не задаёт GIGACHAT_CA_BUNDLE — fallback
# на KAD_CA_BUNDLE (тот же сертификат Минцифры). Если бандл не задан —
# стандартная проверка (True). См. core/ai_summarizer.py.
GIGACHAT_CA_BUNDLE = os.getenv("GIGACHAT_CA_BUNDLE") or os.getenv("KAD_CA_BUNDLE") or None

# === Логирование ===
LOG_LEVEL = "INFO"
