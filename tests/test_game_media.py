import json
from hashlib import sha256
from mimetypes import MimeTypes
from xml.etree import ElementTree

from aiohttp import web_fileresponse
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
    assert set(manifest["platform"]) == {"steam", "psn", "xbox", "riot", "faceit", "discord", "telegram"}
    files = {filename for group in manifest.values() for filename in group.values()}
    provenance = json.loads((MEDIA / "sources.json").read_text(encoding="utf-8"))
    assert set(provenance) == files
    assert {file.name for file in MEDIA.iterdir() if file.suffix in {".svg", ".webp", ".png"}} == files
    for filename in files:
        path = MEDIA / filename
        assert filename.split(".")[1] == sha256(path.read_bytes()).hexdigest()[:12]
        if path.suffix == ".webp":
            with Image.open(path) as image:
                assert image.format == "WEBP" and max(image.size) <= 72
                image.load()
        if path.suffix == ".png":
            assert filename == manifest["rank"][f"{VALORANT_GAME_ID}:radiant"]
            with Image.open(path) as image:
                assert image.format == "PNG" and image.size == (927, 1342)
                image.verify()
    for game, text, key in [
        (730, "FACEIT 10", "10"),
        (VALORANT_GAME_ID, "Platinum 3", "platinum-3"),
        (VALORANT_GAME_ID, "Radiant", "radiant"),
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
    pubg = manifest["rank"]
    assert pubg["578080:gold-1"] == pubg["578080:gold-5"] == pubg["578080:gold"]
    assert rank_entry(578080, "Gold V") == {"id": "gold-5", "label": "Gold V"}
    for game, tier in ((VALORANT_GAME_ID, "gold-"), (FORTNITE_GAME_ID, "gold-")):
        divisions = ("1", "2", "3") if game == VALORANT_GAME_ID else ("i", "ii", "iii")
        assert len({manifest["rank"][f"{game}:{tier}{division}"] for division in divisions}) == 3
    fortnite = {
        key.split(":", 1)[1]: file for key, file in manifest["rank"].items() if key.startswith(f"{FORTNITE_GAME_ID}:")
    }
    assert len(fortnite) == 23
    assert all("%28Small%29" in provenance[file]["url"] for file in fortnite.values())
    for tier in ("Elite", "Champion"):
        assert tier.lower() not in fortnite
        assert rank_entry(FORTNITE_GAME_ID, tier) == {"id": None, "label": tier}
        assert len({fortnite[f"{tier.lower()}-{division}"] for division in ("i", "ii", "iii")}) == 3
    assert rank_entry(730, None) is None
    assert rank_entry(730, "Gold 4") == {"id": None, "label": "Gold 4"}
    assert rank_entry(1172470, "Platinum 3") == {"id": None, "label": "Platinum 3"}


def test_selected_game_and_rank_icons_have_transparent_backgrounds():
    manifest = media_index()
    files = {manifest["game"][game] for game in ("440", "570", "730", "105600", "230410", "252490", "892970", "1422450")}
    files.update(file for rank, file in manifest["rank"].items() if rank.startswith("578080:"))
    for filename in files:
        with Image.open(MEDIA / filename) as image:
            alpha = image.getchannel("A")
            assert alpha.getextrema() == (0, 255), filename
            width, height = alpha.size
            assert all(alpha.getpixel(point) <= 8 for point in (
                (0, 0), (0, height - 1), (width - 1, 0), (width - 1, height - 1),
            )), filename
    with Image.open(MEDIA / manifest["game"]["570"]) as image:
        red, green, blue, opacity = image.getpixel((image.width // 2, image.height // 2))
        assert max(red, green, blue) < 32 and opacity > 220


def test_color_platform_logos_use_flat_brand_colors():
    manifest = media_index()["platform"]
    for platform, color in (("xbox", "#107C10"), ("discord", "#5865F2"), ("telegram", "#26A5E4")):
        logo = ElementTree.parse(MEDIA / manifest[platform]).getroot()
        assert logo.get("fill") == color
        assert {element.tag.split("}")[-1] for element in logo.iter()} <= {"svg", "title", "path"}


async def test_only_versioned_game_images_have_immutable_cache(monkeypatch):
    mime_types = MimeTypes()
    for extensions in mime_types.types_map:
        extensions.pop(".webp", None)
    monkeypatch.setattr(web_fileresponse, "CONTENT_TYPES", mime_types)
    async with TestClient(TestServer(create_web_app())) as client:
        base = "/static/miniapp/game-media/"
        manifest = media_index()
        examples = {
            manifest["rank"]["730:10"]: "image/webp",
            manifest["platform"]["steam"]: "image/svg+xml",
            manifest["rank"][f"{VALORANT_GAME_ID}:radiant"]: "image/png",
        }
        for file, content_type in examples.items():
            response = await client.get(base + file)
            assert response.status == 200
            assert response.headers["Cache-Control"] == "public, max-age=31536000, immutable"
            assert response.content_type == content_type
            assert await response.read() == (MEDIA / file).read_bytes()
            cached = await client.get(base + file, headers={"If-None-Match": response.headers["ETag"]})
            assert cached.status == 304 and "immutable" in cached.headers["Cache-Control"]
        for path in ("/miniapp/demo", base + "index.js", base + "rank-missing.123456abcdef.webp"):
            assert (await client.get(path)).headers["Cache-Control"] == "no-store"
