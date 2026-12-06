import asyncio
from datetime import datetime
from threading import Event
from time import monotonic
from types import SimpleNamespace

import pytest
from requests import Request, Response, Session
from requests.adapters import HTTPAdapter

from app.domain.errors import DomainError
from app.integrations.http import RejectedBody
from app.integrations.psn import PsnAdapter, PsnClient, PsnImport
from app.overload import ProviderTimeout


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
        psn.close()


@pytest.mark.parametrize("cancel", [False, True])
async def test_psn_deadline_or_cancellation_does_not_queue_another_worker(monkeypatch, cancel):
    client = PsnClient("test", timeout=.05 if not cancel else 2)
    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), Event()
    calls = []

    def wait_in_sdk(online_id, account_id):
        calls.append(online_id)
        if online_id == "first":
            loop.call_soon_threadsafe(entered.set)
            assert release.wait(5)
        return online_id

    monkeypatch.setattr(client, "load", wait_in_sdk)
    first = asyncio.create_task(client.fetch("first"))
    try:
        await asyncio.wait_for(entered.wait(), 2)
        future = client.pending
        if cancel:
            first.cancel()
        with pytest.raises(asyncio.CancelledError if cancel else ProviderTimeout):
            await first
        assert client.current_import.stopped.is_set()
        with pytest.raises(DomainError, match="ещё выполняется"):
            await client.fetch("second")
        assert calls == ["first"] and not future.done()
        release.set()
        assert await asyncio.wait_for(asyncio.shield(future), 2) == "first"
        assert await client.fetch("third") == "third"
    finally:
        release.set()
        client.close()


def test_psn_adapter_limits_cumulative_body_and_preserves_connection_cleanup(monkeypatch):
    class Raw:
        def __init__(self):
            self.chunks = iter((b'{"ok":', b'true}'))
            self.released = False

        def read1(self, size, *, decode_content):
            assert not decode_content and size > 0
            return next(self.chunks, b"")

        def close(self):
            self.released = True

        release_conn = close

    raw = []

    def send(self, request, **kwargs):
        assert kwargs["stream"] and 0 < kwargs["timeout"].total < 5
        assert request.headers["Accept-Encoding"] == "gzip, identity"
        response = Response()
        response.status_code = 200
        response.raw = Raw()
        raw.append(response.raw)
        return response

    monkeypatch.setattr(HTTPAdapter, "send", send)
    job = PsnImport(monotonic() + 5, budget=20)
    adapter = PsnAdapter(SimpleNamespace(current_import=job))
    request = Request("GET", "https://example.test/data").prepare()
    try:
        assert adapter.send(request).json() == {"ok": True}
        assert job.budget == 9
        with pytest.raises(RejectedBody, match="response_too_large"):
            adapter.send(request)
        assert all(stream.released for stream in raw)
    finally:
        adapter.close()
