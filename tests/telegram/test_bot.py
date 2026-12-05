from asyncio import gather

import httpx
import pytest
from aiogram.methods import AnswerCallbackQuery, EditMessageMedia, EditMessageText
from aiogram.types import Document, FSInputFile
from sqlalchemy import func, select

from app.integrations.opendota import OpenDotaClient
from app.integrations.steam import SteamClient
from app.persistence.models import FSMRecord
from app.services.application import Services
from app.telegram.cards import DEFAULT_AVATAR
from app.telegram.polling import deliver_profile_alerts
from .harness import Harness, photo_sizes, reach_registration_avatar, register, skip_playtime


async def test_moderation_router_checks_admin_and_resolves_reports(service, users):
    reporter, target = await users(1), await users(2)
    await service.discovery.feed(reporter.id, limit=1)
    await service.discovery.react(reporter.id, target.id, "report")
    harness = Harness(service, admin_ids="9")
    try:
        await harness.update(1, f"/ban {target.id}")
        assert not (await service.profiles.user(target.id)).banned

        await harness.update(9, "/reports")
        assert "Жалоба #" in harness.sent()[-1].text
        await harness.update(9, f"/ban {target.id}")
        assert (await service.profiles.user(target.id)).banned
        assert await service.moderation.pending_reports() == []

        await harness.update(9, f"/unban {target.id}")
        assert not (await service.profiles.user(target.id)).banned
    finally:
        await harness.bot.session.close()


async def test_full_registration_and_profile(service):
    harness = Harness(service)
    await register(harness)
    user = await service.profiles.user_by_telegram(1)
    assert user and user.name == "Алекс" and user.purpose == "both"
    assert user.timezone == "Asia/Novosibirsk"
    assert not user.schedule_set and user.use_default_avatar
    await harness.update(1, "/profile")
    photo = harness.photos_sent()[-1]
    assert isinstance(photo.photo, FSInputFile) and photo.photo.path == DEFAULT_AVATAR
    assert DEFAULT_AVATAR.is_file()
    assert "&lt;и&gt;" in photo.caption and "Terraria" in photo.caption
    await harness.bot.session.close()


async def test_registration_survives_restart(service):
    first = Harness(service)
    await first.update(1, "/start")
    await first.update(1, "Новый игрок")
    second = Harness(service)
    await second.update(1, "26")
    assert "часовой пояс" in second.sent()[-1].text
    await first.bot.session.close()
    await second.bot.session.close()


async def test_match_shows_current_usernames_only_after_mutual_likes(service, users):
    a, b = await users(1), await users(2)
    await service.discovery.feed(a.id)
    await service.discovery.feed(b.id)
    harness = Harness(service)
    harness.session.usernames = {1: "alex_current", 2: "peer_current"}
    await harness.update(1, callback=f"react:like:{b.id}", username="alex_old")
    assert not await service.discovery.matches(a.id)
    assert not any("@alex_current" in message.text for message in harness.sent())
    assert not any(message.chat_id == 2 for message in harness.sent())
    await harness.update(2, callback=f"react:like:{a.id}", username="peer_current")
    assert any(message.chat_id == 2 and "@alex_current" in message.text for message in harness.sent())
    assert any(message.chat_id == 1 and "@peer_current" in message.text for message in harness.sent())
    assert not any("@alex_old" in message.text for message in harness.sent())
    await service.discovery.react(b.id, a.id, "block")
    await harness.update(1, "/matches", username="alex_current")
    assert "Здесь появятся взаимные симпатии" in harness.sent()[-1].text
    await harness.bot.session.close()


async def test_deleting_profile_removes_fsm_telegram_id(service):
    harness = Harness(service)
    await register(harness,with_photo=True)
    await harness.update(1, "/delete")
    await harness.update(1, callback="delete:yes")
    assert await service.profiles.user_by_telegram(1) is None
    async with service.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(FSMRecord)) == 0
    await harness.bot.session.close()


async def test_registration_imports_steam_and_shows_best_candidate(service, users, steam_library):
    def steam_response(request):
        if request.url.host == "api.opendota.com":
            assert request.url.path == "/api/players/39734273"
            return httpx.Response(200, json={"rank_tier":61})
        assert request.url.host == "api.steampowered.com"
        if request.url.path == "/ISteamUser/ResolveVanityURL/v1/":
            assert request.url.params["vanityurl"] == "tester"
            return httpx.Response(200, json={"response":{"success":1, "steamid":"76561198000000001"}})
        if request.url.path == "/IPlayerService/GetRecentlyPlayedGames/v1/":
            assert request.url.params["steamid"] == "76561198000000001"
            return httpx.Response(200, json={"response":{"total_count":2, "games":[
                {"appid":570, "name":"Dota 2", "playtime_forever":90000, "playtime_2weeks":23},
                {"appid":995001, "name":"Unknown Co-op", "playtime_forever":120, "playtime_2weeks":30},
            ]}})
        assert request.url.path == "/IPlayerService/GetOwnedGames/v1/"
        assert request.url.params["steamid"] == "76561198000000001"
        assert request.url.params["include_played_free_games"] == "1"
        return httpx.Response(200, json={"response":{"game_count":2, "games":[
            {"appid":995001, "name":"Unknown Co-op", "playtime_forever":150},
            {"appid":730, "name":"Counter-Strike 2", "playtime_forever":0},
        ]}})

    broad = await users(3, game_ids=[570])
    dedicated = await users(2, game_ids=[570])
    await steam_library(broad.id, [
        {"appid":570, "playtime_forever":90000}, {"appid":730, "playtime_forever":270000},
    ])
    await steam_library(dedicated.id, [{"appid":570, "playtime_forever":72000}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(steam_response)) as client:
        steam = SteamClient("test-key", client, OpenDotaClient(client))
        harness = Harness(service, steam=steam)
        await harness.update(1, "/start")
        await harness.update(1, "Алекс")
        await harness.update(1, "25")
        await harness.update(1, callback="form:timezone:Asia/Novosibirsk")
        await harness.update(1, "Люблю командные игры")
        await harness.update(1, callback="photo:default")
        source_buttons = [button.text for row in harness.sent()[-1].reply_markup.inline_keyboard for button in row]
        assert source_buttons[:2] == ["🎮 Подключить Steam", "Перейти к играм"]
        await harness.update(1, callback="registration:steam")
        await harness.update(1, "https://steamcommunity.com/id/tester")
        assert "• Dota 2 · 1500.0 ч · Властелин I" in harness.sent()[-1].text
        assert await service.profiles.user_by_telegram(1) is None
        assert all(game.app_id != 995001 for game in await service.db.catalog())

        harness = Harness(service, steam=steam)
        await harness.update(1, "/start")
        assert "Unknown Co-op" in harness.sent()[-1].text
        await harness.update(1, callback="game:save")
        await harness.update(1, "2250")
        await harness.update(1, callback="playtime:995001:medium")
        await harness.update(1, callback="review:publish", username="alex")
        assert "Анкета опубликована" in harness.sent()[-1].text
        await harness.update(1, "/find")
        assert "Игрок 2" in harness.sent()[-1].text
        assert "• Dota 2" in harness.sent()[-1].text

    user = await service.profiles.user_by_telegram(1)
    assert user.steam_id == "76561198000000001"
    assert user.steam_import_status == "library"
    assert {game.app_id: game.minutes for game in user.games if game.imported} == {
        570: 90000, 995001: 150, 730: 0,
    }
    assert {game.app_id: game.recent_minutes for game in user.games if game.imported} == {
        570: 23, 995001: 30, 730: 0,
    }
    assert {game.app_id for game in user.games if game.selected} == {570, 995001}
    assert next(game for game in user.games if game.app_id == 570).reported_hours == 2250
    assert next(game for game in user.games if game.app_id == 995001).playtime_level == "medium"


@pytest.mark.parametrize("steam_lists_dota", [True, False])
async def test_opendota_recovers_match_time_without_lifetime_playtime(service, steam_lists_dota):
    def response(request):
        path = request.url.path
        if request.url.host == "api.opendota.com":
            if path == "/api/players/256878545":
                return httpx.Response(200, json={"rank_tier":61})
            assert path == "/api/players/256878545/totals"
            return httpx.Response(200, json=[{"field":"duration", "sum":1556196, "n":647}])
        if path == "/IPlayerService/GetRecentlyPlayedGames/v1/":
            games = [
                {"appid": 570, "name": "Dota 2", "playtime_2weeks": 90},
            ] if steam_lists_dota else []
            return httpx.Response(200, json={"response": {"total_count": len(games), "games": games}})
        assert path == "/IPlayerService/GetOwnedGames/v1/"
        return httpx.Response(200, json={"response":{"game_count":1, "games":[
            {"appid":730, "name":"Counter-Strike 2", "playtime_forever":3600},
        ]}})

    async with httpx.AsyncClient(transport=httpx.MockTransport(response)) as client:
        harness = Harness(service, steam=SteamClient("test-key", client, OpenDotaClient(client)))
        await harness.update(1, "/start")
        await harness.update(1, "Тестер")
        await harness.update(1, "25")
        await harness.update(1, callback="form:timezone:Asia/Novosibirsk")
        await harness.update(1, callback="form:bio:-")
        await harness.update(1, callback="photo:default")
        await harness.update(1, callback="registration:steam")
        await harness.update(1, "https://steamcommunity.com/profiles/76561198217144273/")
        assert "учтена оценка наигрыша по данным OpenDota" in harness.sent()[-2].text
        await harness.update(1, callback="registration:skip")
        assert "• Dota 2 (Властелин I)" in harness.photos_sent()[-1].caption
        await harness.update(1, callback="review:publish", username="test")

    from app.domain.matching import weights

    user = await service.profiles.user_by_telegram(1)
    dota = next(game for game in user.games if game.app_id == 570)
    assert dota.minutes == 0 and dota.dota_match_minutes == 45698 and dota.imported is steam_lists_dota
    assert weights(user)[570] > weights(user)[730]
    assert (await service.profiles.public_profile(user))["steam_game_count"] == (2 if steam_lists_dota else 1)
    assert (await service.profiles.public_profile(user))["games"][0] == "Dota 2 (Властелин I)"
    await service.steam.disconnect_steam(user.id)
    user = await service.profiles.user(user.id)
    assert user.game_account("steam") is None and not any(game.app_id == 570 for game in user.games)


async def test_registration_with_unavailable_steam_library_keeps_manual_games(service):
    from app.domain.steam import PublicProfile

    class Parser:
        async def fetch(self, url):
            return PublicProfile("76561198000000001", url, coverage="profile_only")

    harness = Harness(service, Parser())
    await reach_registration_avatar(harness)
    await harness.update(1, callback="photo:default")
    await harness.update(1, callback="registration:manual")
    await harness.update(1, callback="game:570")
    await harness.update(1, callback="registration:steam")
    await harness.update(1, "https://steamcommunity.com/id/tester")
    assert "Steam не предоставил список игр и часы" in harness.sent()[-2].text
    assert "Выбрано 1/10: Dota 2" in harness.sent()[-1].text


async def test_steam_link_import_and_quick_game_selection(service, users):
    from app.domain.steam import PublicProfile
    class Parser:
        async def fetch(self, url):
            assert url == "https://steamcommunity.com/id/test"
            return PublicProfile("76561198000000001", url,
                                 games=[{"appid":999991,"name":"Test Game","playtime_forever":180}],
                                 coverage="library")
    user = await users(1)
    harness = Harness(service, Parser())
    await harness.update(1, "/steam")
    assert "Пароль и API-ключ не нужны" in harness.sent()[-1].text
    await harness.update(1, "https://steamcommunity.com/id/test")
    saved = await service.profiles.user(user.id)
    assert saved.steam_id == "76561198000000001"
    assert any(game.app_id == 999991 and game.minutes == 180 for game in saved.games)
    await harness.update(1, callback="edit:games")
    await harness.update(1, "Test Game")
    await harness.update(1, callback="game:999991")
    await harness.update(1, callback="game:save")
    assert any(game.app_id == 999991 and game.selected for game in (await service.profiles.user(user.id)).games)
    await harness.bot.session.close()


async def test_photo_in_registration_and_own_profile(service):
    harness = Harness(service)
    await register(harness, with_photo=True)
    user = await service.profiles.user_by_telegram(1)
    assert user.photo_file_id == "photo-original"
    assert "photo_file_id" not in await service.profiles.public_profile(user)
    await harness.update(1,"/profile")
    photo = harness.photos_sent()[-1]
    assert photo.photo == "photo-original" and "Алекс" in photo.caption
    assert "&lt;и&gt;" in photo.caption
    await harness.bot.session.close()


async def test_photo_replace_remove_and_game_edit_preserves_photo(service, users):
    user = await users(1)
    harness = Harness(service)
    await harness.update(1,"/photo")
    await harness.update(1,photos=photo_sizes("first-photo"))
    assert await service.profiles.photo_file(user.id) == "first-photo"
    await harness.update(1,"/photo")
    await harness.update(1,photos=photo_sizes("second-photo"))
    assert await service.profiles.photo_file(user.id) == "second-photo"
    await harness.update(1, callback="edit:games")
    await harness.update(1,callback="game:save")
    assert await service.profiles.photo_file(user.id) == "second-photo"
    await harness.update(1,"/photo")
    await harness.update(1,callback="photo:remove")
    assert await service.profiles.photo_file(user.id) is None
    assert "Фото удалено" in harness.sent()[-1].text
    await harness.update(1,"/profile")
    assert "Игрок 1" in harness.sent()[-1].text
    await harness.bot.session.close()


async def test_discovery_and_matches_show_profile_photo(service, users):
    bio = "Ищу компанию для коопа. " + "я" * 250
    a,b = await users(1),await users(2, bio=bio)
    await service.profiles.set_photo(b.id,"peer-photo")
    harness = Harness(service)
    await harness.update(1,"/find")
    card = harness.photos_sent()[-1]
    assert card.photo == "peer-photo"
    assert card.caption.index("<b>Игрок 2</b> (UTC+7)") < card.caption.index("• Terraria")
    assert card.caption.index("• Terraria") < card.caption.index("<b>🤝 Общие игры</b>")
    assert card.caption.index("<b>🤝 Общие игры</b>") < card.caption.index("<b>О себе</b>")
    assert bio in card.caption
    assert all(button.text != "Подробнее" for row in card.reply_markup.inline_keyboard for button in row)
    assert [button.callback_data for button in card.reply_markup.inline_keyboard[-1]] == [
        f"react:like:{b.id}", f"react:skip:{b.id}",
    ]
    await service.discovery.feed(b.id)
    await service.discovery.react(a.id,b.id,"like")
    await service.discovery.react(b.id,a.id,"like")
    await harness.update(1,"/matches")
    assert len(harness.photos_sent()) == 2
    assert harness.photos_sent()[-1].photo == "peer-photo"
    await harness.bot.session.close()


async def test_discovery_shows_shared_games_beyond_profile_highlights(service, users, steam_library):
    viewer = await users(1, game_ids=[620])
    peer = await users(2, game_ids=[620])
    unrelated = await users(3, game_ids=[105600])
    shared = [{"appid": 620, "playtime_forever": 18000}, {"appid": 550, "playtime_forever": 6000}]
    await steam_library(viewer.id, shared)
    await steam_library(peer.id, shared + [
        {"appid": app_id, "playtime_forever": 24000, "playtime_2weeks": 600}
        for app_id in [440, 105600, 548430, 1245620, 3241660]
    ])

    harness = Harness(service)
    await harness.update(1, "/find")
    card = harness.sent()[-1].text
    highlights, common = card.split("<b>🤝 Общие игры</b>\n")
    assert peer.name in highlights and "Portal 2" not in highlights and "Left 4 Dead 2" not in highlights
    assert common == "Portal 2 · Left 4 Dead 2"

    await harness.update(1, callback=f"react:skip:{peer.id}", card_text=card)
    next_card = [call for call in harness.session.calls if isinstance(call, EditMessageText)][-1].text
    assert unrelated.name in next_card and "Общие игры" not in next_card
    await harness.bot.session.close()


async def test_photo_draft_survives_restart_before_registration_save(service):
    harness = Harness(service)
    await reach_registration_avatar(harness)
    await harness.update(1, callback="photo:upload")
    await harness.update(1, photos=photo_sizes("draft-photo"))
    restarted = Harness(service)
    await restarted.update(1, "/start")
    await restarted.update(1, callback="registration:manual")
    await restarted.update(1, callback="game:105600")
    await restarted.update(1, callback="game:save")
    await skip_playtime(restarted)
    assert restarted.photos_sent()[-1].photo == "draft-photo"
    assert await service.profiles.user_by_telegram(1) is None
    await restarted.update(1, callback="review:publish")
    assert (await service.profiles.user_by_telegram(1)).photo_file_id == "draft-photo"
    await harness.bot.session.close()
    await restarted.bot.session.close()


async def test_oversize_and_document_photo_rejected_without_changes(service,users):
    user = await users(1)
    await service.profiles.set_photo(user.id,"keep-this-photo")
    harness = Harness(service)
    await harness.update(1,"/photo")
    await harness.update(1,photos=photo_sizes("too-large",11*1024*1024))
    assert "слишком большое" in harness.sent()[-1].text
    await harness.update(1,document=Document(file_id="image-document",file_unique_id="doc",
                                           mime_type="image/jpeg",file_name="image.jpg"))
    assert "обычное фото" in harness.sent()[-1].text
    assert await service.profiles.photo_file(user.id) == "keep-this-photo"
    await harness.bot.session.close()


async def test_long_caption_split_preserves_bio_and_actions(service,users):
    from app.persistence.models import Game
    games = [game.app_id for game in await service.db.catalog()][:10]
    async with service.db.session.begin() as session:
        for index,app_id in enumerate(games):
            (await session.get(Game,app_id)).name = f"Игра {index} " + "🎮"*40
    await users(1,game_ids=games,bio="я"*500)
    peer = await users(2,game_ids=games,bio="я"*500)
    await service.profiles.set_photo(peer.id,"long-card-photo")
    harness = Harness(service)
    await harness.update(1,"/find")
    photo = harness.photos_sent()[-1]
    assert len(photo.caption.encode("utf-16-le"))//2 <= 1024
    assert "я"*500 not in photo.caption
    card = harness.sent()[-1]
    assert "я"*500 in card.text
    assert [button.callback_data for button in card.reply_markup.inline_keyboard[-1]] == [
        f"react:like:{peer.id}", f"react:skip:{peer.id}",
    ]
    await harness.bot.session.close()


async def test_unavailable_telegram_photo_falls_back_to_text(service,users):
    user = await users(1)
    await service.profiles.set_photo(user.id,"stale-photo")
    harness = Harness(service)
    harness.session.fail_photos = True
    await harness.update(1,"/profile")
    assert "Игрок 1" in harness.sent()[-1].text
    assert await service.profiles.photo_file(user.id) == "stale-photo"
    await harness.bot.session.close()


async def test_unknown_callback_prompts_to_reopen_the_menu(service, users):
    await users(1)
    harness = Harness(service)
    await harness.update(1, callback="removed:callback")
    answer = next(call for call in harness.session.calls if isinstance(call, AnswerCallbackQuery))
    assert "Эта кнопка устарела" in answer.text
    await harness.bot.session.close()


async def test_imported_recent_games_are_shown_and_manual_favorites_preserved(service,users):
    from app.domain.steam import PublicProfile
    class Parser:
        calls = 0
        async def fetch(self,url):
            self.calls += 1
            return PublicProfile("76561198000000001",url,games=[
                {"appid":105600,"name":"Terraria","playtime_2weeks":60},
                {"appid":548430,"name":"Deep Rock Galactic","playtime_2weeks":120},
                {"appid":570,"name":"Dota 2","playtime_2weeks":180},
            ],coverage="recent")
    user = await users(1,game_ids=[1245620])
    parser = Parser()
    harness = Harness(service,parser)
    await harness.update(1,"/steam")
    await harness.update(1,"https://steamcommunity.com/id/test")
    await harness.update(1,"/profile")
    text = harness.sent()[-1].text
    assert all(name in text for name in ["Terraria","Deep Rock Galactic","Dota 2"])
    assert "ELDEN RING" in text.split("Выбраны вручную")[1]
    profile = await service.profiles.public_profile(await service.profiles.user(user.id))
    assert profile["steam_game_count"] == 3
    assert len(profile["games"]) == 3
    assert profile["game_ids"] == [1245620]
    await harness.update(1,callback="steam:sync")
    cached = harness.sent()[-1].text
    assert "недавние игры: 3" in cached and "Полная библиотека не получена" in cached
    assert "Библиотека уже обновлена" not in cached
    assert parser.calls == 1
    await harness.bot.session.close()


async def test_failed_library_check_has_honest_status_and_short_retry(service,users):
    from datetime import timedelta

    from app.domain.steam import PublicProfile
    from app.persistence.models import User, utcnow
    class Parser:
        calls = 0
        async def fetch(self,url):
            self.calls += 1
            return PublicProfile("76561198000000001",url,coverage="profile_only")
    user = await users(1)
    parser = Parser()
    harness = Harness(service,parser)
    await harness.update(1,"/steam")
    await harness.update(1,"https://steamcommunity.com/id/test")
    assert "не загрузила список игр" in harness.sent()[-1].text
    await harness.update(1,callback="steam:sync")
    assert "не загрузила список игр" in harness.sent()[-1].text
    assert "через 1 мин" in harness.sent()[-1].text
    assert "Библиотека уже обновлена" not in harness.sent()[-1].text
    assert parser.calls == 1
    async with service.db.session.begin() as session:
        (await session.get(User, user.id)).game_account("steam").checked_at = utcnow() - timedelta(seconds=61)
    await harness.update(1,callback="steam:sync")
    assert parser.calls == 2
    await harness.bot.session.close()


async def test_test_gallery_shows_pinterest_photos_and_no_fake_match(service,users):
    from app.persistence.models import Match
    from app.services.fixtures import seed_test_profiles
    user = await users(1)
    await seed_test_profiles(service)
    harness = Harness(service)
    await harness.update(1,"/test")
    first = harness.photos_sent()[-1]
    assert isinstance(first.photo,FSInputFile)
    assert "ДЕМО-ПРОФИЛЬ БОТА" not in first.caption and "Источник фото" not in first.caption
    like = next(button.callback_data for row in first.reply_markup.inline_keyboard for button in row
                if button.callback_data and button.callback_data.startswith("testreact:like:"))
    target_id = int(like.split(":")[-1])
    assert await service.profiles.photo_file(target_id) == "uploaded-test-photo"
    await harness.update(1,callback=like)
    assert any("Тестовый лайк" in message.text for message in harness.sent())
    assert len(harness.photos_sent()) == 2
    assert all(method.chat_id == user.telegram_id for method in harness.sent()+harness.photos_sent())
    async with service.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(Match)) == 0
    await harness.update(1,callback="test:restart")
    assert harness.photos_sent()[-1].photo == "uploaded-test-photo"
    await harness.bot.session.close()


async def test_static_test_profiles_appear_in_regular_search_without_answers(service,users):
    from app.persistence.models import Match
    from app.services.fixtures import seed_test_profiles
    user = await users(1)
    await seed_test_profiles(service)
    harness = Harness(service)
    await harness.update(1,"/find")
    card = harness.photos_sent()[-1]
    assert "ДЕМО-ПРОФИЛЬ БОТА" not in card.caption and "Источник фото" not in card.caption
    assert "Анкета вымышлена" not in card.caption
    callback = next(button.callback_data for row in card.reply_markup.inline_keyboard for button in row
                    if button.callback_data.startswith("react:like:"))
    assert not any(button.callback_data.startswith("react:report:")
                   for row in card.reply_markup.inline_keyboard for button in row)
    await harness.update(1,callback=callback,card_photo=True)
    replacement = next(call for call in harness.session.calls if isinstance(call, EditMessageMedia))
    assert len(harness.photos_sent()) == 1 and "ДЕМО-ПРОФИЛЬ БОТА" not in replacement.media.caption
    assert not any("Тестовый лайк" in message.text for message in harness.sent())
    assert all(message.chat_id == user.telegram_id for message in harness.sent()+harness.photos_sent())
    async with service.db.session() as session:
        assert await session.scalar(select(func.count()).select_from(Match)) == 0
    await harness.bot.session.close()


async def test_edit_one_field_preserves_profile_and_steam_games(service, users, steam_library):
    user = await users(1, bio="Старый текст")
    await service.profiles.set_photo(user.id, "original-photo")
    await steam_library(user.id, [{"appid":730, "name":"Counter-Strike 2", "playtime_forever":40}])
    harness = Harness(service)
    await harness.update(1, "/edit", username="alex")
    assert "Что хочешь изменить?" in harness.sent()[-1].text
    await harness.update(1, callback="edit:bio", username="alex")
    await harness.update(1, "Новый текст", username="alex")
    updated = await service.profiles.public_profile(await service.profiles.user(user.id))
    assert updated["bio"] == "Новый текст" and updated["age"] == user.age
    assert set(updated["game_ids"]) == {105600, 548430}
    assert updated["games"] == ["Counter-Strike 2"]
    assert await service.profiles.photo_file(user.id) == "original-photo"
    await harness.bot.session.close()


async def test_registration_goes_back_and_publishes_with_default_avatar(service):
    harness = Harness(service)
    await harness.update(1, "/start")
    await harness.update(1, "Алекс")
    await harness.update(1, "25")
    await harness.update(1, callback="form:back")
    await harness.update(1, "26")
    await harness.update(1, callback="form:timezone:Asia/Novosibirsk")
    await harness.update(1, callback="form:bio:-")
    await harness.update(1, callback="photo:default")
    await harness.update(1, callback="form:back")
    assert "Выбери аватар" in harness.sent()[-1].text
    await harness.update(1, callback="form:back")
    assert "Расскажи о себе" in harness.sent()[-1].text
    await harness.update(1, callback="form:bio:-")
    await harness.update(1, callback="photo:default")
    await harness.update(1, callback="registration:manual")
    await harness.update(1, callback="game:105600")
    await harness.update(1, callback="game:save")
    await skip_playtime(harness)
    caption = harness.photos_sent()[-1].caption
    assert "<b>Алекс</b> (UTC+7)" in caption and "@username" in caption and "/privacy" in caption
    assert await service.profiles.user_by_telegram(1) is None
    await harness.update(1, callback="review:publish")
    saved = await service.profiles.user_by_telegram(1)
    assert saved.age == 26 and saved.bio == "" and saved.photo_file_id is None and saved.use_default_avatar
    assert not saved.schedule_set
    assert saved.share_username and saved.username is None
    assert "добавь @username" in harness.sent()[-1].text
    await harness.bot.session.close()


async def test_skip_replaces_card_and_undo_restores_it_from_empty_feed(service, users):
    viewer, peer = await users(1), await users(2)
    harness = Harness(service)
    await harness.update(1, "/find")
    first_card = harness.sent()[-1].text
    await harness.update(1, callback=f"react:skip:{peer.id}", card_text=first_card, card_id=20)
    edits = [call for call in harness.session.calls if isinstance(call, EditMessageText)]
    assert edits[-1].message_id == 20 and "Новых подходящих анкет пока нет" in edits[-1].text
    options = {button.callback_data for row in edits[-1].reply_markup.inline_keyboard for button in row}
    assert {"feed:undo", "feed:alert_on", "edit:age_range", "edit:games"} <= options
    await harness.update(1, callback="feed:undo", card_text=edits[-1].text, card_id=20)
    restored = [call for call in harness.session.calls if isinstance(call, EditMessageText)][-1]
    assert restored.message_id == 20 and peer.name in restored.text
    assert len(harness.sent()) == 1
    assert await service.discovery.undo_skip(viewer.id) is None
    await harness.bot.session.close()


async def test_play_now_filters_old_steam_library_and_keeps_mutual_filters(service, users, steam_library):
    viewer = await users(1)
    unrelated = await users(2)
    await steam_library(unrelated.id, [{"appid":730, "playtime_forever":9999}])
    candidate = await users(3, game_ids=[730])
    incompatible = await users(4, game_ids=[730], age_min=40)
    await service.discovery.set_current_game(candidate.id, 730)
    harness = Harness(service)
    await harness.update(1, "/play")
    await harness.update(1, "Counter")
    await harness.update(1, callback="focus:game:730", card_text="Выбери игру")
    focused_card = [call for call in harness.session.calls if isinstance(call, EditMessageText)][-1]
    assert "Тоже ищет компанию" in focused_card.text
    assert "по твоему времени" in focused_card.text
    assert candidate.name in focused_card.text
    result_ids = [row["profile"]["id"] for row in await service.discovery.feed(viewer.id, record_impressions=False)]
    assert result_ids == [candidate.id] and incompatible.id not in result_ids
    await harness.update(1, callback="focus:clear", card_text=focused_card.text)
    assert service.discovery.current_game(await service.profiles.user(viewer.id)) is None
    assert unrelated.id in [row["profile"]["id"] for row in await service.discovery.feed(viewer.id, record_impressions=False)]
    await harness.bot.session.close()


async def test_empty_feed_alert_waits_for_a_real_candidate_and_only_sends_once(service, users):
    from app.services.fixtures import seed_test_profiles

    viewer = await users(1)
    harness = Harness(service)
    await harness.update(1, "/find")
    await harness.update(1, callback="feed:alert_on", card_text=harness.sent()[-1].text)
    await seed_test_profiles(service)
    before = len(harness.sent())
    await deliver_profile_alerts(harness.bot, service.discovery)
    assert len(harness.sent()) == before
    assert (await service.profiles.user(viewer.id)).notify_new_profiles
    await users(2)
    await gather(
        deliver_profile_alerts(harness.bot, service.discovery),
        deliver_profile_alerts(harness.bot, Services(service.db).discovery),
    )
    assert len(harness.sent()) == before + 1 and "появилась подходящая анкета" in harness.sent()[-1].text
    assert not (await service.profiles.user(viewer.id)).notify_new_profiles
    await harness.bot.session.close()
