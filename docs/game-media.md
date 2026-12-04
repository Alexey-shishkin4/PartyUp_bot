# Игровые изображения Mini App

В комплекте 121 изображение общим размером 756 701 байт. Это 18 иконок игр «+1», семь логотипов платформ и сервисов и 96 эмблем. Источники и параметры обработки записаны в `static/miniapp/game-media/sources.json`.

[Визуальная таблица всех изображений в 16, 24 и 32 px](game-media-audit.html) показывает их на тёмном и светлом фоне.

| Набор | Количество | Источник и условия |
| --- | ---: | --- |
| Игры Steam | 14 | Steam CDN с хешами иконок из метаданных Steam через [SteamCMD API](https://api.steamcmd.net/). Для Dota 2, Terraria, Deadlock, Team Fortress 2, Rust, Warframe и Valheim используются значки клиента Steam. При импорте у Team Fortress 2 удаляется фон, у CS2 и Rust скругляются углы. На графику распространяются права издателей. [Условия Steam Web API](https://steamcommunity.com/dev/apiterms). |
| PUBG | 1 | Компактный цветной знак из [PUBG API Assets](https://github.com/pubg/api-assets/tree/master/Assets/Logos) заменил мелкую иконку со шлемом из Steam. Применяются [условия PUBG](https://developer.pubg.com/tos?Locale=enPUBG). |
| Valorant и League of Legends | 2 | Для Valorant используется [логомарк Riot](https://www.riotgames.com/en/press). Текстовый логотип LoL заменён на золотую L из официального комплекта [LoL Icon Flat Gold](https://www.leagueoflegends.com/en-us/league-of-legends-downloads/). |
| Fortnite | 1 | Белая F на голубом фоне. Взята архивная иконка из [записи SteamGridDB с пометкой Official](https://www.steamgriddb.com/icon/3981). Для использования графики Epic действует [политика фан-контента](https://legal.epicgames.com/epicgames/fan-art-policy). |
| Платформы и сервисы | 7 | Steam, PlayStation, Riot Games, FACEIT, Telegram и Discord из [Simple Icons](https://simpleicons.org/). Xbox использует плоский SVG из версии 11.15.0 того же набора и фирменный зелёный цвет. У набора SVG лицензия [CC0](https://github.com/simple-icons/simple-icons/blob/develop/LICENSE.md), права на марки сохраняются. В тёмной теме знак Steam белый. Telegram и Discord отображаются в настройках способов связи, взаимностях и контактах лобби «+1». [Правила Microsoft о товарных знаках](https://www.microsoft.com/en-us/legal/intellectualproperty/trademarks) · [Рекомендации Telegram по использованию логотипов](https://telegram.org/tour/screenshots) |
| FACEIT | 11 | Уровни 1–10 и Challenger из [официальной статьи FACEIT](https://support.faceit.com/hc/en-us/articles/11345519357468). Вложения доступны через [API справочного центра](https://support.faceit.com/api/v2/help_center/en-us/articles/11345519357468.json). Публичная лицензия именно на эмблемы в статье не указана. [Пресс-кит FACEIT](https://blog.faceit.com/brand-guidelines-presskit-5c317db077ea). |
| Valorant | 25 | Ступени от Iron 1 до Immortal 3 из [Valorant-API](https://valorant-api.com/v1/competitivetiers). Для Radiant используется предоставленный `радиант.png` в исходном размере 927×1342 без перекодирования. При импорте этот файл сохраняется. [Каталог и правила для разработчиков Riot](https://developer.riotgames.com/docs/valorant). |
| League of Legends | 10 | [Актуальный официальный архив Riot](https://developer.riotgames.com/docs/lol) содержит Iron, Emerald и Grandmaster, которые отсутствуют в старом наборе [Riot-Games-API-Developer-Assets](https://github.com/RiotAPI/Riot-Games-API-Developer-Assets). Действуют [правила Riot](https://developer.riotgames.com/policies/general). |
| Dota 2 | 8 | Оригинальные медали из [OpenDota](https://github.com/odota/web/tree/master/public/assets/images/dota2/rank_icons). Ступень указана в тексте рядом. Лицензия кода OpenDota и права Valve на игровые изображения рассматриваются отдельно. |
| Fortnite | 23 | Проверенные оригинальные мини-эмблемы HUD из [Fortnite Wiki](https://fortnite.weirdgloop.org/w/Ranked). Используются файлы с пометкой Small для каждого подранга. Для Elite и Champion используются ступени I, II и III. Действует политика Epic. |
| PUBG | 8 | Одна эмблема на ступень от Bronze до Survivor. Эмблемы вырезаны из игровой таблицы в [официальном патчноуте 36.1](https://www.pubg.com/en/news/8725?category=patch_notes). Фон таблицы удаляется при импорте. Записи `Gold I` и `Gold V` используют один файл с эмблемой Gold, сохраняя свой код и подпись. Действуют [условия PUBG](https://developer.pubg.com/tos?Locale=enPUBG). |
| Deadlock | 11 | Оригинальные эмблемы классов Valve из [нового каталога Deadlock API](https://api.deadlock-api.com/v1/assets/ranks). Ранее указанный `assets.deadlock-api.com/v2/ranks` в тестовой среде не разрешался по DNS. Подранг указан в тексте рядом. |

Карточки, регистрация и «+1» используют один механизм загрузки изображений по ID игры и коду ранга. Для Telegram используется голубой самолётик из исходного SVG с прозрачным фоном. PUBG, Dota 2, League of Legends и Deadlock используют эмблемы ступеней с точным подрангом в подписи. В Valorant и Fortnite сохранены различимые эмблемы подрангов. Игры без иконок и ранги без известных эмблем отображаются текстом. Девять значков API-поставщиков и отдельный логотип Epic Games исключены из набора.

## Обновление ресурсов

Из корня репозитория запусти `python -m scripts.import_game_media`. Скрипт скачивает оригиналы, оптимизирует изображения и создаёт версионированные имена по SHA‑256. После обновления индекса удаляются устаревшие версии иконок из папки набора. При сбое скачивания существующий набор сохраняется. Чтобы обновить визуальную таблицу, запусти `python -m scripts.game_media_audit`. Для проверки файлов и кэша используй `pytest tests/test_game_media.py`.

Запросы к издателям выполняются при ручном импорте. Mini App запрашивает локальные SVG, WebP и PNG по мере появления нужных элементов. У изображений заданы размеры и `loading="lazy"`. Версионированная графика кэшируется на год с `immutable`, HTML, API и индекс сохраняют `Cache-Control: no-store`. Изображения и их имена не записываются в PostgreSQL.

## Замер первого внедрения

Локальный Edge, окно 390×844. Сравнивались предыдущий интерфейс без иконок и первое внедрение с 149 изображениями. Для каждой версии взята медиана семи холодных открытий в отдельных браузерных контекстах после одного прогрева.

| Показатель | До | После |
| --- | ---: | ---: |
| До появления первой карточки | 2 763 мс | 2 757 мс |
| Передано по сети, включая заголовки | 619 333 Б | 636 261 Б |
| Передано за четыре новых изображения | 0 Б | 3 420 Б |

Холодная загрузка прибавила около 16,5 КиБ. Из четырёх иконок на первом экране браузер повторно передал 0 байт при навигации с прогретым кэшем. Разница во времени появления карточки находится в пределах разброса локальных замеров. Полный прогон прошёл с 241 тестом. Финальный список изображений, сопоставление рангов и HTTP-кэширование дополнительно проверены отдельным тестовым файлом.
