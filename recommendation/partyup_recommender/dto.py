"""JSON contracts. PreparedProfile, Snapshot and Retrieval stay in memory."""
from typing import Literal, NotRequired, TypedDict


class Game(TypedDict):
    game_id: int | str
    hours: float
    name: NotRequired[str]
    recent_minutes: NotRequired[float]
    rank: NotRequired[object]


class Profile(TypedDict):
    user_id: int
    bio: NotRequired[str | None]
    games: NotRequired[list[Game]]
    manual: NotRequired[list[int | str]]


class CommonGame(TypedDict):
    game_id: str
    name: str


class Recommendation(TypedDict):
    user_id: int
    position: int
    retrieval_position: int
    score: float | None
    channel: Literal["games", "bio"]
    common_games: list[CommonGame]
    features: NotRequired[dict[str, float | None]]


class Result(TypedDict):
    model_version: str
    mode: Literal["games", "dual", "catboost"]
    head_size: int
    recommendations: list[Recommendation]
    tail_bio: list[int]
    tail_games: list[int]
