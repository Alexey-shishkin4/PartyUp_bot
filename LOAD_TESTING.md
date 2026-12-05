# AltTab — локальные нагрузочные тесты

Для ветки `refactor/async-backend`. Скрипты в `scripts/` используют текущие модели, миграции, aiohttp и асинхронный PostgreSQL. `FakeSession` берётся из тестов репозитория.

## 1. Отдельная база для нагрузки

Git Bash из корня репозитория:

```bash
docker run -d --rm --name alttab-bench-db \
  -e POSTGRES_USER=bench \
  -e POSTGRES_PASSWORD=bench-local-only \
  -e POSTGRES_DB=alttab_bench \
  -p 127.0.0.1:15432:5432 postgres:18

docker exec alttab-bench-db pg_isready -U bench -d alttab_bench
export PARTYUP_BENCH_DATABASE_URL='postgresql+asyncpg://bench:bench-local-only@127.0.0.1:15432/alttab_bench'
```

Если `pg_isready` ещё не показывает `accepting connections`, повторить команду. URL должен быть локальным и БД должна называться `alttab_bench`. Не указывать URL основной базы. Создаётся новая схема; существующая схема не перезаписывается. При ошибке наполнения удаляется только новая схема, созданная этим запуском. Рабочий бот запускать не нужно. Нагрузка идёт на временный HTTP-сервер с фальшивым токеном и FakeSession: никаких вызовов реального Telegram, Riot, Steam и других API. Не выставлять сервер в интернет.

## 2. Наполнение

Сначала smoke-тест:

```bash
uv run --locked python -m scripts.seed_load \
  --schema partyup_load_smoke --users 100 --actors 16 --games 15 --lobbies 10
uv run --locked python -m scripts.load_backend \
  --schema partyup_load_smoke --requests 8 --concurrency 1 4 \
  --scenarios bootstrap feed party patch mixed --race-rounds 2 \
  --output benchmarks/smoke
```

Основные датасеты:

```bash
uv run --locked python -m scripts.seed_load \
  --schema partyup_load_1k --users 1000 --actors 128 --games 30 --lobbies 100 --seed 42
uv run --locked python -m scripts.seed_load \
  --schema partyup_load_10k --users 10000 --actors 256 --games 30 --lobbies 1000 --seed 42
uv run --locked python -m scripts.seed_load \
  --schema partyup_load_100k --users 100000 --actors 256 --games 30 --lobbies 5000 --seed 42
```

`--games` — целевой размер библиотеки у пользователей со Steam; у пользователей без него только выбранные игры (до пяти). Есть часы с длинным хвостом, активность, расписания и часовые пояса, профили Steam/Faceit/Riot, ранги, история реакций и взаимностей, неполные лобби. История не претендует на реальные распределения продукта. `--reactions` управляет плотностью истории, а не гарантированным числом реакций на человека. Активные тестовые лобби получают искусственный TTL 24 часа, чтобы не исчезнуть во время сравнения; реальные сценарии создания/вступления выполняются сервисом. Для сопоставимых результатов использовать один seed, одинаковые настройки и свежие схемы, одинаковый размер выборки и оборудование. 100k с 30 играми — до 3 млн записей библиотеки; начинать с 1k и 10k, контролировать диск и RAM.

## 3. Нагрузка

Сначала дождись, пока `seed_load` напечатает итоговый JSON. Передай в `load_backend` то же имя схемы и используй тот же `PARTYUP_BENCH_DATABASE_URL`. Ошибка об отсутствующей схеме включает её имя. Если предыдущая версия скрипта оставила пустые отчёты после сбоя, выбери новый каталог `--output`, например `benchmarks/10k-retry`.

```bash
uv run --locked python -m scripts.load_backend \
  --schema partyup_load_10k \
  --concurrency 1 8 16 32 --requests 128 \
  --race-rounds 20 --race-parallel 4 \
  --output benchmarks/10k
```

По умолчанию нагрузка включает bootstrap, feed, лобби без фильтра и с фильтром CS2, PATCH анкеты и mixed. В mixed вероятность feed составляет 40%, фактический состав виден в `route_breakdown`. Для `/me` и `/matches` отдельно добавь `--scenarios me matches`. Используется закрытая модель нагрузки с заданным числом одновременных запросов. Прогрев исключён из измерений задержки, ошибки прогрева учитываются в коде выхода.

Для проверки лобби отдельно используй `--scenarios party party-filter party-poll`. Последний сценарий запрашивает страницу без каталога игр. В `summary.json` есть p95 размера тела HTTP-ответа и CPU на запрос.

Конкурентные запросы одного пользователя:

```bash
uv run --locked python -m scripts.load_backend \
  --schema partyup_load_10k --hot-user --concurrency 8 16 32 \
  --requests 128 --scenarios feed patch mixed --race-rounds 20 \
  --output benchmarks/hot-user
```

Только проверки гонок, без HTTP-матрицы:

```bash
uv run --locked python -m scripts.load_backend \
  --schema partyup_load_10k --scenarios --race-rounds 100 --race-parallel 8 \
  --output benchmarks/races
```

Проверки гонок создают новых пользователей для каждого раунда; две независимые фабрики сессий/экземпляры Services подключаются к общей схеме. Проверяется: HTTP PATCH и прямое изменение другого поля через сервис, взаимные лайки (2 реакции/1 match), принятие двух заявок на одно место (только один успех), два разных лобби от одного пользователя (только одно членство). Ожидаемые отказы при конфликте не считаются ошибками. HTTP-часть не измеряет обработку апдейтов aiogram, а прямой сервисный вызов имитирует вторую точку входа. Это не полноценный тест двух отдельных процессов. Для merge/ban/delete/OAuth и остальных конфликтов сохранить существующие интеграционные тесты, позже расширить матрицу.

## 4. Результаты

- `summary.json` содержит размер датасета, RPS, p50/p95/p99, среднее число SQL-операций, ошибки измерений и прогрева, разбивку mixed по маршрутам и результаты гонок.
- `samples.csv` содержит статус, клиентскую задержку, число SQL-операций, фазовые замеры на сервере и краткий текст ошибки.
- `sql_ms` измеряет время вызовов драйвера в границах событий SQLAlchemy. При нагрузке включает ожидание планирования в Python. `acquire_ms` включает выдачу соединения пулом и проверку соединения. `connection_ms` суммирует время, пока соединения были выданы запросу. `handler_ms` включает работу HTTP-обработчика и сериализацию.
- `cpu_percent_one_core` измеряет CPU одного процесса относительно одного ядра. `loop_lag_p95_ms` и `loop_lag_max_ms` измеряют опоздание тика asyncio с интервалом 10 мс. Перцентили разных фаз не складываются.
- Используй новый каталог `--output` для каждого прогона. Скрипт отказывается перезаписывать результаты.

Сними CPU-профиль отдельно от замера задержки. Профилировщик увеличивает время обработки.

```bash
uv run --locked python -m scripts.load_backend \
  --schema partyup_load_1k --concurrency 1 --requests 8 \
  --scenarios feed --race-rounds 0 --profile-cpu \
  --output benchmarks/feed-cpu
uv run --locked python -m pstats benchmarks/feed-cpu/cpu.prof
```

128 запросов достаточно для первичного сравнения, но недостаточно для устойчивого p99; для точных оценок повторять прогоны, использовать 1000+ запросов на сценарий, анализировать CPU/RAM, пул и планы PostgreSQL отдельно. Список активных лобби и подбор могут создавать большую нагрузку на 100k; при необходимости запускать отдельные сценарии. Не сравнивать результаты старого и нового бэкенда по разным датасетам или нагрузке. Скрипты меняют данные синтетической схемы (impressions, last_active, bio, новые тестовые лобби), поэтому повторное использование схемы не является строго идентичным экспериментом.

## 5. Удаление данных

Когда результаты сохранены, остановить **только** выделенный контейнер с синтетической БД:

```bash
docker stop alttab-bench-db
```

Из-за `--rm` контейнер и его анонимный volume будут удалены. Не выполнять `docker compose down -v` для основного проекта.

