# Игровые изображения Mini App

В комплекте 149 изображений общим размером 360 337 байт. Это 18 иконок игр «+1», 15 логотипов платформ и сервисов и 116 эмблем. Точные адреса оригиналов и пути внутри архивов записаны в `static/miniapp/game-media/sources.json`.

| Набор | Количество | Источник и условия |
| --- | ---: | --- |
| Игры Steam | 15 | Steam CDN с хешами иконок из метаданных Steam через [SteamCMD API](https://api.steamcmd.net/). На графику распространяются права издателей. Доступ к CDN сам по себе не предоставляет лицензии на распространение. [Условия Steam Web API](https://steamcommunity.com/dev/apiterms). |
| Игры вне Steam | 3 | Valorant и League of Legends — [пресс-кит Riot](https://www.riotgames.com/en/press). Для Fortnite использован оригинальный логотип Epic из [Fortnite Wiki](https://fortnite.weirdgloop.org/w/Fortnite), поскольку официальный сайт издателя возвращал 403. [Политика Epic о фан-контенте](https://legal.epicgames.com/epicgames/fan-art-policy) ограничивает такую публикацию некоммерческим использованием. |
| Платформы и сервисы | 15 | Steam, PlayStation, Riot Games, FACEIT и Epic Games — [Simple Icons](https://simpleicons.org/). У набора SVG лицензия [CC0](https://github.com/simple-icons/simple-icons/blob/develop/LICENSE.md), права на марки сохраняются. Xbox — значок с [официального сайта Xbox](https://www.xbox.com/en-US), применяются [правила Microsoft о товарных знаках](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks). Значки OP.GG, OpenDota, Deadlock API, WOK, Fortnite-API, API-Fortnite, PUBG API, Iodid и ugiAPI взяты с сайтов соответствующих сервисов. |
| FACEIT | 11 | Уровни 1–10 и Challenger из [официальной статьи FACEIT](https://support.faceit.com/hc/en-us/articles/11345519357468). Вложения доступны через [API справочного центра](https://support.faceit.com/api/v2/help_center/en-us/articles/11345519357468.json). Публичная лицензия именно на эмблемы в статье не указана. [Пресс-кит FACEIT](https://blog.faceit.com/brand-guidelines-presskit-5c317db077ea). |
| Valorant | 25 | Ступени от Iron 1 до Radiant из [Valorant-API](https://valorant-api.com/v1/competitivetiers). Изображения принадлежат Riot. [Каталог и правила для разработчиков](https://developer.riotgames.com/docs/valorant). |
| League of Legends | 10 | [Актуальный официальный архив Riot](https://developer.riotgames.com/docs/lol) содержит Iron, Emerald и Grandmaster, которые отсутствуют в старом наборе [Riot-Games-API-Developer-Assets](https://github.com/RiotAPI/Riot-Games-API-Developer-Assets). Действуют [правила Riot](https://developer.riotgames.com/policies/general). |
| Dota 2 | 8 | Оригинальные медали из [OpenDota](https://github.com/odota/web/tree/master/public/assets/images/dota2/rank_icons). Ступень указана в тексте рядом. Лицензия кода OpenDota и права Valve на игровые изображения рассматриваются отдельно. |
| Fortnite | 23 | [Fortnite Wiki](https://fortnite.weirdgloop.org/w/Ranked) хранит оригинальные эмблемы Epic, в том числе отдельные Elite I–III, Champion I–III и Unreal Legend. Для повторяющихся ступеней выбран новейший найденный вариант. Действует политика Epic. |
| PUBG | 28 | Из [PUBG API Assets](https://github.com/pubg/api-assets/tree/master/Assets/Icons/Insignias) взяты Bronze–Diamond и Master, включая исторический пятый дивизион. Crystal и Survivor добавлены из игровой таблицы в [официальном патчноуте 36.1](https://www.pubg.com/en/news/8725?category=patch_notes). Это фрагменты оригинального изображения с его фоном. Crystal I–IV используют одну эмблему и разный текст. Действуют [условия API и использования товарных знаков PUBG](https://developer.pubg.com/tos?Locale=enPUBG). |
| Deadlock | 11 | Оригинальные эмблемы классов Valve из [нового каталога Deadlock API](https://api.deadlock-api.com/v1/assets/ranks). Ранее указанный `assets.deadlock-api.com/v2/ranks` в тестовой среде не разрешался по DNS. Подранг указан в тексте рядом. |

Распознавание выполняется на сервере по ID игры и известному формату ранга из интеграции. Интерфейс получает стабильный код и подпись. У карточек, регистрации и «+1» один механизм загрузки изображений. Ранги без известного кода, остальные игры общего каталога и сервисы без подтверждённого оригинального знака отображаются текстом. Для HenrikDev, Osirion и отдельного резервного сервиса pubg-api.org оригинальные значки не подтверждены.

## Обновление ресурсов

Из корня репозитория запусти `python -m scripts.import_game_media`. Скрипт скачивает оригиналы, оптимизирует изображения и создаёт версионированные имена по SHA‑256. При сбое исходника скрипт завершится с ошибкой до записи обновлённого индекса. Чтобы добавить набор, зарегистрируй стабильный ключ и источник в скрипте, добавь сопоставление рангов при необходимости и проверь файлы через `pytest tests/test_game_media.py`.

Запросы к издателям выполняются при ручном импорте. Mini App запрашивает локальные SVG и WebP по мере появления нужных элементов. У изображений заданы размеры и `loading="lazy"`. Версионированная графика кэшируется на год с `immutable`, HTML, API и индекс сохраняют `Cache-Control: no-store`. Изображения и их имена не записываются в PostgreSQL.

## Замер загрузки

Локальный Edge, окно 390×844. Сравнивались демо Mini App из исходного Git HEAD и версия с изображениями. Для каждой версии взята медиана семи холодных открытий в отдельных браузерных контекстах после одного прогрева.

| Показатель | До | После |
| --- | ---: | ---: |
| До появления первой карточки | 2 763 мс | 2 757 мс |
| Передано по сети, включая заголовки | 619 333 Б | 636 261 Б |
| Передано за четыре новых изображения | 0 Б | 3 420 Б |

Холодная загрузка прибавила около 16,5 КиБ. Из четырёх иконок на первом экране браузер повторно передал 0 байт при навигации с прогретым кэшем. Разница во времени появления карточки находится в пределах разброса локальных замеров. Полный прогон прошёл с 241 тестом. Финальный список изображений, сопоставление рангов и HTTP-кэширование дополнительно проверены отдельным тестовым файлом.
