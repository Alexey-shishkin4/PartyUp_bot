import json
from hashlib import sha256

from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from app.config import ROOT
from app.domain.game_media import rank_entry
from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from app.domain.party_search import GAME_IDS
from app.miniapp import create_web_app

MEDIA = ROOT / "static/miniapp/game-media"


def media_index():
    return json.loads((MEDIA / "index.js").read_text(encoding="utf-8").split(" = ", 1)[1].strip().removesuffix(";"))


def test_game_media_uses_stable_ids_and_versioned_local_files():
    manifest = media_index()
    assert set(map(int, manifest["game"])) == set(GAME_IDS)
    assert {"steam", "psn", "xbox", "riot", "faceit", "iodid", "ugi"} <= set(manifest["platform"])
    files = {filename for group in manifest.values() for filename in group.values()}
    provenance = json.loads((MEDIA / "sources.json").read_text(encoding="utf-8"))
    assert set(provenance) == files
    for filename in files:
        path = MEDIA / filename
        assert filename.split(".")[1] == sha256(path.read_bytes()).hexdigest()[:12]
        if path.suffix == ".webp":
            with Image.open(path) as image:
                assert image.format == "WEBP" and max(image.size) <= 72
                image.load()
    for game, text, key in [
        (730, "FACEIT 10", "10"),
        (VALORANT_GAME_ID, "Platinum 3", "platinum-3"),
        (LEAGUE_GAME_ID, "Emerald III", "emerald"),
        (570, "Властелин I", "6"),
        (FORTNITE_GAME_ID, "Champion II", "champion-ii"),
        (578080, "Gold 4", "gold-4"),
        (578080, "Crystal II", "crystal"),
        (578080, "Survivor", "survivor"),
        (1422450, "Eternus 6", "11"),
    ]:
        assert rank_entry(game, text) == {"id": key, "label": text}
        assert f"{game}:{key}" in manifest["rank"]
    assert rank_entry(730, None) is None
    assert rank_entry(730, "Gold 4") == {"id": None, "label": "Gold 4"}
    assert rank_entry(1172470, "Platinum 3") == {"id": None, "label": "Platinum 3"}


async def test_only_versioned_game_images_have_immutable_cache():
    async with TestClient(TestServer(create_web_app())) as client:
        base = "/static/miniapp/game-media/"
        for file in (media_index()["rank"]["730:10"], media_index()["platform"]["steam"]):
            response = await client.get(base + file)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
            assert response.content_type.startswith("image/")
            assert await response.read()
            cached = await client.get(base + file, headers={"If-None-Match": response.headers["ETag"]})
            assert cached.status == 304 and "immutable" in cached.headers["Cache-Control"]
        for path in ("/miniapp/demo", base + "index.js", base + "rank-missing.123456abcdef.webp"):
            assert (await client.get(path)).headers["Cache-Control"] == "no-store"
