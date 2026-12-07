from dataclasses import replace
from datetime import datetime, timedelta
import json
from types import SimpleNamespace

import httpx

from app.integrations.xbox import XboxClient
from app.services.game_accounts import GameAccounts


class Auth:
    async def authorization(self):
        return "XBL3.0 x=fake;fake-token"


async def test_initial_and_incremental_xbox_import(provider_telemetry):
    played = "2026-11-24T15:00:00Z"
    calls = []
    titles = [
        {"titleId": i, "name": f"Game {i}", "type": "Game", "devices": ["XboxOne"], "titleHistory": {
            "lastTimePlayed": played,
        }}
        for i in range(1, 302)
    ]

    def handle(request):
        assert request.headers["Authorization"] == "XBL3.0 x=fake;fake-token"
        if request.url.host == "profile.xboxlive.com":
            assert request.url.raw_path.startswith(b"/users/gt(Player%231234)/")
            calls.append("profile")
            return httpx.Response(200, json={"profileUsers": [{"id": "123"}]})
        if request.url.host == "titlehub.xboxlive.com":
            assert request.url.path.endswith("/decoration/scid")
            assert request.url.params["maxItems"] == "5000"
            calls.append("history")
            return httpx.Response(200, json={"titles": titles})
        assert request.url.host == "userstats.xboxlive.com"
        assert request.headers["x-xbl-contract-version"] == "2"
        body = json.loads(request.content)
        assert body["xuids"] == ["123"]
        ids = [int(stat["titleId"]) for stat in body["stats"]]
        calls.append(ids)
        return httpx.Response(200, json={"statlistscollection": [{
            "arrangebyfield": "xuid", "arrangebyfieldid": "123", "stats": [
                {"titleid": str(i), "name": "MinutesPlayed", "value": "0" if i == 1 else "42"}
                for i in ids if i not in range(2, 28)
            ],
        }]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as http:
        client = XboxClient(http, Auth())
        fetch = GameAccounts(SimpleNamespace(protection=None), xbox=client.fetch).fetchers["xbox"]
        first = await fetch("Player#1234")
        assert calls == ["profile", "history", list(range(1, 301)), [301], list(range(2, 27)), [27]]
        by_id = {title.title_id: title for title in first.titles}
        assert by_id[1].minutes == 0 and by_id[2].minutes is None
        assert by_id[2].minutes_retry_at > first.checked_at
        assert by_id[301].platforms == ["XboxOne"]

        calls.clear()
        titles[0]["titleHistory"]["lastTimePlayed"] = "2026-11-25T15:00:00Z"
        titles.append({"titleId": 302, "name": "New game"})
        by_id[2] = replace(by_id[2], minutes_retry_at=datetime.now() - timedelta(days=2))
        await fetch(first.gamertag, xuid=first.xuid, previous=by_id.values())
        assert calls == ["history", [1, 2, 302], [2]]
    sample = provider_telemetry.registry.get_sample_value
    assert sample("alttab_provider_imports_total", {"provider": "xbox", "operation": "sync", "outcome": "partial"}) == 2
    assert sample("alttab_provider_requests_total", {"provider": "xbox", "operation": "minutes", "status": "2xx",
                                                    "outcome": "ok"}) == 6
