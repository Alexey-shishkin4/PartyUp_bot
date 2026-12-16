"""Extract game and clearly attributable rank mentions from unchanged bios."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass

from .game_aliases import ALIASES, DEADLOCK_ROLE, DOTA_ROLE, DOTA_STRONG, FAMILY_CATALOG, GENRES, LEAGUE_ROLE, VALORANT_ROLE


DOTA = 'Dota 2'
VALORANT = 'VALORANT'
LEAGUE = 'League of Legends'
CS = 'Counter-Strike 2'
FORTNITE = 'Fortnite'
PUBG = 'PUBG: BATTLEGROUNDS'
EXPLICIT_IDS = {DOTA: '570', CS: '730', VALORANT: 'riot:valorant', LEAGUE: 'riot:league-of-legends',
                FORTNITE: 'epic:fortnite', PUBG: '578080'}
FAMILY_KEYS = {'Fortnite (LEGO)': FORTNITE, 'Garry’s Mod (TTT)': 'Garry’s Mod'}
NEGATED = re.compile(r'(?:не\s+(?:играю|играла?|люблю|запускаю|хочу|катаю)|без\s+(?:рейтинга\s+в|игр\s+в)|\bкроме)\s+(?:(?:в|на|ни\s+во\s+что\s+из|только)\s+)?(?:[\w-]+\s+){0,2}$', re.I)
DROPPED = re.compile(r'^\s+(?:удали[лла]+|заброси[лла]+|не\s+играю)\b', re.I)
RANK_BLOCK = re.compile(r'[!?;\n]+|(?<!\d)\.|\.(?!\d)|\b(?:а сейчас|зато|а вот|а в|но в)\b', re.I)
OLD_RANK = re.compile(r'\b(?:раньше|когда[- ]то|был[аои]?|бывал[аои]?|пик[еа]?|пиков\w*|максимум|макс|прошл[оы]м|прайм\w*|ласт\s+был[аои]?)\b', re.I)
OTHER_RANK = re.compile(r'\b(?:ищу|нужен|нужна|хочу|нужны|ищем)\b[^.!?]{0,55}\b(?:тиммейт\w*|парн[яей]\w*|девушк\w*|чел\w*|друз\w*|людей|кого|с кем|теб[яе]|напарник\w*|сап[пао]\w*|кери|керри|кор\w*)\b', re.I)
OWN_RANK = re.compile(r'\b(?:у меня|мой\s+ранг|мой\s+ммр|я\s+на|я\s+(?:в|на)\s+\w+|сам[а]?\s+\w+|играю|катаю)', re.I)
RANK_OTHER = re.compile(r'\b(?:без|от|кроме)\s+(?:парней|людей|типов|тиммейт\w*|чел\w*|девчонок|девушек)|\b(?:у тебя|твой ранг)\b', re.I)
RANK_HISTORY_SUFFIX = re.compile(r'^\s*[,]?\s*(?:был[аои]?\b|(?:в|на)\s+(?:пике|прайме)\b|(?:апнул[аи]?|поднял[аи]?|потерял[аи]?|слил[аи]?)\b)', re.I)
RANK_CONTEXT = re.compile(r'\b(?:ранг\w*|рейтин\w*|звани\w*|калибр\w*|rank\w*|эло|elo|ммр|mmr|птс)\b', re.I)
DOTA_TIERS = {
    'Herald': r'herald|рекрут\w*|х[еэ]раль?д\w*', 'Guardian': r'guardian|страж\w*|г[уа]ардиан\w*',
    'Crusader': r'crusader|рыцар\w*|кр[эе]й?з[еэ]й?дер\w*', 'Archon': r'archon|архон\w*|геро[йяеюив]\w*',
    'Legend': r'legend|легенд\w*', 'Ancient': r'ancient|эншент\w*|аншент\w*|властелин\w*',
    'Divine': r'divine|божеств\w*|дивайн\w*|дайн\w*', 'Immortal': r'immortal|иммо?р?тал\w*|иммо\w*|титан\w*',
}
SHARED_TIERS = {
    'Iron': r'iron|желез[оаи]\w*|айрон\w*', 'Bronze': r'bronze|бронз\w*',
    'Silver': r'silver|серебр\w*|сил[ьъ]?вер\w*|сильв\w*', 'Gold': r'gold|голд\w*|золот\w*',
    'Platinum': r'platinum|plat|платин\w*|плат|платк\w*', 'Diamond': r'diamond|даймонд\w*|алмаз\w*|бриллиант\w*|дайм',
    'Ascendant': r'ascendant|асценд\w*|ас[кц]|аск[еэ]нд\w*', 'Immortal': r'immortal|иммо(?:ртал\w*)?',
    'Radiant': r'radiant|радиант\w*|радик\w*', 'Emerald': r'emerald|изумруд\w*|эмер[аэ]лд\w*',
    'Master': r'master|мастер\w*', 'Grandmaster': r'grand\s*master|грандмастер\w*|гм',
    'Challenger': r'challenger|чалленджер\w*|челленджер\w*', 'Crystal': r'crystal|кристалл?\w*',
    'Elite': r'elite|элит\w*', 'Champion': r'champion|чемпион\w*', 'Unreal': r'unreal|нереал\w*|анрил\w*',
    'Survivor': r'survivor|выживш\w*',
}
TIERS = {
    DOTA: tuple(DOTA_TIERS), VALORANT: ('Iron', 'Bronze', 'Silver', 'Gold', 'Platinum', 'Diamond', 'Ascendant', 'Immortal', 'Radiant'),
    LEAGUE: ('Iron', 'Bronze', 'Silver', 'Gold', 'Platinum', 'Emerald', 'Diamond', 'Master', 'Grandmaster', 'Challenger'),
    PUBG: ('Bronze', 'Silver', 'Gold', 'Platinum', 'Crystal', 'Diamond', 'Master', 'Survivor'),
    FORTNITE: ('Bronze', 'Silver', 'Gold', 'Platinum', 'Diamond', 'Elite', 'Champion', 'Unreal'),
}
ROMAN = {1: 'I', 2: 'II', 3: 'III', 4: 'IV', 5: 'V'}
DIVISIONS = {**{str(i): i for i in ROMAN}, **{v.casefold(): i for i, v in ROMAN.items()}}
NO_DIVISION = {'Radiant', 'Immortal', 'Master', 'Grandmaster', 'Challenger', 'Elite', 'Champion', 'Unreal', 'Survivor'}
LEVEL = r'(?:level|lvl|лвл|левел|уров(?:ень|ня))'
FACEIT = re.compile(rf'\b(?:faceit|фейс[еи]т\w*|фасик\w*)\s*(?:[:–-]\s*)?(?:{LEVEL}\s*)?(10|[1-9])\b|\b(10|[1-9])\s*(?:{LEVEL}\s*)?(?:на\s+)?(?:faceit|фейс[еи]т\w*|фасик\w*)\b', re.I)
FACEIT_LEVEL = re.compile(rf'\b(10|[1-9])\s*{LEVEL}\b|\b{LEVEL}\s*(10|[1-9])\b', re.I)
MMR = re.compile(r'(?<![\w.])(?:(?:ммр|mmr|птс)\s*[:=–-]?\s*)?([0-9]{1,5}(?:[.,][0-9])?)\s*([kк])?\s*(ммр|mmr|птс)\b|\b(ммр|mmr|птс)\s*[:=–-]?\s*([0-9]{1,5}(?:[.,][0-9])?)\s*([kк])?\b', re.I)
DOTA_K = re.compile(r'(?<!\w)([0-9]{1,2}(?:[.,][0-9])?)\s*[kк](?!\w|\s*час)')
UNRANKED = re.compile(r'\b(?:без\s+ранга|ранга\s+нет|нет\s+ранга|unranked|анранкед)\b', re.I)


def key(text):
    return ' '.join(unicodedata.normalize('NFKC', text.replace('™', '').replace('®', '').replace('’', "'"))
                    .casefold().replace('ё', 'е').split())


def boundary(body):
    return re.compile(rf'(?<!\w)(?:{body})(?!\w)', re.I)


@dataclass(frozen=True)
class GameMention:
    game: str
    start: int
    end: int
    inferred: bool = False


@dataclass(frozen=True)
class RankMention:
    game: str
    value: str | int
    tier_only: bool = False
    field: str = 'rank'
    mode: str | None = None

    def matches(self, game):
        value = game.get('ranks', {}).get(self.mode) if self.mode else game.get(self.field)
        if self.tier_only:
            return value == self.value or isinstance(value, str) and value.startswith(f'{self.value} ')
        return value == self.value


class Catalog:
    def __init__(self, names_by_id):
        self.names = {app: key(name) for app, name in names_by_id.items()}
        self.ids_by_title = defaultdict(set)
        for app, title in self.names.items():
            self.ids_by_title[title].add(app)
        self.ids_by_label = {}
        self.patterns = {label: boundary(body) for label, body in ALIASES.items()}
        for label in self.patterns:
            family = FAMILY_KEYS.get(label, label)
            if family in EXPLICIT_IDS:
                ids = {EXPLICIT_IDS[family]} & self.names.keys()
            elif family in FAMILY_CATALOG:
                pattern = re.compile(FAMILY_CATALOG[family])
                ids = {app for app, title in self.names.items() if pattern.search(title)}
            else:
                ids = self.ids_by_title.get(key(family), set())
            self.ids_by_label[label] = frozenset(ids)
        self.genres = {}
        for label, (body, titles) in GENRES.items():
            genre = f'genre:{label}'
            self.genres[genre] = boundary(body)
            self.ids_by_label[genre] = frozenset(app for title in titles for app in self.ids_by_label.get(title, ()))
        direct = defaultdict(list)
        for title in self.ids_by_title:
            # Exact multi-word titles add game coverage without matching single words such as Rust or Golf.
            if len(title) >= 7 and len(title.split()) >= 2 and not title.startswith(('episode ', 'chapter ')):
                direct[title.split()[0]].append(title)
        self.direct = {token: boundary('|'.join(map(re.escape, sorted(titles, key=len, reverse=True))))
                       for token, titles in direct.items()}

    def apps(self, label):
        return self.ids_by_label.get(label, self.ids_by_title.get(key(label), ()))

    def bio_mentions(self, bio):
        normalized = key(bio)
        hits = [GameMention(label, match.start(), match.end())
                for label, pattern in self.patterns.items() for match in pattern.finditer(normalized)]
        for token in set(re.findall(r'[^\s,;!?]+', normalized)) & self.direct.keys():
            hits.extend(GameMention(match.group(), match.start(), match.end())
                        for match in self.direct[token].finditer(normalized))
        hits.sort(key=lambda hit: (-(hit.end - hit.start), hit.game not in self.patterns, hit.start, hit.game))
        selected = []
        for hit in hits:
            if any(hit.start < chosen.end and chosen.start < hit.end for chosen in selected):
                continue
            selected.append(hit)
        result = []
        rejected = set()
        for hit in sorted(selected, key=lambda hit: hit.start):
            previous = RANK_BLOCK.split(normalized[max(0, hit.start - 75):hit.start])[-1]
            if NEGATED.search(previous) or DROPPED.search(normalized[hit.end:hit.end + 30]):
                rejected.add(FAMILY_KEYS.get(hit.game, hit.game))
                continue
            result.append(GameMention(FAMILY_KEYS.get(hit.game, hit.game), hit.start, hit.end))
        labels = {hit.game for hit in result}
        role_patterns = ((DOTA, DOTA_ROLE), (VALORANT, VALORANT_ROLE), (LEAGUE, LEAGUE_ROLE), ('Deadlock', DEADLOCK_ROLE))
        if not (labels & {title for title, _ in role_patterns}):
            for label, regex in role_patterns:
                if label in rejected:
                    continue
                hits = list(regex.finditer(normalized))
                strong_dota = (DOTA_STRONG.search(normalized) or MMR.search(normalized) or
                               re.search(r'\b(?:архон\w*|эншент\w*|дайн\w*|божество)\b', normalized)) if label == DOTA else None
                if len(hits) >= 2 or (hits and label in {VALORANT, 'Deadlock'}) or strong_dota:
                    hint = hits[0] if hits else strong_dota
                    result.append(GameMention(label, hint.start(), hint.end(), inferred=True))
        if not result:
            for label, pattern in self.genres.items():
                hit = pattern.search(normalized)
                if hit and not NEGATED.search(normalized[max(0, hit.start() - 35):hit.start()]):
                    result.append(GameMention(label, hit.start(), hit.end(), inferred=True))
        return normalized, result
