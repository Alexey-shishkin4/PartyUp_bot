"""Generate the offline visual audit of Mini App icons and rank emblems."""

import json
from html import escape

from app.config import RESOURCES, ROOT
from app.domain.deadlock import RANKS as DEADLOCK_RANKS
from app.domain.dota import DOTA_APP_ID, RANK_NAMES
from app.domain.party_search import GAME_IDS
from app.domain.steam import CS2_APP_ID, DEADLOCK_APP_ID

MEDIA = ROOT / "static/miniapp/game-media"
AUDIT = ROOT / "docs/game-media-audit.html"
PLATFORM_LABELS = {
    "steam": "Steam", "xbox": "Xbox", "psn": "PlayStation", "riot": "Riot Games", "faceit": "FACEIT",
    "discord": "Discord", "telegram": "Telegram",
}
TIERS = (
    "iron", "bronze", "silver", "gold", "platinum", "emerald", "crystal", "diamond", "ascendant",
    "elite", "immortal", "master", "champion", "grandmaster", "challenger", "survivor", "radiant", "unreal",
)


def rank_order(key):
    tier, _, division = key.partition("-")
    if tier.isdecimal():
        return int(tier), 0
    index = TIERS.index(tier) if tier in TIERS else len(TIERS)
    return index, {"": 0, "i": 1, "ii": 2, "iii": 3, "1": 1, "2": 2, "3": 3}.get(division, 4)


def rank_name(game_id, code):
    if game_id == CS2_APP_ID:
        return f"Уровень {code}" if code.isdecimal() else code.title()
    if game_id == DOTA_APP_ID:
        return RANK_NAMES[int(code) - 1]
    if game_id == DEADLOCK_APP_ID:
        return DEADLOCK_RANKS[int(code)]
    return " ".join(part.upper() if part in {"i", "ii", "iii"} else part.title() for part in code.split("-"))


def table(title, rows):
    parts = [
        f"<section><h2>{escape(title)}</h2><table>",
        '<thead><tr><th rowspan="2" scope="col">Название</th><th colspan="3" scope="colgroup">Тёмный фон</th>'
        '<th colspan="3" scope="colgroup">Светлый фон</th></tr><tr>',
    ]
    parts.extend(f'<th scope="col">{size} px</th>' for size in (16, 24, 32) * 2)
    parts.append("</tr></thead><tbody>")
    for label, prefix, filename in rows:
        parts.append(f'<tr><th scope="row">{escape(label)}</th>')
        for theme in ("dark", "light"):
            for size in (16, 24, 32):
                parts.append(
                    f'<td class="{theme}"><img class="{prefix}" width="{size}" height="{size}" alt="" '
                    f'src="../static/miniapp/game-media/{escape(filename, quote=True)}"></td>'
                )
        parts.append("</tr>")
    parts.append("</tbody></table></section>")
    return "\n".join(parts)


def main():
    manifest = json.loads((MEDIA / "index.js").read_text(encoding="utf-8").split(" = ", 1)[1].strip().removesuffix(";"))
    catalog = {row["app_id"]: row["name"] for row in json.loads((RESOURCES / "catalog.json").read_text(encoding="utf-8"))}
    platforms = table("Платформы", [(label, "platform", manifest["platform"][key]) for key, label in PLATFORM_LABELS.items()])
    games = table("Игры «+1»", [(catalog[game_id], "game", manifest["game"][str(game_id)]) for game_id in GAME_IDS])
    ranks = []
    for game_id in GAME_IDS:
        prefix = f"{game_id}:"
        entries = [(key.removeprefix(prefix), filename) for key, filename in manifest["rank"].items() if key.startswith(prefix)]
        if not entries:
            continue
        seen = set()
        rows = []
        for code, filename in sorted(entries, key=lambda item: rank_order(item[0])):
            if filename not in seen:
                seen.add(filename)
                rows.append((rank_name(game_id, code), "rank", filename))
        ranks.append(table(f"Ранги · {catalog[game_id]}", rows))
    AUDIT.write_text(
        """<!doctype html>
<html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Игровые иконки AltTab</title>
<style>
* { box-sizing: border-box; }
body { max-width: 760px; margin: 24px auto; padding: 0 12px; font: 14px/1.4 system-ui, sans-serif; color: #272532; }
h2 { margin: 24px 0 8px; }
section { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; }
th, td { border: 1px solid #dcdce2; padding: 5px; }
th[scope=row] { font-weight: 600; text-align: left; }
th[scope=col] { white-space: nowrap; }
td { width: 11%; text-align: center; }
.dark { background: #25252d; }
.light { background: #f5f5f8; }
img { object-fit: contain; vertical-align: middle; }
.dark img[src*="/platform-steam."] { filter: invert(1); }
@media (max-width: 420px) { th, td { padding: 3px; } body { padding: 0 8px; } }
</style></head><body><h1>Игровые иконки AltTab</h1>
<p>Сравнение в размере 16, 24 и 32 CSS-пикселя. Общие эмблемы показаны один раз.</p>
"""+ "\n".join((platforms, games, *ranks)) + "\n</body></html>\n", encoding="utf-8",
    )


if __name__ == "__main__":
    main()
