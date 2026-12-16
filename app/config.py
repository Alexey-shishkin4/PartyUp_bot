from ipaddress import IPv4Address
from pathlib import Path
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy import URL

ROOT = Path(__file__).resolve().parent.parent
RESOURCES = ROOT / "app" / "resources"


class TokenBucketSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    burst: int = Field(ge=1, le=100_000)
    refill: float = Field(ge=.001, le=100_000, allow_inf_nan=False)


USER_BUCKETS = {
    "heavy": TokenBucketSettings(burst=8, refill=2),
    "light": TokenBucketSettings(burst=24, refill=10),
    "write": TokenBucketSettings(burst=8, refill=3),
    "external": TokenBucketSettings(burst=4, refill=.5),
    "media": TokenBucketSettings(burst=32, refill=12),
}


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=ROOT / ".env", env_file_encoding="utf-8", extra="ignore", hide_input_in_errors=True,
    )

    bot_token: str = ""
    miniapp_url: str = ""
    miniapp_port: int = Field(default=8766, ge=1, le=65535)
    metrics_host: IPv4Address = IPv4Address("127.0.0.1")
    metrics_port: int = Field(default=0, ge=0, le=65535)
    miniapp_debug: bool = False
    miniapp_debug_telegram_id: int | None = Field(default=None, gt=0, lt=2**52)
    miniapp_test_feed_telegram_id: int | None = Field(default=None, gt=0, lt=2**52)
    discord_enabled: bool = False
    discord_client_id: str = ""
    discord_client_secret: SecretStr = SecretStr("")
    discord_redirect_uri: str = ""

    @field_validator("miniapp_url")
    @classmethod
    def valid_miniapp_url(cls, value):
        value = value.strip().rstrip("/")
        if value:
            url = urlsplit(value)
            if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment:
                raise ValueError("MINIAPP_URL должен быть публичным HTTPS-адресом Mini App")
        return value
    steam_api_key: str = ""
    deadlock_api_key: SecretStr = SecretStr("")
    api_fortnite_key: SecretStr = SecretStr("")
    api_fortnite_daily_limit: int = Field(default=10_000, ge=1)
    fortnite_api_key: SecretStr = SecretStr("")
    ugi_api_key: SecretStr = SecretStr("")
    henrikdev_api_key: SecretStr = SecretStr("")
    riot_api_key: SecretStr = SecretStr("")
    pubg_api_key: SecretStr = SecretStr("")
    pubg_api_requests_per_minute: int = Field(default=10, ge=1)
    faceit_api_key: SecretStr = SecretStr("")
    wok_api_key: SecretStr = SecretStr("")
    xbox_client_id: str = ""
    xbox_client_secret: SecretStr = SecretStr("")
    xbox_redirect_uri: str = "http://localhost/auth/callback"
    xbox_token_file: Path = ROOT / "xbox-auth" / "tokens.json"
    psn_npsso: SecretStr = SecretStr("")
    psn_operation_timeout: float = Field(default=90, gt=0, le=300, allow_inf_nan=False)
    admin_ids: str = ""
    developer_ids: str = ""
    ml_qa_ids: str = ""
    ml_qa_python: str = ""
    enable_test_profiles: bool = False
    data_location: str = "локальный компьютер владельца"
    operator_contact: str = "администратор бота"
    postgres_host: str = "db"
    postgres_port: int = Field(default=5432, ge=1, le=65535)
    postgres_db: str = "partyup"
    postgres_user: str = "partyup"
    postgres_password: SecretStr = SecretStr("")
    postgres_pool_size: int = Field(default=8, ge=1)
    postgres_max_overflow: int = Field(default=4, ge=0)
    postgres_pool_timeout: float = Field(default=10, gt=0)
    postgres_connect_timeout: float = Field(default=10, gt=0)
    admission_heavy_slots: int = Field(default=2, ge=1)
    admission_heavy_queue: int = Field(default=8, ge=0)
    admission_light_slots: int = Field(default=3, ge=1)
    admission_light_queue: int = Field(default=6, ge=0)
    admission_critical_slots: int = Field(default=2, ge=1)
    admission_critical_queue: int = Field(default=8, ge=0)
    admission_external_slots: int = Field(default=2, ge=1)
    admission_external_queue: int = Field(default=4, ge=0)
    admission_psn_queue: int = Field(default=2, ge=0)
    admission_background_queue: int = Field(default=2, ge=2)
    admission_wait_timeout: float = Field(default=.25, gt=0, allow_inf_nan=False)
    admission_read_timeout: float = Field(default=12, gt=0, allow_inf_nan=False)
    admission_body_timeout: float = Field(default=5, gt=0, allow_inf_nan=False)
    admission_upload_timeout: float = Field(default=20, gt=0, allow_inf_nan=False)
    provider_timeout: float = Field(default=20, gt=0, allow_inf_nan=False)
    telegram_api_timeout: float = Field(default=8, gt=0, allow_inf_nan=False)
    telegram_update_api_budget: float = Field(default=25, gt=0, allow_inf_nan=False)
    user_quota_capacity: int = Field(default=65536, ge=1)
    user_quota_ttl: float = Field(default=600, ge=1, allow_inf_nan=False)
    user_quota_heavy: TokenBucketSettings = USER_BUCKETS["heavy"]
    user_quota_light: TokenBucketSettings = USER_BUCKETS["light"]
    user_quota_write: TokenBucketSettings = USER_BUCKETS["write"]
    user_quota_external: TokenBucketSettings = USER_BUCKETS["external"]
    user_quota_media: TokenBucketSettings = USER_BUCKETS["media"]
    ingress_heavy: TokenBucketSettings = TokenBucketSettings(burst=256, refill=160)
    ingress_light: TokenBucketSettings = TokenBucketSettings(burst=128, refill=80)
    ingress_critical: TokenBucketSettings = TokenBucketSettings(burst=64, refill=40)
    ingress_external: TokenBucketSettings = TokenBucketSettings(burst=32, refill=24)
    ingress_psn: TokenBucketSettings = TokenBucketSettings(burst=8, refill=4)
    ingress_callback: TokenBucketSettings = TokenBucketSettings(burst=16, refill=8)
    ingress_unverified: TokenBucketSettings = TokenBucketSettings(burst=256, refill=200)
    ingress_peer: TokenBucketSettings = TokenBucketSettings(burst=64, refill=40)
    ingress_peer_capacity: int = Field(default=4096, ge=1)
    auth_cache_capacity: int = Field(default=4096, ge=1)
    auth_cache_ttl: float = Field(default=120, gt=0, le=3600, allow_inf_nan=False)
    telegram_feedback: TokenBucketSettings = TokenBucketSettings(burst=16, refill=8)
    background_batch_size: int = Field(default=32, ge=1, le=500)
    background_notice_batch_size: int = Field(default=50, ge=1, le=500)
    background_party_interval: float = Field(default=10, gt=0, allow_inf_nan=False)
    background_alert_interval: float = Field(default=90, gt=0, allow_inf_nan=False)
    telegram_update_concurrency: int = Field(default=32, ge=1)

    @model_validator(mode="after")
    def validate_metrics_listener(self):
        if self.metrics_port == self.miniapp_port:
            raise ValueError("METRICS_PORT и MINIAPP_PORT должны различаться")
        return self

    @model_validator(mode="after")
    def validate_miniapp_debug(self):
        if self.miniapp_debug and self.miniapp_debug_telegram_id is None:
            raise ValueError("Для MINIAPP_DEBUG укажите MINIAPP_DEBUG_TELEGRAM_ID")
        return self

    @model_validator(mode="after")
    def validate_discord(self):
        if self.discord_enabled:
            if not self.discord_client_id.isascii() or not self.discord_client_id.isdecimal():
                raise ValueError("Для DISCORD_ENABLED укажите DISCORD_CLIENT_ID")
            if not self.discord_client_secret.get_secret_value().strip():
                raise ValueError("Для DISCORD_ENABLED укажите DISCORD_CLIENT_SECRET")
            if (not self.miniapp_url or self.miniapp_debug
                    or self.discord_redirect_uri != f"{self.miniapp_url}/discord/callback"):
                raise ValueError("Укажите DISCORD_REDIRECT_URI равным MINIAPP_URL с суффиксом /discord/callback")
        return self

    @property
    def miniapp_local_url(self) -> str:
        return f"http://127.0.0.1:{self.miniapp_port}/miniapp"

    @field_validator("admin_ids", "developer_ids", "ml_qa_ids")
    @classmethod
    def valid_operator_ids(cls, value):
        try:
            identifiers = {int(part.strip()) for part in value.split(",") if part.strip()}
        except ValueError:
            raise ValueError("Права задаются числовыми Telegram ID через запятую") from None
        if any(identifier <= 0 or identifier >= 2**63 for identifier in identifiers):
            raise ValueError("Telegram ID оператора должен быть положительным числом")
        return ",".join(str(identifier) for identifier in sorted(identifiers))

    @property
    def admins(self) -> set[int]:
        return {int(value) for value in self.admin_ids.split(",") if value}

    @property
    def developers(self) -> set[int]:
        return {int(value) for value in self.developer_ids.split(",") if value} | self.admins

    @property
    def db_url(self) -> URL:
        return URL.create(
            "postgresql+asyncpg",
            username=self.postgres_user,
            password=self.postgres_password.get_secret_value(),
            host=self.postgres_host,
            port=self.postgres_port,
            database=self.postgres_db,
        )
