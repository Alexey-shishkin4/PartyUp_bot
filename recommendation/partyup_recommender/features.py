"""CatBoost input in the historical positional contract."""

from collections import Counter
import re
import numpy as np
from scipy.sparse import csr_matrix
from .rules import MIN_BIO_WORDS, STOP_WORDS

FEATURES = [
    "game_score",
    "lifetime_cosine",
    "recent_cosine",
    "common_game_count",
    "main_shared_log_hours",
    "main_shared_weight",
    "common_recent_count",
    "bio_cosine",
    "bio_available",
    "known_common",
    "binary_cosine",
    "jaccard",
    "viewer_coverage",
    "peer_coverage",
    "viewer_manual",
    "peer_manual",
]

EXTRA_FEATURES = [
    "viewer_has_bio",
    "candidate_has_bio",
    "both_informative_bios",
    "personal_lexical_cosine",
    "mutual_goal",
    "opposite_goal",
    "mutual_communication",
    "opposite_communication",
    "viewer_seeks_candidate_role",
    "candidate_seeks_viewer_role",
    "opposite_play_mode",
    "explicit_game_bridge_count",
    "no_shared_library_game",
    "dual_bio_channel",
    "dual_queue_rank",
]


def lexical_row(signal, vocabulary):
    counts = Counter(word for word in re.findall(r"[^\W\d_]{3,}", signal.text) if word not in STOP_WORDS)
    weights = [(vocabulary[word][0], np.sqrt(count) * vocabulary[word][1])
               for word, count in counts.items() if word in vocabulary]
    norm = sum(weight**2 for _, weight in weights) ** 0.5
    return tuple((column, float(weight/norm)) for column, weight in weights)


def lexical_matrix(profiles, width):
    values, columns, offsets = [], [], [0]
    for profile in profiles:
        for column, weight in profile.lexical:
            columns.append(column)
            values.append(weight)
        offsets.append(len(columns))
    return csr_matrix((np.array(values, dtype=np.float32), columns, offsets), shape=(len(profiles), width))


def observed(available, value):
    return np.where(available, value, np.nan)


class BioFeatures:
    def __init__(self, profiles, width):
        signals = [p.signal for p in profiles]
        present = np.array([bool(p.bio) for p in profiles])
        self.signals = signals
        self.present = present
        self.informative = np.array([profile.distinct_words >= MIN_BIO_WORDS for profile in signals])
        self.lexical = lexical_matrix(profiles, width)
        fields = (
            "romance",
            "no_romance",
            "voice_ok",
            "voice_only",
            "text_only",
            "ranked_only",
            "casual",
        )
        for field in fields:
            setattr(self, field, np.array([getattr(profile, field) for profile in signals]))
        self.has_goal = self.romance | self.no_romance
        self.has_communication = self.text_only | self.voice_only | self.voice_ok
        self.has_mode = self.ranked_only | self.casual
        self.voice_pref = (self.voice_ok | self.voice_only) & ~self.text_only

    def features(self, q, peers, bridges, lane, shared):
        linked_text = self.present[q] & self.present[peers]
        enough = self.informative[q] & self.informative[peers]
        same_goal = (self.romance[q] & self.romance[peers]) | (
            self.no_romance[q] & self.no_romance[peers]
        )
        opposite_goal = (self.romance[q] & self.no_romance[peers]) | (
            self.no_romance[q] & self.romance[peers]
        )
        same_comm = (self.text_only[q] & self.text_only[peers]) | (
            self.voice_pref[q] & self.voice_pref[peers]
        )
        opposite_comm = (self.text_only[q] & self.voice_only[peers]) | (
            self.voice_only[q] & self.text_only[peers]
        )
        opposite_mode = (self.ranked_only[q] & self.casual[peers]) | (
            self.casual[q] & self.ranked_only[peers]
        )
        target = self.signals[q]
        peers_data = [self.signals[peer] for peer in peers]
        target_wants_peer = [
            bool(target.wants_roles & candidate.own_roles)
            if target.wants_roles and candidate.own_roles
            else np.nan
            for candidate in peers_data
        ]
        peer_wants_target = [
            bool(candidate.wants_roles & target.own_roles)
            if candidate.wants_roles and target.own_roles
            else np.nan
            for candidate in peers_data
        ]
        return np.column_stack(
            (
                np.full(len(peers), self.present[q]),
                self.present[peers],
                enough,
                observed(enough, (self.lexical[q : q + 1] @ self.lexical[peers].T).toarray()[0]),
                observed(linked_text & self.has_goal[q] & self.has_goal[peers], same_goal),
                observed(linked_text & self.has_goal[q] & self.has_goal[peers], opposite_goal),
                observed(
                    linked_text & self.has_communication[q] & self.has_communication[peers], same_comm
                ),
                observed(
                    linked_text & self.has_communication[q] & self.has_communication[peers],
                    opposite_comm,
                ),
                target_wants_peer,
                peer_wants_target,
                observed(linked_text & self.has_mode[q] & self.has_mode[peers], opposite_mode),
                bridges[peers],
                ~shared,
                [lane[int(peer)] == "bio" for peer in peers],
                np.arange(1, len(peers) + 1),
            )
        ).astype(np.float32)
