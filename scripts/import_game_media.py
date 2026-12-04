"""Refresh Mini App artwork offline. Run from the repo root with python -m scripts.import_game_media."""

import argparse
import json
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
from typing import Literal
from urllib.parse import quote
from xml.etree import ElementTree
from zipfile import ZipFile

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageOps

from app.domain.games import FORTNITE_GAME_ID, LEAGUE_GAME_ID, VALORANT_GAME_ID
from app.domain.party_search import GAME_IDS
from app.domain.steam import PUBG_APP_ID


DESTINATION = Path(__file__).resolve().parents[1] / "static/miniapp/game-media"
RADIANT_FILE = f"rank-{VALORANT_GAME_ID}-radiant.8670ea331e4c.png"
FORTNITE_WIKI = "https://fortnite.weirdgloop.org"
FORTNITE_ICON = "https://cdn2.steamgriddb.com/icon/1bda4c789c38754f639a376716c5859f.png"
LOL_EMBLEMS = "https://static.developer.riotgames.com/docs/lol/ranked-emblems-latest.zip"
LOL_ICON = "https://cmsassets.rgpub.io/sanity/files/dsfx7636/news/5fc5b5dac58a9ae32728fa0cc8fbd9c834b6dde5.zip"
VALORANT_LOGOS = (
    "https://www.riotgames.com/darkroom/original/"
    "529d413f0d04b52fa43ac4e0afae762a:5079209ca6c46089fe07ff56ed1cf3d1/valorant-logos.zip"
)
PUBG_TIER_REVAMP = "https://wstatic-prod-boc.krafton.com/common/news/20250609/2x11kbHl.jpg"
PUBG_ICON = "https://raw.githubusercontent.com/pubg/api-assets/master/Assets/Logos/PUBG_Icon_Color.png"
PUBG_TIER_BOXES = {
    "bronze": (138, 326, 244, 432),
    "silver": (357, 323, 463, 437),
    "gold": (571, 322, 687, 439),
    "platinum": (787, 317, 912, 443),
    "crystal": (1009, 320, 1129, 439),
    "diamond": (1224, 314, 1353, 443),
    "master": (1433, 315, 1584, 447),
    "survivor": (1657, 308, 1807, 452),
}
PUBG_DIVISION_TIERS = ("bronze", "silver", "gold", "platinum", "diamond")
STEAM_CLIENT_ICONS = {440, 570, 105600, 230410, 252490, 892970, 1422450}
STEAM_CDN = "https://shared.fastly.steamstatic.com/community_assets/images/apps"
DOTA = "https://raw.githubusercontent.com/odota/web/master/public/assets/images/dota2/rank_icons"
SIMPLE = "https://cdn.simpleicons.org/"
PLATFORMS = {
    "steam": SIMPLE + "steam",
    "xbox": "https://cdn.jsdelivr.net/npm/simple-icons@11.15.0/icons/xbox.svg",
    "psn": SIMPLE + "playstation",
    "riot": SIMPLE + "riotgames",
    "faceit": SIMPLE + "faceit",
    "discord": SIMPLE + "discord/5865F2",
    "telegram": SIMPLE + "telegram/26A5E4",
}
FILENAME_RE = re.compile(r"(?:platform|game|rank)-[a-z0-9-]+\.[a-f0-9]{12}\.(?:webp|svg|png)")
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
    matte: Literal["solid", "gradient"] | None = None
    corner_radius: float | None = None
    fill: str | None = None


def fetch(url, *, direct):
    with requests.Session() as session:
        session.trust_env = not direct
        response = session.get(url, timeout=(8, 45))
        response.raise_for_status()
        return response.content


def steam_icon(app_id, download):
    metadata = json.loads(download(f"https://api.steamcmd.net/v1/info/{app_id}"))
    client_icon = app_id in STEAM_CLIENT_ICONS
    icon = metadata["data"][str(app_id)]["common"]["clienticon" if client_icon else "icon"]
    if not re.fullmatch(r"[0-9a-f]{40}", icon):
        raise ValueError(f"Invalid Steam icon hash for {app_id}")
    if client_icon:
        return Source(
            "game", str(app_id), f"{STEAM_CDN}/{app_id}/{icon}.ico",
            matte="solid" if app_id == 440 else None,
            corner_radius=0.2 if app_id == 252490 else None,
        )
    community = f"{app_id}/{icon}.jpg"
    return Source(
        "game", str(app_id),
        f"{STEAM_CDN}/{community}",
        alternatives=(
            f"https://cdn.fastly.steamstatic.com/steamcommunity/public/images/apps/{community}",
            f"https://shared.fastly.steamstatic.com/store_item_assets/steam/apps/{app_id}/capsule_184x69.jpg",
        ),
        corner_radius=0.2 if app_id == 730 else None,
    )


def fortnite_badges():
    # These are the inspected HUD assets, as opposed to seasonal ranked artwork.
    labels = [
        f"{tier} {division}" for tier in ("Bronze", "Silver", "Gold", "Platinum", "Diamond", "Elite", "Champion")
        for division in ("I", "II", "III")
    ] + ["Unreal", "Unreal Legend"]
    for label in labels:
        key = label.lower().replace(" ", "-")
        filename = quote(label.replace(" ", "_") + "_(Small)_-_Rank_-_Fortnite.png")
        yield Source("rank", f"{FORTNITE_GAME_ID}:{key}", f"{FORTNITE_WIKI}/images/{filename}")


def discover(download):
    yield from (Source("platform", key, url, fill="#107C10" if key == "xbox" else None)
                for key, url in PLATFORMS.items())
    with ThreadPoolExecutor(max_workers=6) as workers:
        yield from workers.map(lambda app_id: steam_icon(app_id, download),
                               (app_id for app_id in GAME_IDS if app_id < 2**32 and app_id != PUBG_APP_ID))
    yield Source("game", str(VALORANT_GAME_ID), VALORANT_LOGOS, "VALORANT Logos/Logomark/V_Logomark_Red.png")
    yield Source("game", str(LEAGUE_GAME_ID), LOL_ICON, "LoL_Icon_Flat_Gold/LoL_Icon_Flat_GOLD.png")
    yield Source("game", str(FORTNITE_GAME_ID), FORTNITE_ICON)
    yield Source("game", str(PUBG_APP_ID), PUBG_ICON)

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
            if name != "radiant":
                yield Source("rank", f"{VALORANT_GAME_ID}:{name}", tier["largeIcon"])
    for name in ("Iron", "Bronze", "Silver", "Gold", "Platinum", "Emerald", "Diamond", "Master", "Grandmaster", "Challenger"):
        yield Source("rank", f"{LEAGUE_GAME_ID}:{name.lower()}", LOL_EMBLEMS, f"Ranked Emblems Latest/Rank={name}.png")
    for medal in range(1, 9):
        yield Source("rank", f"570:{medal}", f"{DOTA}/rank_icon_{medal}.png")
    yield from fortnite_badges()
    for tier, crop in PUBG_TIER_BOXES.items():
        yield Source("rank", f"{PUBG_APP_ID}:{tier}", PUBG_TIER_REVAMP, crop=crop, matte="gradient")
    deadlock = json.loads(download("https://api.deadlock-api.com/v1/assets/ranks"))
    for tier in deadlock:
        if tier["tier"]:
            yield Source("rank", f"1422450:{tier['tier']}", tier["images"]["large"])


def remove_background(image, matte):
    rgb = image.convert("RGB")
    if matte == "solid":
        background = Image.new("RGB", rgb.size, rgb.getpixel((0, 0)))
    else:
        # The official PUBG chart has a different vertical gradient behind each badge.
        width, height = rgb.size
        edges = Image.new("RGB", (2, height))
        edges.paste(rgb.crop((0, 0, 1, height)), (0, 0))
        edges.paste(rgb.crop((width - 1, 0, width, height)), (1, 0))
        background = edges.resize(rgb.size, Image.Resampling.BILINEAR)
    red, green, blue = ImageChops.difference(rgb, background).split()
    delta = ImageChops.lighter(ImageChops.lighter(red, green), blue)
    if matte == "gradient":
        # Fill enclosed shadows while removing the gradient connected to the outside.
        red, green, blue = rgb.split()
        bright = ImageChops.lighter(ImageChops.lighter(red, green), blue)
        mask = ImageChops.darker(
            delta.point(lambda value: 255 if value > 20 else 0),
            bright.point(lambda value: 255 if value > 47 else 0),
        )
        mask = mask.filter(ImageFilter.MaxFilter(5)).filter(ImageFilter.MinFilter(5))
        mask = ImageOps.expand(mask, border=1)
        ImageDraw.floodfill(mask, (0, 0), 128)
        mask = ImageOps.crop(mask, 1).point(lambda value: 0 if value == 128 else 255)
        mask = mask.filter(ImageFilter.GaussianBlur(0.45))
    else:
        mask = delta.point(lambda value: min(255, value * 3))
    image.putalpha(mask)


def optimize(data, source):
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
        if source.fill:
            root.set("fill", source.fill)
        if source.kind == "platform" and source.key == "telegram":
            path = root.find(f"{{{SVG_NS}}}path")
            drawing = path.get("d", "") if path is not None else ""
            circle, separator, plane = drawing.partition("zm4.962 7.224")
            if not circle.startswith("M11.944 0") or not separator:
                raise ValueError("Unsupported Telegram logo geometry")
            # The plane starts with a relative move from the closed circle's origin.
            path.set("d", "M16.906 7.224" + plane)
            root.set("viewBox", "4.5 5.5 14 14")
        ElementTree.register_namespace("", SVG_NS)
        return "svg", ElementTree.tostring(root, encoding="utf-8")
    with Image.open(BytesIO(data)) as original:
        image = original.convert("RGBA")
        is_ico = original.format == "ICO"
    if source.crop:
        image = image.crop(source.crop)
    if source.matte:
        remove_background(image, source.matte)
    elif is_ico and image.getchannel("A").getextrema() == (1, 255):
        # Some ICO files store nominally transparent pixels as alpha 1.
        image.putalpha(image.getchannel("A").point(lambda value: 0 if value == 1 else value))
    if bounds := image.getbbox():
        image = image.crop(bounds)
    else:
        raise ValueError("Empty image")
    if source.corner_radius:
        width, height = image.size
        corners = Image.new("L", image.size)
        ImageDraw.Draw(corners).rounded_rectangle(
            (0, 0, width - 1, height - 1), radius=round(min(image.size) * source.corner_radius), fill=255,
        )
        image.putalpha(ImageChops.multiply(image.getchannel("A"), corners))
    size = 72 if source.kind == "rank" else 64
    image.thumbnail((size, size), Image.Resampling.LANCZOS)
    result = BytesIO()
    image.save(result, "WEBP", quality=86, method=6)
    return "webp", result.getvalue()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--direct", action="store_true", help="Use a direct connection instead of environment proxies")
    args = parser.parse_args()

    radiant = (DESTINATION / RADIANT_FILE).read_bytes()
    if sha256(radiant).hexdigest()[:12] != RADIANT_FILE.split(".")[1]:
        raise SystemExit("The supplied Radiant PNG does not match its versioned filename")

    def download(url):
        return fetch(url, direct=args.direct)

    sources = list(discover(download))
    archives = {url: ZipFile(BytesIO(download(url))) for url in sorted({s.url for s in sources if s.member})}
    sheets = {url: download(url) for url in {s.url for s in sources if s.crop}}

    def prepare(source):
        basename = f"{source.kind}-{source.key.replace(':', '-')}"
        if not re.fullmatch(r"(?:platform|game|rank)-[a-z0-9-]+", basename):
            return f"Invalid image key: {source.kind} {source.key}"
        errors = []
        for url in (source.url, *source.alternatives):
            try:
                if source.member:
                    data = archives[url].read(source.member)
                elif url in sheets:
                    data = sheets[url]
                else:
                    data = download(url)
                extension, image = optimize(data, source)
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
    manifest = {"game": {}, "platform": {}, "rank": {f"{VALORANT_GAME_ID}:radiant": RADIANT_FILE}}
    provenance = {RADIANT_FILE: {"provided": "радиант.png"}}
    for source, (filename, image, url) in zip(sources, media):
        (DESTINATION / filename).write_bytes(image)
        manifest[source.kind][source.key] = filename
        provenance[filename] = {"url": url}
        if source.member:
            provenance[filename]["member"] = source.member
        if source.crop:
            provenance[filename]["crop"] = source.crop
        if source.matte:
            provenance[filename]["matte"] = source.matte
        if source.corner_radius:
            provenance[filename]["corner_radius"] = source.corner_radius
        if source.fill:
            provenance[filename]["fill"] = source.fill
    for tier in PUBG_DIVISION_TIERS:
        for division in range(1, 6):
            manifest["rank"][f"{PUBG_APP_ID}:{tier}-{division}"] = manifest["rank"][f"{PUBG_APP_ID}:{tier}"]
    index = json.dumps(manifest, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
    (DESTINATION / "index.js").write_text(f"const gameMediaIndex = {index};\n", encoding="utf-8")
    (DESTINATION / "sources.json").write_text(json.dumps(provenance, sort_keys=True, indent=2) + "\n", encoding="utf-8")
    for obsolete in DESTINATION.iterdir():
        if FILENAME_RE.fullmatch(obsolete.name) and obsolete.name not in provenance and obsolete.is_file():
            obsolete.unlink()
    print(f"{len(provenance)} images, {len(radiant) + sum(len(image) for _, image, _ in media):,} bytes")


if __name__ == "__main__":
    main()
