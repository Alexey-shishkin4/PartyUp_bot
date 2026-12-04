"""Refresh Mini App artwork offline. Run from the repo root with python -m scripts.import_game_media."""

import argparse
import html
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from urllib.parse import unquote, urljoin
from xml.etree import ElementTree
from zipfile import ZipFile

import requests
from PIL import Image

from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from app.domain.party_search import GAME_IDS


DESTINATION = Path(__file__).resolve().parents[1] / "static/miniapp/game-media"
FORTNITE_WIKI = "https://fortnite.weirdgloop.org"
LOL_EMBLEMS = "https://static.developer.riotgames.com/docs/lol/ranked-emblems-latest.zip"
VALORANT_LOGOS = (
    "https://www.riotgames.com/darkroom/original/"
    "529d413f0d04b52fa43ac4e0afae762a:5079209ca6c46089fe07ff56ed1cf3d1/valorant-logos.zip"
)
PUBG = "https://raw.githubusercontent.com/pubg/api-assets/master/Assets"
PUBG_TIER_REVAMP = "https://wstatic-prod-boc.krafton.com/common/news/20250609/2x11kbHl.jpg"
DOTA = "https://raw.githubusercontent.com/odota/web/master/public/assets/images/dota2/rank_icons"
SIMPLE = "https://cdn.simpleicons.org/"
PLATFORMS = {
    "steam": SIMPLE + "steam",
    "xbox": "https://www.xbox.com/favicon.ico",
    "psn": SIMPLE + "playstation",
    "riot": SIMPLE + "riotgames",
    "faceit": SIMPLE + "faceit",
    "epic": SIMPLE + "epicgames",
    "opgg": "https://meta-static.op.gg/logo/image/ee268d7ac837e875eaf2c038cad3552b.png",
    "opendota": "https://www.opendota.com/assets/images/logo.png",
    "iodid": "https://www.iodid.xyz/favicon.png",
    "ugi": "https://api.ugilabs.com/assets/apple-touch-icon.png?v=4",
    "wok": "https://woksteamapi.com/favicon.svg",
    "deadlock-api": "https://deadlock-api.com/favicon.webp",
    "fortnite-api": "https://fortnite-api.com/assets/img/logo_128.png?v=2026",
    "api-fortnite": "https://www.api-fortnite.com/favicon.ico?favicon.0x-fi8utzeoay.ico",
    "pubg-api": (
        "https://d16ehlcspsm2m.cloudfront.net/0.0.43/assets/pubg/"
        "favicon-d690c6bc4b10434525fdf6976f184a3456f3885a3c6033925e6b3259a3a48090.png"
    ),
}
SVG_NS = "http://www.w3.org/2000/svg"
SVG_TAGS = {"svg", "g", "title", "desc", "path", "circle", "rect", "ellipse", "line", "polyline", "polygon"}
SVG_ATTRIBUTES = {
    "viewBox", "width", "height", "role", "fill", "fill-rule", "clip-rule", "opacity", "transform", "d",
    "stroke", "stroke-width", "stroke-linejoin", "stroke-linecap", "stroke-miterlimit",
    "x", "y", "x1", "x2", "y1", "y2", "rx", "ry", "cx", "cy", "r", "points",
}


@dataclass(frozen=True)
class Source:
    kind: str
    key: str
    url: str
    member: str | None = None
    alternatives: tuple[str, ...] = ()
    crop: tuple[int, int, int, int] | None = None


def fetch(url, *, direct):
    with requests.Session() as session:
        session.trust_env = not direct
        response = session.get(url, timeout=(8, 45))
        response.raise_for_status()
        return response.content


def steam_icon(app_id, download):
    metadata = json.loads(download(f"https://api.steamcmd.net/v1/info/{app_id}"))
    icon = metadata["data"][str(app_id)]["common"]["icon"]
    if not re.fullmatch(r"[0-9a-f]{40}", icon):
        raise ValueError(f"Invalid Steam icon hash for {app_id}")
    community = f"{app_id}/{icon}.jpg"
    return Source(
        "game", str(app_id),
        f"https://shared.fastly.steamstatic.com/community_assets/images/apps/{community}",
        alternatives=(
            f"https://cdn.fastly.steamstatic.com/steamcommunity/public/images/apps/{community}",
            f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/capsule_184x69.jpg",
        ),
    )


def fortnite_badges(download):
    raw = download(FORTNITE_WIKI + "/w/Ranked").decode()
    badges = {}
    for path in re.findall(r'(/images/thumb/[^"\s]+/100px-[^"\s]+_-_Rank_-_Fortnite\.png[^"\s]*)', raw):
        title = unquote(path.split("/")[3])
        matched = re.fullmatch(r"(.+?)(?:_\(v(\d+)\.(\d+)\))?_-_Rank_-_Fortnite\.png", title)
        if not matched:
            continue
        name, major, minor = matched.groups()
        key = name.casefold().replace("_", "-")
        if key == "unranked":
            continue
        version = (int(major or 0), int(minor or 0))
        if key not in badges or version > badges[key][0]:
            badges[key] = version, urljoin(FORTNITE_WIKI, html.unescape(path))
    expected = {f"{tier}-{division}" for tier in
                ("bronze", "silver", "gold", "platinum", "diamond", "elite", "champion")
                for division in ("i", "ii", "iii")} | {"unreal", "unreal-legend"}
    if expected - badges.keys():
        raise ValueError(f"Missing Fortnite badges: {sorted(expected - badges.keys())}")
    for key in sorted(expected):
        yield Source("rank", f"{FORTNITE_GAME_ID}:{key}", badges[key][1])


def discover(download):
    yield from (Source("platform", key, url) for key, url in PLATFORMS.items())
    with ThreadPoolExecutor(max_workers=6) as workers:
        yield from workers.map(lambda app_id: steam_icon(app_id, download),
                               (app_id for app_id in GAME_IDS if app_id < 2**32))
    yield Source("game", str(VALORANT_GAME_ID), VALORANT_LOGOS, "VALORANT Logos/Logomark/V_Logomark_Red.png")
    yield Source("game", str(LEAGUE_GAME_ID), (
        "https://www.riotgames.com/darkroom/800/"
        "9c08e3b3ce6281f252a4dfbf61357a11:75ab7e60b85225c6c7f19ae4024e27a6/lol-logo-rendered-hi-res.png"
    ))
    yield Source("game", str(FORTNITE_GAME_ID), FORTNITE_WIKI + "/images/Fortnite_-_Game_Logo_-_Fortnite_%28white%29.svg")

    faceit = json.loads(download("https://support.faceit.com/api/v2/help_center/en-us/articles/11345519357468.json"))
    levels = dict((name, url) for url, name in re.findall(
        r'src="(https://support\.faceit\.com/hc/article_attachments/\d+)" alt="(\d+|challenger)\.png"',
        faceit["article"]["body"],
    ))
    for level in [*map(str, range(1, 11)), "challenger"]:
        yield Source("rank", f"730:{level}", levels[level])

    valorant = json.loads(download("https://valorant-api.com/v1/competitivetiers"))["data"]
    for tier in next(group["tiers"] for group in valorant if group["uuid"] == "03621f52-342b-cf4e-4f86-9350a49c6d04"):
        if tier["tier"] >= 3:
            name = tier["tierName"].casefold().replace(" ", "-")
            yield Source("rank", f"{VALORANT_GAME_ID}:{name}", tier["largeIcon"])
    for name in ("Iron", "Bronze", "Silver", "Gold", "Platinum", "Emerald", "Diamond", "Master", "Grandmaster", "Challenger"):
        yield Source("rank", f"{LEAGUE_GAME_ID}:{name.lower()}", LOL_EMBLEMS, f"Ranked Emblems Latest/Rank={name}.png")
    for medal in range(1, 9):
        yield Source("rank", f"570:{medal}", f"{DOTA}/rank_icon_{medal}.png")
    yield from fortnite_badges(download)
    for tier in ("Bronze", "Silver", "Gold", "Platinum", "Diamond"):
        for division in range(1, 6):
            yield Source("rank", f"578080:{tier.lower()}-{division}", f"{PUBG}/Icons/Insignias/{tier}-{division}.png")
    yield Source("rank", "578080:master", f"{PUBG}/Icons/Insignias/Master.png")
    yield Source("rank", "578080:crystal", PUBG_TIER_REVAMP, crop=(1009, 320, 1129, 439))
    yield Source("rank", "578080:survivor", PUBG_TIER_REVAMP, crop=(1657, 308, 1807, 452))
    deadlock = json.loads(download("https://api.deadlock-api.com/v1/assets/ranks"))
    for tier in deadlock:
        if tier["tier"]:
            yield Source("rank", f"1422450:{tier['tier']}", tier["images"]["large"])


def optimize(data, kind, crop=None):
    if data.lstrip().startswith((b"<svg", b"<?xml")):
        root = ElementTree.fromstring(data)
        if root.tag != f"{{{SVG_NS}}}svg":
            raise ValueError("Invalid SVG root")
        for element in root.iter():
            if element.tag.removeprefix(f"{{{SVG_NS}}}") not in SVG_TAGS:
                raise ValueError(f"Unsupported SVG element: {element.tag}")
            for attribute, value in list(element.attrib.items()):
                if attribute not in SVG_ATTRIBUTES:
                    del element.attrib[attribute]
                elif "url(" in value.lower() or "javascript:" in value.lower():
                    raise ValueError(f"Unsafe SVG attribute: {attribute}")
        ElementTree.register_namespace("", SVG_NS)
        return "svg", ElementTree.tostring(root, encoding="utf-8")
    with Image.open(BytesIO(data)) as source:
        image = source.convert("RGBA")
    if crop:
        image = image.crop(crop)
    if bounds := image.getbbox():
        image = image.crop(bounds)
    else:
        raise ValueError("Empty image")
    size = 72 if kind == "rank" else 64
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    result = BytesIO()
    image.save(result, "WEBP", quality=86, method=6)
    return "webp", result.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--direct", action="store_true", help="Use a direct connection instead of environment proxies")
    args = parser.parse_args()

    def download(url):
        return fetch(url, direct=args.direct)

    sources = list(discover(download))
    archives = {url: ZipFile(BytesIO(download(url))) for url in sorted({s.url for s in sources if s.member})}

    def prepare(source):
        basename = f"{source.kind}-{source.key.replace(':', '-')}"
        if not re.fullmatch(r"(?:platform|game|rank)-[a-z0-9-]+", basename):
            return f"Invalid image key: {source.kind} {source.key}"
        errors = []
        for url in (source.url, *source.alternatives):
            try:
                data = archives[url].read(source.member) if source.member else download(url)
                extension, image = optimize(data, source.kind, source.crop)
            except (OSError, ValueError, KeyError, ElementTree.ParseError) as error:
                errors.append(str(error))
                continue
            digest = sha256(image).hexdigest()[:12]
            filename = f"{basename}.{digest}.{extension}"
            return filename, image, url
        return f"{source.kind} {source.key}: {'; '.join(errors)}"

    with ThreadPoolExecutor(max_workers=8) as workers:
        media = list(workers.map(prepare, sources))
    errors = [result for result in media if isinstance(result, str)]
    if errors:
        raise SystemExit("\n".join(errors))
    DESTINATION.mkdir(parents=True, exist_ok=True)
    manifest = {"game": {}, "platform": {}, "rank": {}}
    provenance = {}
    for source, (filename, image, url) in zip(sources, media):
        (DESTINATION / filename).write_bytes(image)
        manifest[source.kind][source.key] = filename
        provenance[filename] = {"url": url}
        if source.member:
            provenance[filename]["member"] = source.member
        if source.crop:
            provenance[filename]["crop"] = source.crop
    index = json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    (DESTINATION / "index.js").write_text(f"const gameMediaIndex = {index};\n", encoding="utf-8")
    (DESTINATION / "sources.json").write_text(json.dumps(provenance, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    print(f"{len(media)} images, {sum(len(image) for _, image, _ in media):,} bytes")


if __name__ == "__main__":
    main()
