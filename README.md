# AltTab — Telegram-бот для геймеров

Анкеты 18+, поиск тиммейтов и знакомств по играм, временный поиск компании и взаимные лайки. Бот импортирует игровую статистику и помогает находить подходящих игроков. Общение происходит в личных сообщениях Telegram.

**Стек:** Python 3.12, aiogram 3, PostgreSQL 18, SQLAlchemy 2, Alembic, HTTPX, Pydantic Settings, Docker Compose, uv, pytest, Ruff.

## Запуск через Docker Compose

Получить токен бота можно командой `/newbot` в [@BotFather](https://t.me/BotFather).

```bash
[ -f .env ] || cp .env.example .env
# Заполни BOT_TOKEN и POSTGRES_PASSWORD в .env
docker compose up -d --build
docker compose logs -f partyup
```

После запуска отправь боту `/start`. Compose поднимает PostgreSQL, дожидается готовности базы и запускает бота. Миграции Alembic применяются автоматически до начала polling. Порт PostgreSQL не публикуется на хосте.

`docker compose up --build` запускает сервисы с выводом логов в терминал. `docker compose down` останавливает их, сохраняя данные в томе `postgres-data`. Не запускай несколько экземпляров polling с одним токеном.

### Настройки

Все переменные перечислены в [`.env.example`](.env.example). Секреты хранятся в локальном `.env`.

Для работы Mini App укажите `MINIAPP_URL=https://ваш-домен/miniapp`. HTTPS-прокси на хосте должен
передавать пути `/miniapp`, `/miniapp/*` и `/static/miniapp/*` на `127.0.0.1:8766`.
Порт можно изменить через `MINIAPP_PORT`. После пересоздания контейнера командой
`docker compose up -d --build` в личном чате появится команда `/miniapp`. При выключенном debug
пустой `MINIAPP_URL` оставляет только polling. Для командного стенда используйте отдельного бота и том PostgreSQL.

Для локальной проверки на компьютере с ботом установите `MINIAPP_DEBUG=True` и
`MINIAPP_DEBUG_TELEGRAM_ID` с ID анкеты, под которой будете работать. После перезапуска
откройте [локальный Mini App](http://127.0.0.1:8766/miniapp) в браузере на этом компьютере.
Запускайте отладку напрямую на хосте. Приложение слушает только loopback и использует указанную
анкету в базе бота. Изменения в браузере сохраняются в этой базе.

Для проверки кнопки Mini App в Telegram Desktop запустите HTTPS-сервер на том же ПК, что и Telegram.
Нужны сертификат для IP `127.0.0.1`, которому доверяет ОС, и соответствующий ключ. Бот и PostgreSQL
должны быть запущены. Для работы без туннеля бот может использовать пустой `MINIAPP_URL`.

```powershell
uv run --locked python -m scripts.miniapp_local --certificate C:/path/loopback.crt --private-key C:/path/loopback.key
```

Команда назначает кнопку «AltTab · локально» в чате разработчика из `MINIAPP_DEBUG_TELEGRAM_ID`.
Другой ID из `DEVELOPER_IDS` или `ADMIN_IDS` можно указать через `--telegram-id`.
При запуске из кнопки проверяется обычная подпись Telegram. Кнопка открывает приложение на этом ПК.
Команда `uv run --locked python -m scripts.miniapp_local --reset` возвращает общее меню в чат после
аварийного завершения. Сертификат и ключ храните вне репозитория.

`MINIAPP_TEST_FEED_TELEGRAM_ID` открывает тестовую ленту Mini App для одного ID из
`DEVELOPER_IDS` или `ADMIN_IDS`. При запуске каталог тестовых анкет дополняется недостающими карточками.

Mini App проверяет подпись Telegram и возраст данных запуска (до часа) при каждом запросе.
Регистрация и загрузка фото доступны в боте и Mini App. Вкладка «Анкета» показывает сохранённую
карточку с кнопкой «Изменить анкету». При первом входе пользователь заполняет форму и подтверждает
публикацию. Бот отправляет загруженное фото пользователю в личный чат. Имя, описание, ручной выбор игр,
пропуски и лайки сохраняются в общей PostgreSQL. На экране взаимностей появляются выбранные способы связи.
Для лайка другому пользователю нужен Telegram @username или подтверждённый Discord, выбранный в способах связи
при включённой интеграции. Для просмотра интерфейса на вымышленных данных
запустите `uv run --locked python -m app.miniapp` и откройте [демо](http://127.0.0.1:8871/miniapp/demo).

| Поле | Значение |
| --- | --- |
| `BOT_TOKEN`, `POSTGRES_PASSWORD` | Обязательные токен бота и пароль БД. |
| `POSTGRES_USER`, `POSTGRES_DB` | По умолчанию `partyup`. |
| `STEAM_API_KEY` | [Steam Web API](https://steamcommunity.com/dev/apikey); без ключа используется Steam Community. |
| `FACEIT_API_KEY`, `WOK_API_KEY` | [FACEIT](https://developers.faceit.com/) и [WOK](https://woksteamapi.com/faceit) для CS2. |
| `DEADLOCK_API_KEY` | Необязательный ключ [Deadlock API](https://api.deadlock-api.com/docs). |
| `API_FORTNITE_KEY`, `FORTNITE_API_KEY` | Источник активности по плейлистам и резервный источник BR-наигрыша. |
| `API_FORTNITE_DAILY_LIMIT` | Локальный суточный лимит api-fortnite.com. |
| `UGI_API_KEY`, `HENRIKDEV_API_KEY` | [ugiAPI](https://api.ugilabs.com/panel/) и [HenrikDev](https://api.henrikdev.xyz/dashboard/) для Valorant. |
| `RIOT_API_KEY` | Необязательный резервный [Riot API](https://developer.riotgames.com/). |
| `PUBG_API_KEY` | [PUBG API](https://developer.pubg.com/): ранг текущего сезона, консольные профили и поиск по Account ID. |
| `PUBG_API_REQUESTS_PER_MINUTE` | Локальный лимит официального PUBG API, по умолчанию 10. |
| `ADMIN_IDS`, `DEVELOPER_IDS` | Telegram ID через запятую для модерации и панели разработчика. |
| `ENABLE_TEST_PROFILES` | По умолчанию `false`; включает маркированные тестовые анкеты и `/test` без реальных мэтчей с ними. |
| `DATA_LOCATION`, `OPERATOR_CONTACT` | Информация для `/privacy`. |

### Способы связи и Discord

При регистрации и в настройках AltTab можно выбрать Telegram, Discord или оба способа связи. Из бота этот же экран открывает `/contacts`. Discord появляется среди способов связи после входа и подтверждения аккаунта в Mini App. Взаимные симпатии и принятые участники лобби «+1» получают контакты согласно выбору владельца анкеты.

1. Создайте приложение и скопируйте Client ID и Client Secret в разделе **OAuth2**. [Discord Developer Portal](https://discord.com/developers/applications)
2. Добавьте в **Redirects** публичный адрес `https://ваш-домен/miniapp/discord/callback`. Он должен совпадать с `DISCORD_REDIRECT_URI`. Прокси должен передавать этот путь Mini App. При входе AltTab запрашивает разрешение `identify`.
3. Заполните в `.env` поля `DISCORD_CLIENT_ID`, `DISCORD_CLIENT_SECRET`, `DISCORD_REDIRECT_URI`, установите `DISCORD_ENABLED=True` и пересоздайте контейнер командой `docker compose up -d --build`.

Храним Discord ID, имя аккаунта на момент привязки и выбранные способы связи. Токены используются только во время авторизации. Чтобы обновить имя после переименования в Discord, подтвердите привязку повторно. Незавершённая авторизация действует 10 минут, подтверждённая привязка в черновике регистрации действует один час.

На закрытой бете оставьте `DISCORD_ENABLED=False`. Сообщите участникам, что при выключенной интеграции во взаимностях и лобби используется Telegram, в том числе у пользователей, которые выбрали только Discord. Сохранённые привязки и предпочтения снова действуют при включении.

### Логи API

`docker compose logs -f partyup` показывает журнал приложения. Логгер `app.api` фиксирует поставщика, операцию, HTTP-статус, время ответа, сетевые ошибки, ограничения и пропущенные запросы. Для Telegram фиксируется результат операции; успешный polling не засоряет INFO-логи.

```text
provider=steam_web operation=GetOwnedGames method=GET status=200 elapsed_ms=84
provider=faceit operation=cs2_stats method=GET status=429 elapsed_ms=210 retry_after_s=60
```

Примеры условные. В этих записях не выводятся URL запросов, ключи, заголовки и тела запросов.

## Возможности

- `/start`, `/profile`, `/edit`, `/pause`, `/delete` — создание и управление анкетой.
- `/find`, `/play`, `/alerts` — поиск по взаимным фильтрам, компания на четыре часа и уведомления.
- `/matches` — взаимные лайки, обмен контактами с согласия пользователей, жалобы и блокировки.
- `/games` — выбор игр, подключение аккаунтов, обновление и отключение привязок.
- `/dev` — диагностика, управление анкетами, предпросмотр подбора и журнал действий.

После подключения игровых аккаунтов при регистрации бот и Mini App показывают до пяти найденных игр
по общему наигрышу. Для одной игры на нескольких платформах берётся наибольшее доступное значение.
Ранг показан, когда его вернул источник. Найденные игры из топа отмечены в поиске, туда же можно
добавить другие игры из каталога. Выбор игр и указание часов можно пропустить независимо.
Оценки «Мало», «Средне» и «Много» и точное число часов хранятся отдельно от импорта.

### Игровые лобби «+1»

Открой «+1» в нижнем меню AltTab или команду /plusone в боте. В списке видны открытые лобби, где есть свободные места. Можно выбрать игру, открыть состав, посмотреть описание и доступную игровую статистику участников.

Чтобы создать лобби в Mini App, выбери игру в фильтре «Открытые лобби». В боте игра выбирается при создании. Затем укажи размер своей компании с учётом себя и число игроков, которых ищете. Если вас трое и нужны ещё двое, лобби покажет 3/5. Чтобы вступить, укажи размер своей компании и дождись решения лидера. Одновременно можно состоять в одном лобби.

Лидер может предложить другому лобби той же игры объединение и указать итоговое число мест. Сервер при принятии заново проверяет состав, вместимость и блокировки между участниками. Руководит объединённым лобби принявший предложение лидер. В одном лобби может быть максимум пять мест, включая занятые.

При создании, вступлении или объединении нужно согласиться на обмен контактами, выбранными в настройках анкеты. После принятия контакты появятся в текущем лобби и в сообщении бота. Если игрок выйдет, его контакты останутся в ранее полученном сообщении Telegram.

Лобби открыто на 60 минут. За пять минут до истечения лидер получает предложение продлить его ещё на час. При объединении сохраняется более поздний срок. Уведомления Mini App показываются поверх вкладок и по нажатию открывают «+1». Лобби и связанные предложения удаляются при закрытии или истечении срока.

Миграция 0008 удаляет старые заявки, пары и историю контактов прежнего «+1». Анкеты, привязки и игровая статистика сохраняются.
Миграция 0009 сокращает вместимость существующих лобби до пяти мест. Лобби, в которых уже занято больше пяти мест, закрываются.
Миграция 0010 добавляет подтверждённый Discord в анкету и удаляет введённые вручную Discord-имена из лобби и предложений.

Источники, условия использования и ручное обновление изображений описаны в [документации по игровой графике](docs/game-media.md).

### Игровые интеграции

| Игра / платформа | Подключение | Данные и источники |
| --- | --- | --- |
| Steam | Ссылка на профиль | Библиотека, общий и недавний наигрыш — Steam Web API / Steam Community. |
| Xbox | Gamertag | История игр и доступный наигрыш — Xbox Live. |
| PlayStation | PSN Online ID | История игр и доступный наигрыш — PlayStation Network. |
| Dota 2 | Steam | Ранг и оценка времени по доступной истории — OpenDota. |
| CS2 / FACEIT | Steam, ник или ссылка FACEIT | Уровень, Elo, матчи и победы — FACEIT / WOK. |
| Deadlock | Steam | Ранг, матчи и длительность доступных матчей — Deadlock API. |
| PUBG | Ник или Account ID | Время выживания и ранги по Solo, Duo, Squad отдельно для FPP/TPP — pubg-api.org / официальный PUBG API. |
| League of Legends | Riot ID | Ранг Solo/Duo или Flex, матчи — OP.GG MCP / Riot / Iodid. |
| Valorant | Riot ID | Ранг и матчи по доступной истории — ugiAPI / HenrikDev. |
| Fortnite | Ник Epic Games | Общий наигрыш, активность и ранги по режимам — Osirion, api-fortnite.com, fortnite-api.com. [Подробнее](docs/fortnite-api.md). |

При импорте Steam бот проверяет Dota 2 и, при наличии наигрыша, FACEIT и Deadlock. При обнаружении PUBG предлагает указать игровой ник или Account ID. Один Riot ID используется для обеих игр Riot.

Аккаунты можно подключать при создании анкеты или через `/games`. Статистика черновика сохраняется при публикации без повторного обращения к API. Карточки читают сохранённые ранги из PostgreSQL. Данные сторонних API могут быть неполными; для публичного запуска Valorant необходимо учитывать [требования Riot Sign On](https://developer.riotgames.com/docs/valorant).

## Архитектура

Карта транзакций, блокировок и локальные измерения приведены в [отчёте по async-рефакторингу](docs/async-backend.md).

```text
app/
  main.py          Запуск приложения и сборка зависимостей
  telegram/        Роутеры, FSM, карточки и сценарии бота
  services/        Анкеты, подбор и управление игровыми аккаунтами
  domain/          Доменные модели, валидация и правила подбора
  persistence/     SQLAlchemy-модели и работа с PostgreSQL
  integrations/    Клиенты игровых API и общее логирование HTTP
  resources/       Каталог игр и ресурсы
migrations/        Миграции Alembic
scripts/           Обучение и эксперименты
tests/             Тесты
```

Игровые привязки обслуживает `GameAccounts` в `app/services/game_accounts.py`. Telegram использует единый сценарий привязки вместо отдельных роутеров каждой игры. Сервисы конкретных игр преобразуют ответы поставщиков в общую модель хранения.

### Схема PostgreSQL

```mermaid
erDiagram
    users ||--o{ game_accounts : links
    users ||--o{ user_games : selects
    games ||--o{ user_games : contains
    game_accounts ||--o{ game_stats : has
    games ||--o{ game_stats : describes
```

| Таблица | Назначение |
| --- | --- |
| `users` | Telegram ID, анкета, подтверждённый Discord и настройки способов связи. |
| `games` | Единый каталог игр со стабильными ID и уникальными slug. |
| `user_games` | Ручной выбор, импорт Steam и наигрыш для подбора. |
| `game_accounts` | Внешний аккаунт, платформа, статус и дата проверки. Одна привязка на пару пользователь / платформа. |
| `game_stats` | Снимок на пару аккаунт / игра: ранг, матчи, минуты, источник, охват, дата проверки. Специфические поля хранятся в JSONB `details`. |

LoL и Valorant используют один Riot-аккаунт и два снимка статистики. Dota 2 и Deadlock используют Steam-аккаунт. Удаление привязки каскадно удаляет её статистику.

Текущий алгоритм подбора учитывает общие игры, наигрыш и жанры (60/30/10 для главной общей игры, остальных общих игр и жанров), а при равном балле — расписание. Ранги отображаются в карточках, но пока не входят непосредственно в формулу балла.

### Xbox

В «Добавить игры» и при создании анкеты пользователь вводит Gamertag с суффиксом `#1234`, если он есть. Бот обращается к Xbox Live от имени одного серверного Microsoft-аккаунта. Доступ зависит от настроек приватности игрока.

1. Зарегистрируй приложение Microsoft для личных аккаунтов и добавь Web Redirect URI из `XBOX_REDIRECT_URI`. Заполни в `.env` его ID и значение секрета в `XBOX_CLIENT_ID` и `XBOX_CLIENT_SECRET`. [Настройка OpenXbox](https://github.com/OpenXbox/xbox-webapi-python#authentication)
2. В Bash выполни `docker compose run --rm --no-deps --build partyup /app/.venv/bin/python -m app.integrations.xbox_auth`. Открой выведенную ссылку, войди серверным аккаунтом Xbox и вставь полный URL перенаправления из адресной строки в терминал. URL можно скопировать, даже если браузер сообщил, что страница на `localhost` недоступна.
3. Запусти `docker compose up --build`. OAuth-токены и обновлённый refresh token хранятся в отдельном томе `xbox-auth`. Чтобы повторить авторизацию, останови сервис бота и снова выполни команду из шага 2.

В PostgreSQL хранятся XUID, Gamertag, TitleID, название, платформы, последняя активность и минуты. Поле минут допускает `NULL`, когда Xbox не вернул значение. Ноль сохраняется как ноль. В анкете отображаются до пяти недавних игр Xbox. Подбор по общим играм использует существующий каталог Steam и ручной выбор.

Первое подключение с одной страницей истории делает два запроса за профилем и историей плюс один UserStats-запрос на каждые 300 игр. Xbox может вернуть ещё страницу или пропустить отдельные значения. Пропуски повторяются пачками по 25. Обновление привязки использует сохранённый XUID и запрашивает минуты только для новых игр, изменившейся активности и пропусков старше суток. Запросы последовательны. Локальные лимиты за пять минут составляют 30 запросов Profile и 300 UserStats. Для TitleHub используется пауза по `Retry-After` при ответе `429`.

### PlayStation Network

Войди в PlayStation под одним серверным аккаунтом и запиши значение `npsso` в `PSN_NPSSO` в локальном `.env`. Получение NPSSO описано в документации PSNAWP. После `docker compose up -d --build` в «Добавить игры» и в черновике анкеты появится пункт «PlayStation Network». Пользователь вводит только **PSN Online ID**. [Получение NPSSO](https://psnawp.readthedocs.io/en/latest/additional_resources/README.html#getting-started)

Бот использует PSNAWP для получения Account ID и запрашивает историю через `gamelist/v2` страницами по 200 игр с переходом по `nextOffset`. При обновлении используется сохранённый Account ID. В PostgreSQL хранятся Title ID, название, категория платформы, последняя активность и наигрыш в секундах. Недоступный наигрыш хранится как `NULL`. Если PSN пропустил уже известный наигрыш при обновлении, сохраняется последнее значение. В анкете показываются до пяти недавних игр PlayStation.

HTTP и Telegram делят один слот PSN с отдельной очередью `ADMISSION_PSN_QUEUE`. Дедлайн `PSN_OPERATION_TIMEOUT` по умолчанию завершает ожидание результата через 90 секунд. Синхронный поток SDK может продолжать текущий вызов после дедлайна или отмены корутины. Резерв executor сохраняется до фактического завершения задачи, поэтому следующий импорт ждёт освобождения воркера или получает отказ. Остальные игровые провайдеры используют свой бюджет. [Отмена задач в `ThreadPoolExecutor`](https://docs.python.org/3/library/concurrent.futures.html#concurrent.futures.Executor.shutdown)

При включённом PSN в `runtime metrics` каждые 30 секунд появляются `psn_worker_busy` (0 или 1), `psn_operation_timeout_total` (число таймаутов с запуска процесса) и `psn_worker_active_seconds` (секунды текущего резервирования, 0 в простое). Два показателя воркера продолжают отражать его активность после таймаута корутины, пока поток завершает работу.

Общий HTTP-лимит игровых API — 4 МиБ на ответ. Для истории Xbox лимит составляет 12 МиБ, для обмена токенами Xbox — 256 КиБ. PSN ограничен 6 МиБ на ответ и 32 МиБ на импорт. Steam Community использует собственный лимит 4 000 000 байт. Ограничения проверяются при чтении входящих байтов и при распаковке gzip. [Чтение сырых байтов HTTPX](https://www.python-httpx.org/async/#streaming-responses)

### Миграции

На пустой базе Alembic создаёт схему с нуля. Если том содержит PostgreSQL из версии PartyUp до Alembic, первый запуск на этом же томе обновляет схему и переносит игровой импорт, привязки и статистику. Анкеты, каталог, реакции и история сохраняются. Перед обновлением сделай резервную копию базы.

Если раньше в LoL и Valorant были привязаны разные Riot ID, активным становится ID из последней проверки. Второй снимок сохраняется в `game_accounts.details.previous_profiles`.

```bash
docker compose up -d --wait db
docker compose run --rm --no-deps partyup /app/.venv/bin/alembic current
docker compose run --rm --no-deps partyup /app/.venv/bin/alembic upgrade head
```

При изменении ORM-моделей создай и проверь новую ревизию (`alembic revision --autogenerate -m "описание"`). Команда `alembic check` проверяет соответствие моделей применённой схеме.

## Телеметрия

Приложение пишет по одному JSON-объекту на строку в stdout. Для входящих запросов Mini App и Telegram-апдейтов оно генерирует `correlation_id`. У HTTP-ответов этот же идентификатор приходит в `X-Request-ID`. По нему можно связать итоговый лог запроса с логами его обработчиков. Телеметрия входящих запросов использует шаблон маршрута и служебные категории. Параметры URL, тела запросов, Telegram ID и секреты в неё не записываются.

Вызовы синхронного SDK PlayStation наследуют `correlation_id` запроса. Для известных сообщений сторонних библиотек лог сохраняет безопасное описание события. Диагностика исключений включает тип и кадры стека с модулем, функцией и номером строки. Текст исключения, аргументы, локальные переменные, исходный код строк и абсолютные пути в стек не попадают.

Для Prometheus добавь `METRICS_PORT=9464` в `.env` и пересоздай контейнер `partyup`. Значение `0` или отсутствие переменной отключает HTTP-экспорт. Сервер метрик слушает `127.0.0.1` внутри процесса приложения на отдельном порту. Снять метрики можно из контейнера:

```bash
docker compose exec -T partyup python -c 'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:9464/metrics").read().decode())'
```

Подключение Prometheus из отдельного контейнера описано в разделе [Стек мониторинга](#стек-мониторинга).

`alttab_http_requests_total` учитывает HTTP-статусы и отмены, `alttab_telegram_updates_total` — результаты обработки апдейтов. Гистограммы `alttab_http_request_duration_seconds` и `alttab_telegram_update_duration_seconds` измеряют время обработки от входа в middleware или диспетчер до завершения, включая ожидание допуска. Также экспортируются активные и ожидающие задачи, отказы, длительность допуска и выполнения, размер хранилища квот, состояние пула PostgreSQL, задержка event loop и показатели включённого PSN-воркера. Счётчики относятся к текущему процессу и обнуляются при перезапуске.

Telegram `outcome=handled` означает, что диспетчер обработал апдейт. Сюда входят ответы об ошибке валидации или отказе по бизнес-правилу, поэтому по этому показателю нельзя судить об успешности самой операции.

### Готовность и фоновые задачи

На том же приватном порту `GET /health/live` подтверждает, что процесс отвечает, без обращений к PostgreSQL и Telegram. `GET /health/ready` возвращает `200` после запуска и при наличии свежего результата проверки БД, успешного `GetUpdates` и heartbeat всех включённых воркеров. Во время запуска, остановки, сбоя или зависания обязательного компонента он возвращает `503`. Сбой игрового провайдера на готовность не влияет. Проверки доступны и в режиме без Mini App.

```bash
docker compose exec -T partyup python -c 'from urllib.request import urlopen; print(urlopen("http://127.0.0.1:9464/health/ready").read().decode())'
```

PostgreSQL проверяется через `SELECT 1` с паузой в 5 секунд между пробами и дедлайном в 1 секунду. Проба открывает одно отдельное соединение и освобождает его до следующего запуска. Результат с возрастом от 15 секунд считается устаревшим. Чтение health endpoints и Prometheus scrape используют этот кэш. Временный сбой PostgreSQL оставляет процесс живым. Во время старта подключение повторяется с задержкой до 15 секунд.

Под надзором работают Telegram polling, уведомления о новых анкетах и лобби, монитор ресурсов и проба PostgreSQL. Heartbeat показывает, что задача выполняется и продвигается. Готовность также учитывает результат работы: три подряд неудачные итерации обязательного воркера дают `503`, а следующая успешная сбрасывает счётчик. Для PostgreSQL `503` действует сразу после неудачной пробы. Для Telegram требуется хотя бы один успешный `GetUpdates`, в том числе пустой. Неожиданный выход или необработанное исключение обязательной задачи инициирует остановку процесса. При зависании пропадает готовность, а экземпляр задачи остаётся один.

При старте временные сетевые ошибки Telegram, таймауты и ответы `5xx` допускают до 8 попыток отдельно для `GetMe`, команд и меню. Паузы растут от 1 до 15 секунд. Ошибки авторизации и некорректных запросов завершают настройку сразу. Во время ожидания `/health/live` возвращает `200`, а `/health/ready` — `503`.

Общий бюджет остановки CLI составляет 100 секунд. Супервизор ждёт воркеров до 35 секунд, включая прежние 25 секунд aiogram для активных обработчиков. Если штатный запрос остановки polling завершился ошибкой или время ожидания вышло, супервизор подаёт сигнал aiogram и дожидается выхода polling до закрытия ресурсов. Имена задач, оставшихся к контрольному сроку, попадают в лог. Mini App продолжает защищать уже начатые записи при очистке HTTP-сервера. Когда исчерпан общий бюджет, сторожевой таймер завершает процесс с кодом `1`. Это аварийный сценарий, при котором результат ещё выполнявшейся записи может остаться неизвестным клиенту.

`alttab_ready` и `alttab_db_up` отражают готовность приложения и БД. Метрики `alttab_worker_*` показывают свежесть heartbeat, время последней успешной итерации, длительность итераций и два счётчика ошибок: накопительный и последовательный. `alttab_worker_consecutive_failures` обнуляется при успехе. Метрики используют только метку `worker` с именем штатной задачи.

Compose проверяет `/health/ready` через стандартную библиотеку Python и даёт 60 секунд на запуск. С `METRICS_PORT=0` приватный сервер отключён и Docker пропускает HTTP-проверку. Статус `unhealthy` сам по себе не перезапускает контейнер. Политика `unless-stopped` действует при выходе процесса.

### Метрики провайдеров и PostgreSQL

| Метрики | Границы измерения |
| --- | --- |
| `alttab_provider_requests_total`, `alttab_provider_request_duration_seconds` | Одно наблюдение на попытку HTTP, включая чтение и декомпрессию тела. На путях, где приложение использует только статус и заголовки, измеряется закрытие ответа без чтения тела. Метки `provider`, `operation`, `status`, `outcome`. Статусы сгруппированы по классу с отдельным `429` и `none`, когда статус неизвестен. |
| `alttab_provider_issues_total`, `alttab_provider_skipped_total` | Ошибки разбора и SDK, а также пропуски из-за cooldown, исчерпанного бюджета и других фиксированных причин. Метки `provider`, `operation`, `reason`. |
| `alttab_provider_imports_total`, `alttab_provider_import_duration_seconds` | Получение и разбор данных с учётом fallback и пагинации до передачи снимка в слой сохранения. Метки `provider`, `operation`, `outcome`. `ok` означает, что запрошенный набор данных получен, `partial` — что получена часть, `error` — что импорт завершился ошибкой или провайдер не вернул запрошенных данных. |
| `alttab_db_queries_total`, `alttab_db_query_duration_seconds` | Один вызов DBAPI-курсора с метками `operation`, `mode`, `outcome`. `executemany` учитывается как один вызов на батч. При потоковом SQL измеряется выполнение курсора и начальная выборка. Последующее чтение стрима и ожидание пула имеют отдельные границы. |
| `alttab_db_transactions_total`, `alttab_db_transaction_duration_seconds` | Корневая транзакция от `begin` до результата драйвера на `commit` или `rollback`. Метки `operation`, `outcome`. Замер включает время между запросами. Savepoint и сброс соединения пулом не считаются отдельной транзакцией. |
| `alttab_db_transaction_retries_total` | `retry` учитывает фактически начатую повторную попытку после `40001` или `40P01`. `success`, `error`, `cancelled` и `exhausted` фиксируют результат всей операции после обнаружения конфликта. Метки `reason`, `outcome`. |

Для Fortnite полнота означает общий наигрыш, свежую активность и ответ по рангам. Для PUBG учитываются только запрошенные секции обновления. Полный наигрыш PUBG включает все шесть режимов. Явные нули, пустая активность и подтверждённое отсутствие ранга считаются полученными данными. Частичный результат также виден при неполной библиотеке Steam, недостающей истории матчей Deadlock или счётчике FACEIT, неполной статистике Riot и пропусках Xbox, отложенных для повторной проверки.

`GetUpdates` выделен в `provider="telegram_polling"`. Для Telegram используются категории, доступные через aiogram. PSNAWP 3.1.0 из `uv.lock` выполняет начальную HTTP-авторизацию при первом вызове SDK, уже после установки `PsnAdapter`. Метрика импорта отражает завершение ожидания, а метрика HTTP в потоке появляется при фактическом завершении запроса. Поток различает остановку по отмене и истечение дедлайна.

Проба PostgreSQL использует отдельный engine и исключена из рабочих SQL-метрик. Метрики пула показывают время получения соединения отдельно от выполнения SQL. События `commit` и `rollback` SQLAlchemy срабатывают перед вызовом драйвера, поэтому телеметрия использует обёртки `do_commit` и `do_rollback` диалекта конкретного engine. При обновлении SQLAlchemy обязательно прогоняйте регрессии `test_sql_queries_and_real_commit_rollback_are_scoped_to_work_engine` и `test_sql_cancellation_finishes_timer_without_leaking_into_next_query` на PostgreSQL.

Логи провайдеров содержат `correlation_id` и только фиксированные категории. SQL, параметры, URL, идентификаторы, тела ответов и секреты исключены из меток.

### Стек мониторинга

Обычный `docker compose up -d --build` запускает PostgreSQL и AltTab. Для мониторинга подключи `compose.monitoring.yaml` и профиль `monitoring`. Он добавляет Prometheus, Grafana и PostgreSQL Exporter. На Linux третий файл `compose.monitoring.linux.yaml` добавляет Node Exporter для хоста. Все сервисы ротируют Docker-логи по 10 МБ с хранением трёх файлов.

#### Первый запуск

В Bash из корня проекта создай локальные секреты и настрой роль на существующем томе PostgreSQL. Скрипту нужен `openssl`. Повторный запуск сохраняет созданные секреты. [Рекомендации PostgreSQL Exporter по правам](https://github.com/prometheus-community/postgres_exporter/blob/v0.21.1/docs/database-permissions.md)

```bash
# Только для Git Bash на Windows. Оставляет пути внутри контейнеров в формате Linux.
export MSYS_NO_PATHCONV=1
bash monitoring/prepare-secrets.sh
docker compose up -d --wait db
docker compose exec -T db sh -c 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB"' \
  < monitoring/postgres/exporter-role.sql
cat monitoring/secrets/postgres_exporter_password monitoring/secrets/postgres_exporter_password \
  | docker compose exec -T db sh -c 'exec psql -v ON_ERROR_STOP=1 -U "$POSTGRES_USER" -d "$POSTGRES_DB" -c "\password alttab_monitoring_exporter"'
```

Роль `alttab_monitoring_exporter` получает `pg_monitor` и `CONNECT`. Команды применяются к существующей БД, включая базы, которые были инициализированы до добавления мониторинга. Экспортер читает свой пароль из отдельного файла.

```bash
monitoring=(docker compose -f compose.yaml -f compose.monitoring.yaml --profile monitoring)
"${monitoring[@]}" config --quiet
"${monitoring[@]}" up -d --build --wait
```

Для production на нативном Linux используй следующий вариант массива команд. Node Exporter связывается с Prometheus через адрес внутреннего Docker-моста `172.30.44.1`. Если подсеть `172.30.44.0/29` уже занята, согласованно поменяй адреса в Linux-оверлее. На Docker Desktop используй первый вариант, а панели хоста будут пустыми. [Руководство Node Exporter](https://github.com/prometheus/node_exporter/tree/v1.13.1#docker)

```bash
monitoring=(docker compose -f compose.yaml -f compose.monitoring.yaml -f compose.monitoring.linux.yaml --profile monitoring)
"${monitoring[@]}" up -d --build --wait
```

`METRICS_HOST` принимает IPv4-адрес. По умолчанию это `127.0.0.1`. Оверлей включает `0.0.0.0` внутри контейнера AltTab и сохраняет метрики на внутреннем порту. С `METRICS_PORT=0` Prometheus завершит запуск с явной ошибкой. Порты AltTab для Mini App и для метрик должны различаться. Cloudflare Tunnel продолжает указывать на локальный порт Mini App, по умолчанию `http://127.0.0.1:8766`.

Grafana открывается на `http://127.0.0.1:3000`. Пользователь `admin`, начальный пароль в `monitoring/secrets/grafana_admin_password`. На production используй Docker Engine 28 или новее и SSH-туннель. Для Prometheus, PostgreSQL, экспортёров и метрик приложения публикация портов отсутствует. [Ограничения loopback-публикации Docker](https://docs.docker.com/engine/network/port-publishing/)

```bash
ssh -N -L 127.0.0.1:3000:127.0.0.1:3000 user@server
```

#### Панели и уведомления

Grafana автоматически загружает datasource `AltTab Prometheus`, шесть панелей в папку **AltTab** и правила в **AltTab Alerts**. Изменения в JSON панелей и YAML provisioning вносятся в репозиторий и применяются при пересоздании Grafana. Для инфраструктурных графиков Linux нужны данные Node Exporter. Для CPU и памяти процессов AltTab и Prometheus доступны их собственные метрики. [Provisioning Grafana](https://grafana.com/docs/grafana/latest/administration/provisioning/)

Чтобы включить уведомления, создай отдельного бота, добавь его в нужный чат и запиши токен и числовой chat ID в `monitoring/secrets/telegram_bot_token` и `monitoring/secrets/telegram_chat_id`. Пересоздай Grafana командой `"${monitoring[@]}" up -d --force-recreate grafana` и проверь контакт через **Alerting → Contact points → Test**. Оба пустых файла оставляют маршрут уведомлений заглушённым. Контакт и политика принадлежат provisioning этого экземпляра Grafana. [Настройка Telegram в Grafana](https://grafana.com/docs/grafana/latest/alerting/configure-notifications/manage-contact-points/integrations/configure-telegram/)

Правила ждут устойчивого нарушения, группируются по папке и серьёзности и сообщают о восстановлении. Повтор одного уведомления ограничен четырьмя часами. Для HTTP 5xx требуется минимум 30 ответов за пять минут, для алерта провайдера — минимум 10 запросов. Отказ backend и БД проверяют отдельные правила доступности. Дашборд **PostgreSQL** показывает `pg_locks_count` по базам и режимам блокировок.

Алерт **Prometheus datasource unavailable** срабатывает после минуты ошибок запроса к Prometheus. Остальные правила сохраняют последнее состояние при ошибке datasource. Алерт **Node Exporter scrape unavailable** проверяет настроенную цель `node`. Без Linux-оверлея такой цели нет, и на Docker Desktop это штатный режим. Отсутствие данных об отключённом провайдере также считается нормой. [Обработка ошибок datasource в Grafana](https://grafana.com/docs/grafana/latest/alerting/fundamentals/alert-rule-evaluation/nodata-and-error-states/)

При остановке Prometheus работающая Grafana всё ещё может отправить алерт о datasource. При остановке Grafana или отказе всего хоста локальный стек теряет возможность отправить уведомление об этом отказе. Внешний uptime monitoring остаётся в техническом долге.

#### Остановка и резервное копирование

`"${monitoring[@]}" down` останавливает стек и сохраняет именованные тома. Чтобы остановить только мониторинг, выполни `"${monitoring[@]}" stop grafana prometheus postgres-exporter` и добавь `node-exporter`, если подключён Linux-оверлей.

Останови Grafana и Prometheus перед копированием их томов. Конфигурация панелей и правил хранится в Git. Том Grafana нужен для пользователей и её базы, а `grafana_secret_key` — для расшифровки сохранённых секретов. Храни резервные копии томов и секретов в закрытом хранилище. Для PostgreSQL используй отдельный дамп рабочей БД.

```bash
"${monitoring[@]}" stop grafana prometheus
"${monitoring[@]}" run --rm --no-deps --entrypoint tar grafana -czf - -C /var/lib/grafana . > monitoring/secrets/grafana-data.tar.gz
"${monitoring[@]}" run --rm --no-deps --entrypoint tar prometheus -czf - -C /prometheus . > monitoring/secrets/prometheus-data.tar.gz
"${monitoring[@]}" up -d prometheus grafana
```

Prometheus опрашивает цели каждые 15 секунд с таймаутом 5 секунд. Хранение ограничено 7 днями или 2 ГиБ блоков, в зависимости от того, какой предел наступит раньше. Для WAL и компакции оставь запас сверх этого лимита. Для небольшого односерверного стенда начальный ориентир — 0,5–1 ГиБ дополнительной RAM и от 3 ГиБ диска для мониторинга. Уточняй оценку по **Infrastructure** и `docker stats` на реальном трафике. [Модель хранения Prometheus](https://prometheus.io/docs/prometheus/latest/storage/)

```bash
"${monitoring[@]}" exec -T prometheus promtool check config /etc/prometheus/prometheus.yml
"${monitoring[@]}" exec -T prometheus promtool check rules /etc/prometheus/rules/alttab.yml
"${monitoring[@]}" exec -T prometheus promtool test rules /etc/prometheus/tests/alttab.test.yml
```

#### Smoke-тест мониторинга

Workflow **Monitoring smoke** запускает обычную и Linux-конфигурации на отдельных CI-стендах. Локально из корня проекта в Bash запусти `python scripts/smoke_monitoring.py`. На нативном Linux добавь `--linux`, чтобы проверить также Node Exporter. Нужен Docker Compose с поддержкой `!override` (2.24.4 или новее).

Тест создаёт отдельный Compose-проект с настоящей PostgreSQL, тестовыми секретами и заглушкой backend. Он проверяет `promtool`, scrape, provisioning Grafana, временные отказы и восстановление, изоляцию портов и сохранение данных после рестарта. Реальные Telegram-ключи и локальный `.env` не используются. По завершении тест удаляет свои контейнеры, сети и тома. [Compose `!override`](https://docs.docker.com/reference/compose-file/merge/#replace-value)

## Проверки

```bash
uv run --locked --extra dev --python 3.12 playwright install chromium
uv run --locked --extra dev --python 3.12 -m pytest -q
uv run --locked --extra dev --python 3.12 ruff check app migrations scripts tests
```

Для тестов с БД задай `PARTYUP_TEST_DATABASE_URL` для отдельной PostgreSQL. Тесты используют изолированные схемы и подменяют внешние ответы.

Зависимости фиксируются в `uv.lock`. Обучение отдельной модели сходства игр описано в [DATA_LICENSE.md](DATA_LICENSE.md); для воспроизведения используется `scripts/train_model.py` и extra `training`.
Браузерный тест проходит путь от анкеты до взаимного контакта через действующий HTTP-сервер.
Telegram SDK и сетевые ответы Bot API в автотестах подменяются. Для ручной проверки на стенде
откройте `/miniapp` с первого тестового аккаунта, поставьте лайк второму и ответьте через
`/find` со второго. Проверьте контакт первого в `/matches` и второго на вкладке «Взаимности».

### Замеры задержки

С отдельного ПК, в том числе подключённого через мобильную сеть, можно сравнить доступные HTTPS-адреса.
Замеры текущего AltTab через `--live` запускаются на компьютере с ботом.

```powershell
uv run --locked --extra dev python -m scripts.bench_partyup --live --output ../partyup-benchmark/live
uv run --locked --extra dev python -m scripts.bench_partyup --origin 'Tunnel=https://tunnel.example/miniapp' --origin 'Hosting=https://host.example/miniapp' --output ../partyup-benchmark/compare
```

Для авторизованных запросов и имитации обновлений Telegram укажите отдельную тестовую PostgreSQL
в `PARTYUP_BENCH_DATABASE_URL`. Бенчмарк создаёт отдельную временную схему с синтетическими анкетами
для каждого указанного размера и удаляет её после замеров. Chromium устанавливается командой
`uv run --locked --extra dev playwright install chromium`. При наличии тестового HTTPS-туннеля
к порту 8874 можно добавить `--lab-origin 'Lab tunnel=https://staging.example'`.

```powershell
uv run --locked --extra dev python -m scripts.bench_partyup --lab-profiles 100 500 --browser 8 --output ../partyup-benchmark/lab
```

В `samples.csv` записываются отдельные запросы, в `summary.json` — медиана, p95 и ошибки по каждому сценарию.
Перцентили считаются по успешным запросам. `--live` проверяет публичные ресурсы и выполняет только
чтение через Telegram Bot API. В лаборатории используется настоящий код бота и Mini App с подменой Telegram.
