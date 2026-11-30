from datetime import datetime
from types import SimpleNamespace

import pytest
from requests import Session

from app.domain.errors import DomainError
from app.integrations.psn import PsnClient


async def test_psn_resolves_online_id_and_follows_next_offset(monkeypatch):
    profiles, requests = [], []
    pages = {
        0: {
            "titles": [{
                "titleId": "PPSA00001", "name": "First", "category": "ps5_native_game",
                "playDuration": "PT2H3M4S", "lastPlayedDateTime": "2026-11-30T21:30:00+03:00",
            }],
            "nextOffset": 200,
        },
        200: {"titles": [
            {"titleId": "CUSA00002", "name": "Second", "playDuration": "PT0S"},
            {"titleId": "CUSA00003", "name": "Third"},
        ]},
    }

    def user(online_id):
        profiles.append(online_id)
        return SimpleNamespace(account_id="1234", online_id="PlayerPS")

    def get(*, url, params, allow_redirects):
        requests.append((url, params))
        assert not allow_redirects
        return SimpleNamespace(json=lambda: pages[params["offset"]])

    with Session() as session:
        fake = SimpleNamespace(
            user=user,
            authenticator=SimpleNamespace(get=get, request_builder=SimpleNamespace(session=session)),
        )
        monkeypatch.setattr("app.integrations.psn.PSNAWP", lambda _: fake)
        psn = PsnClient("test-npsso")
        profile = await psn.fetch("playerps")
        assert profile.account_id == "1234" and profile.online_id == "PlayerPS"
        assert [title.playtime_seconds for title in profile.titles] == [7384, 0, None]
        assert profile.titles[0].last_played == datetime(2026, 11, 30, 18, 30)
        assert profile.titles[0].category == "ps5_native_game"
        await psn.fetch(profile.online_id, account_id=profile.account_id)
        assert profiles == ["playerps"]
        assert requests == [
            ("https://m.np.playstation.com/api/gamelist/v2/users/1234/titles", {"limit": 200, "offset": offset})
            for offset in (0, 200, 0, 200)
        ]

        pages[200]["nextOffset"] = 200
        with pytest.raises(DomainError, match="временно"):
            await psn.fetch(profile.online_id, account_id=profile.account_id)
