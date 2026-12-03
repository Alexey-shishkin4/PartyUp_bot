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
пропуски и лайки сохраняются в общей PostgreSQL. На экране взаимностей
актуальный Telegram @username появляется автоматически. Обмен контактами входит в условия публикации анкеты,
а для лайка другому пользователю нужен @username. Для просмотра интерфейса на вымышленных данных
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

### Быстрый поиск тиммейтов «+1»

Открой «+1» в нижнем меню AltTab или команду /plusone в боте. Выбери игру, один или несколько вариантов от +1 до +4 и при желании добавь описание. Запуск требует согласия на обмен Telegram-контактами. Одновременно действует одна заявка на 60 минут.

После выбора игры в предпросмотре заявки появляются её доступные ранги и наигрыш из привязанных аккаунтов.

Заявки на одну игру образуют пары, если между пользователями нет блокировки. Анкетные параметры, игровые показатели и алгоритм рекомендаций в этом подборе не используются. Бот и Mini App уведомляют о новых вариантах. Если один игрок выберет другого, контакты открываются обоим сразу, а поиск продолжается.

Уведомления появляются поверх текущей вкладки AltTab и открывают «+1» по нажатию. За пять минут до окончания можно добавить ещё 60 минут. Завершённые заявки удаляются вместе со своими совпадениями. Уже открытые контакты сохраняются отдельно. Поиск и отправка уведомлений выполняются сервером, пока работает сервис бота.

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
| `users` | Telegram ID, анкета и настройки пользователя. |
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

### Миграции

На пустой базе Alembic создаёт схему с нуля. Если том содержит PostgreSQL из версии PartyUp до Alembic, первый запуск на этом же томе обновляет схему и переносит игровой импорт, привязки и статистику. Анкеты, каталог, реакции и история сохраняются. Перед обновлением сделай резервную копию базы.

Если раньше в LoL и Valorant были привязаны разные Riot ID, активным становится ID из последней проверки. Второй снимок сохраняется в `game_accounts.details.previous_profiles`.

```bash
docker compose up -d --wait db
docker compose run --rm --no-deps partyup /app/.venv/bin/alembic current
docker compose run --rm --no-deps partyup /app/.venv/bin/alembic upgrade head
```

При изменении ORM-моделей создай и проверь новую ревизию (`alembic revision --autogenerate -m "описание"`). Команда `alembic check` проверяет соответствие моделей применённой схеме.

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
