"""Profile rules from the frozen dual-channel handoff. No training labels."""

import re
import math
from dataclasses import dataclass
import numpy as np

CONTACT = re.compile(
    r"https?://\S+|(?:www\.|t\.me/|discord\.gg/)\S+|[\w.+-]+@[\w.-]+\.[A-Za-z]{2,}|(?<!\w)@[\w.]{2,}|(?:\+\d[\d ()-]{8,}\d)",
    re.I,
)


def clean(text):
    return " ".join(CONTACT.sub("", text).split())


def unit(weights):
    total = math.sqrt(sum(w * w for w in weights.values()))
    return {k: v / total for k, v in weights.items()} if total else {}


def weighted_games(row):
    ordered = sorted(row["games"], key=lambda pair: -pair[1])
    lifetime = unit({g: math.log1p(h) for g, h in ordered[:15]})
    available = {g for g, _ in ordered}
    recent = sorted(
        ((g, m) for g, m in row["recent"].items() if m >= 90 and g in available),
        key=lambda p: (-p[1], p[0]),
    )[:3]
    return lifetime, unit({g: math.sqrt(m) for g, m in recent})


STOP_WORDS = set(
    "и в во на с со к по за из у от до без же то я мне меня мы наш вы ты он она оно они да нет ну не ни как что так тут там когда кто где или еще тоже если просто хочу ищу люблю могу буду есть какой какая какие этом это всем привет пиши пишите пж йо лол го лс давай хз тд".split()
)
NO_ROMANCE = re.compile(
    r"\b(?:без\s+(?:флирта|романтики|отношений)|отношени\w*\s+не\s+(?:ищу|интересу\w*|надо)|не\s+ищу\s+(?:(?:ни\s+)?(?:романтик\w*|отношени\w*))|(?:ток(?:а|мо)?|только|онли)\s+(?:друз\w*|дружб\w*|подруг\w*|тиммейт\w*|пати))\b"
)
ROMANCE = re.compile(
    r"\b(?:ищу\s+(?:(?:серьезн\w*|долг\w*|романтическ\w*)\s+)?отношени\w*|(?:для|хочу)\s+(?:(?:серьезн\w*|долг\w*)\s+)?отношени\w*|знаком\w+\s+с\s+перспективой\s+(?:встречаться|отношени\w*)|ищу\s+свидани\w*|ищу\s+романтику|отношения\s+ток|онли\s+отношени\w*)\b"
)
OPEN_RELATION = re.compile(
    r"\b(?:как\s+пойдет|и\s+дружб\w*|дружб[ау]\s*(?:/|или)|дружественн\w*\s+знакомств\w*\s+тоже|может\s+отношени\w*)\b"
)
TEXT_ONLY = re.compile(
    r"\b(?:(?:только|онли)\s+(?:текст(?:ом|овый)?|переписк\w*|чат(?:ом)?)(?!\s+пока)|(?:голос\s+не\s+включаю|микро\s+не\s+открываю)|не\s+общаюсь\s+голосом)\b"
)
VOICE_ONLY = re.compile(
    r"\b(?:только\s+(?:войс(?:ом)?|голос(?:ом)?|голосов\w*\s+(?:чат|общен\w*))|без\s+(?:постоянной\s+)?переписк\w*|текстов\w*\s+чат\s+не\s+(?:использую|читаю))\b"
)
VOICE_OK = re.compile(
    r"\b(?:в\s+войс(?:е)?|в\s+дискорд\w*|в\s+дс|в\s+голос(?:е)?|созвон\w*|люблю\s+голосов\w*)\b"
)
CASUAL = re.compile(
    r"\b(?:без\s+(?:рейтинга|ранкеда|рейта|пота)|не\s+играю\s+в\s+(?:рейт\w*|ранкед\w*)|рейтинг\w*\s+не\s+(?:играю|ищу)|не\s+зовите\s+в\s+рейт\w*)\b"
)
RANKED_ONLY = re.compile(r"\b(?:только|онли)\s+(?:рейтингов\w*|ранкед\w*|рейт\w*)(?!\s+не)\b")
ROLE_TYPES = {
    "support": r"сап(?:п?орт\w*)?|пятерк\w*|хил\w*|support",
    "carry": r"к[еэ]рр?и|carry|адк|adc|первая\s+поз\w*",
    "offlane": r"оффл[еэа]йн\w*|тройк\w*|offlane",
    "mid": r"мид(?:ер\w*|у|е)?|mid(?:laner)?",
    "tank": r"танк(?:ах|ую|ом|а)?|tank",
}
SELF_ROLE = re.compile(
    r"\b(?:играю\s+(?:на\s+|за\s+)?|мейню\s+|беру\s+|спамлю\s+|обычно\s+(?:на\s+)?|моя\s+роль\s+)"
)
WANTS_ROLE = re.compile(r"\b(?:ищу\s+|нуж(?:ен|на|но)\s+|хочу\s+найти\s+)")
ROLE_PATTERN = re.compile(
    "|".join(rf"(?P<{role}>\b(?:{pattern})\b)" for role, pattern in ROLE_TYPES.items())
)


@dataclass(frozen=True)
class BioSignals:
    text: str
    distinct_words: int
    games: frozenset
    romance: bool
    no_romance: bool
    text_only: bool
    voice_only: bool
    voice_ok: bool
    casual: bool
    ranked_only: bool
    own_roles: frozenset
    wants_roles: frozenset


def roles(text, indicator):
    result = set()
    for mention in indicator.finditer(text):
        local = re.split(
            r"[.!?;]|\b(?:а я|но я|если|чтобы|которая|который)\b",
            text[mention.end() : mention.end() + 36],
            1,
        )[0]
        for role in ROLE_PATTERN.finditer(local):
            if not re.search(r"\b(?:не|кроме|без)\s*$", local[: role.start()]):
                result.add(role.lastgroup)
    return frozenset(result)


def bio_signals(bio, catalog):
    clean, mentions = catalog.bio_mentions(bio)
    names = [(hit.start, hit.end) for hit in mentions if not hit.inferred]
    text = list(clean)
    for start, end in names:
        text[start:end] = " " * (end - start)
    residual = " ".join("".join(text).split()).strip(" .,;!|/-_")
    words = set(re.findall(r"[^\W\d_]+", residual)) - STOP_WORDS
    words = {word for word in words if len(word) >= 3}
    no_romance = bool(NO_ROMANCE.search(clean))
    return BioSignals(
        residual,
        len(words),
        frozenset(hit.game.casefold() for hit in mentions if not hit.inferred),
        bool(ROMANCE.search(clean)) and not no_romance and not OPEN_RELATION.search(clean),
        no_romance,
        bool(TEXT_ONLY.search(clean)),
        bool(VOICE_ONLY.search(clean)),
        bool(VOICE_OK.search(clean)),
        bool(CASUAL.search(clean)),
        bool(RANKED_ONLY.search(clean)),
        roles(clean, SELF_ROLE),
        roles(clean, WANTS_ROLE),
    )


BUDGET = 300
GAME_THRESHOLD = 0.15
GAME_HEAD_SIZE = 10
MIN_BIO_WORDS = 3
SEEK = re.compile(
    r"\b(?:ищу|хочу\s+(?:поиграть|катать|сыграть)|(?:нужен|нужна)\s+(?:тиммейт|напарник|пати)|го\s+в|погнали\s+в)\b"
)
PLAY = re.compile(
    r"\b(?:играю|катаю|катаюсь|(?:люблю|нравится|предпочитаю)\s+(?:играть|катать)|захожу|мейню|спамлю|гоняю|рублюсь)\b"
)
BREAK = re.compile(r"[.!?;]|\b(?:зато|а вот|но в|а в|раньше)\b")


@dataclass(frozen=True)
class GameEvidence:
    library: frozenset[str]
    plays: frozenset[str] = frozenset()
    seeks: frozenset[str] = frozenset()
    manual: frozenset[str] = frozenset()

    @property
    def declared(self):
        return self.plays | self.seeks | self.manual


def game_profile(row, catalog):
    library = frozenset(app for app, hours in row["games"] if hours >= 1.0)
    plays, seeks = set(), set()
    text, mentions = catalog.bio_mentions(row["bio"])
    for mention in mentions:
        if mention.inferred:
            continue
        before = BREAK.split(text[max(0, mention.start - 58) : mention.start])[-1]
        after = BREAK.split(text[mention.end : mention.end + 36])[0]
        if re.search(
            r"\b(?:не|никогда не)\s+(?:играю|играла?|катаю|люблю|хочу)\b", before + " " + after
        ):
            continue
        apps = catalog.apps(mention.game) or {f"title:{mention.game.casefold()}"}
        if SEEK.search(before):
            seeks.update(apps)
        elif PLAY.search(before) or PLAY.match(after.lstrip(" ,:-")):
            plays.update(apps)
    return GameEvidence(library, frozenset(plays), frozenset(seeks))


def shared_claims(left, right):
    l_claimed = left.declared
    r_claimed = right.declared
    return (l_claimed & (right.library | r_claimed)) | (r_claimed & left.library)


def ranked(values, mask):
    peers = np.flatnonzero(mask)
    return peers[np.argsort(-values[peers], kind="stable")].tolist()


def game_channel(scores, bridge_counts, eligible):
    strong = eligible & (scores >= GAME_THRESHOLD)
    via_claim = eligible & ~strong & (bridge_counts > 0)
    weak = eligible & ~strong & ~via_claim & (scores > 0)
    bridges = np.flatnonzero(via_claim)
    bridge_order = bridges[np.lexsort((bridges, -scores[bridges], -bridge_counts[bridges]))].tolist()
    order = ranked(scores, strong) + bridge_order + ranked(scores, weak)
    return order, int(np.count_nonzero(strong | via_claim))


def interleave(game, bio, game_first, count=BUDGET):
    channels = {"games": iter(game), "bio": iter(bio)}
    priority = ("games", "games", "bio") if game_first else ("bio", "bio", "games")
    unique = {}
    while len(unique) < count:
        previous = len(unique)
        for source in priority:
            peer = next((candidate for candidate in channels[source] if candidate not in unique), None)
            if peer is not None:
                unique[peer] = source
            if len(unique) == count:
                break
        if len(unique) == previous:
            break
    return np.asarray(list(unique), dtype=np.int64), unique
