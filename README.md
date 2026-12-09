# arbitration_bot_public

Telegram-бот для мониторинга арбитражных дел клиентов по ИНН через [kad.arbitr.ru](https://kad.arbitr.ru/).
Проверки идут по расписанию или вручную командой `/check`; найденные дела сохраняются в SQLite.

## Команды бота

| Команда | Назначение |
| --- | --- |
| `/start`, `/help` | Приветствие и справка |
| `/clients` | Список отслеживаемых клиентов |
| `/add <ИНН> [дни]` | Добавить клиента (ИНН проверяется по контрольной сумме) |
| `/del <ИНН>` | Удалить клиента и его дела |
| `/load` | Загрузить клиентов из `data/clients.csv` |
| `/check` | Запустить проверку сейчас |
| `/report` | Отчёт по сохранённым делам |

## Тайм-ауты и защита от зависаний

Playwright синхронный и не умеет прерывать собственные зависшие вызовы, поэтому каждый
внешний шаг ограничен по времени на своём уровне:

| Что | Где | Значение |
| --- | --- | --- |
| `page`/`context` default timeout, `page.goto`, `launch` | `enricher/services/cookies.py` | 30 с (`PLAYWRIGHT_PAGE_TIMEOUT_MS`, `PLAYWRIGHT_LAUNCH_TIMEOUT_MS`) |
| Обновление кук целиком (`ThreadPoolExecutor` + `future.result(timeout=...)`) | `core/parser.py` | 60 с (`COOKIE_REFRESH_TIMEOUT`) |
| Одна проверка всех клиентов (`asyncio.wait_for`) | `bot/handlers.py` | 450 с (`CHECK_TIMEOUT_SECONDS`) |
| Запросы к сайту (`requests`, connect/read) | `enricher/services/cases.py` | 10 / 45 с (`KAD_CONNECT_TIMEOUT`, `KAD_READ_TIMEOUT`) + 3 повтора |
| Пагинация по одному ИНН | `core/parser.py` | не более 50 страниц |
| Клиентов за один запуск | `core/checker.py` | не более 20 (`max_clients`) + жёсткий дедлайн `time.monotonic()` |

Если обновление кук не уложилось в 60 секунд, поднимается `CookieRefreshTimeout`
(наследник `TimeoutError`), проверка останавливается, пользователь получает отчёт об ошибке,
а бот продолжает отвечать на другие команды. Если проверка не уложилась в 450 секунд,
`/check` отвечает: «Проверка прервана из-за тайм-аута».

Дополнительно:

* скрапинг идёт в выделенном `ThreadPoolExecutor(max_workers=2)`, поэтому «зависшие»
  потоки Playwright не занимают default executor, которым пользуются операции с БД;
* у каждого пользователя свой `asyncio.Lock` и свой флаг занятости — медленная
  проверка одного пользователя не блокирует команды остальных;
* в планировщике отчёты собираются внутри блокировки, а отправляются в Telegram уже
  после её release; пользователи, заблокировавшие бота (`TelegramForbiddenError`),
  молча пропускаются;
* внутри `core/checker.py` дедлайн проверяется перед каждым клиентом, а ошибки SQLite
  по одному делу (`database is locked`) не прерывают проверку остальных.

## Расписание и догоняющая проверка

Cron-задача создаётся с явной таймзоной `ZoneInfo("Europe/Moscow")`
(`CronTrigger(..., timezone=TZ)`) и `misfire_grace_time=6*3600`: если бот был
перезапущен в течение 6 часов после планового времени, проверка всё равно
выполнится. Время последней проверки хранится в таблице `meta`
(`last_check_time`); при старте, если оно отсутствует или старше
`CHECK_INTERVAL_DAYS`, `main.py` запускает догоняющую проверку через
`asyncio.create_task(scheduled_check(bot))`.

## AI-резюме

Клиент GigaChat создаётся один раз на процесс (синглтон). При ошибке или
rate-limit (429) `get_ai_summary` возвращает `None`, в `cases.ai_summary`
пишется `NULL` — резюме можно сгенерировать позже, а в отчётах бот показывает
«Резюме недоступно».

## Переменные окружения

`BOT_TOKEN`, `ALLOWED_USER_IDS`, `CHECK_INTERVAL_DAYS` — базовая конфигурация.
Тайм-ауты из таблицы выше можно переопределить одноимёнными переменными окружения.

### Прокси для kad.arbitr.ru

`PROXY_URL` подключает прокси и к Playwright (обновление кук), и к `requests`
(поиск дел). Для RuCaptcha residential рекомендуется HTTP-порт `2334`:

```env
PROXY_URL=http://USERNAME:PASSWORD@ru.proxy.rucaptcha.com:2334
```

`USERNAME` — длинный логин из конфигуратора RuCaptcha
(`ACCOUNTNAME-zone-cis-region-ru-session-...-sessTime-30`), `PASSWORD` — пароль
аккаунта. Специальные символы в логине/пароле должны быть URL-encoded
(`@` → `%40`, `:` → `%3A`).

Для SOCKS5 укажите `socks5://USERNAME:PASSWORD@ru.proxy.rucaptcha.com:2333`
(или `socks5h://` для удалённого DNS). Зависимость `requests[socks]` уже добавлена
в `requirements.txt`. Важно: pinned Playwright 1.48/Chromium не поддерживает
SOCKS5 с авторизацией, поэтому для полной работы бота используйте HTTP `2334`;
при выборе SOCKS5 обновление кук завершится понятной ошибкой.

Если `PROXY_URL` не задан, бот работает через прямое соединение и пишет об этом в
лог. Если `PROXY_URL` задан, но некорректен (неподдерживаемая схема, нет порта,
лишний путь и т.п.), бот **не стартует**: `parse_proxy_url` бросает
`ProxyConfigError`, чтобы не ходить на kad.arbitr.ru с IP сервера в обход
намеренно настроенного прокси. Для отладки можно разрешить прямое соединение
при битой конфигурации: `ALLOW_DIRECT_CONNECTION=1`.

Если настроенный прокси не отвечает или отвергает авторизацию, ошибка
логируется без пароля и пробрасывается наверх — прямого обхода не будет.

### Проверка SSL

Проверка сертификатов включена. Если GigaChat или kad.arbitr.ru требуют
собственный CA (например, сертификаты Минцифры), укажите путь к бандлу:

```env
GIGACHAT_CA_BUNDLE=/app/certs/russian-trusted-ca.pem
KAD_CA_BUNDLE=/app/certs/russian-trusted-ca.pem
```

Молча отключать проверку SSL (`verify=False`) код больше не умеет — это
закрывало бы MITM через прокси.

## Запуск

```bash
cp .env.example .env   # BOT_TOKEN=...
pip install -r requirements.txt
playwright install chromium
python main.py
```

Docker: `docker build -t arbitration-bot . && docker run --env-file .env arbitration-bot`.

## Тесты

```bash
python -m unittest discover -s tests -v
```

Тесты офлайновые: Telegram, браузер и kad.arbitr.ru не нужны.
