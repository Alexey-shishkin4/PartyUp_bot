import re
import time
from asyncio import timeout
from base64 import urlsafe_b64encode
from collections import OrderedDict
from dataclasses import dataclass
from hashlib import sha256
from secrets import token_urlsafe
from urllib.parse import urlencode

import httpx

from app.services.contacts import DiscordIdentity

from app.provider_telemetry import observe_import

from .http import api_issue, read_json, request_api

API = "https://discord.com/api/v10"
CALLBACK_PATH = "/miniapp/discord/callback"
AUTH_TTL = 600
DRAFT_TTL = 3600
MAX_PENDING = 1024


@dataclass
class Attempt:
    state: str
    verifier: str
    expires: float
    status: str = "waiting"
    identity: DiscordIdentity | None = None


class DiscordOAuth:
    def __init__(self, client, settings):
        self.client = client
        self.client_id = settings.discord_client_id
        self.client_secret = settings.discord_client_secret.get_secret_value()
        self.redirect_uri = settings.discord_redirect_uri
        self.provider_timeout = settings.provider_timeout
        self.attempts = OrderedDict()
        self.drafts = OrderedDict()

    @staticmethod
    def remember(cache, key, item):
        cache[key] = item
        cache.move_to_end(key)
        if len(cache) > MAX_PENDING:
            cache.popitem(last=False)

    def attempt(self, telegram_id):
        value = self.attempts.get(telegram_id)
        if value and value.expires > time.monotonic():
            return value
        self.attempts.pop(telegram_id, None)
        return None

    def start(self, telegram_id):
        attempt = Attempt(token_urlsafe(32), token_urlsafe(48), time.monotonic() + AUTH_TTL)
        self.remember(self.attempts, telegram_id, attempt)
        challenge = urlsafe_b64encode(sha256(attempt.verifier.encode()).digest()).decode().rstrip("=")
        query = urlencode({
            "client_id": self.client_id, "response_type": "code", "redirect_uri": self.redirect_uri,
            "scope": "identify", "prompt": "consent", "state": attempt.state,
            "code_challenge": challenge, "code_challenge_method": "S256",
        })
        return f"https://discord.com/oauth2/authorize?{query}"

    async def complete(self, state, code, error):
        if not state or len(state) != 43:
            return False
        owner = next((key for key, attempt in self.attempts.items() if attempt.state == state), None)
        attempt = self.attempt(owner)
        if attempt is None or attempt.status != "waiting":
            return False
        attempt.status = "working"
        if error or not code:
            attempt.status = "cancelled" if error == "access_denied" else "failed"
            return False
        try:
            with observe_import("discord", "identity"):
                async with timeout(self.provider_timeout):
                    attempt.identity = await self.fetch_identity(code, attempt.verifier)
        except (httpx.HTTPError, TimeoutError, ValueError, TypeError):
            attempt.status = "failed"
            return False
        if self.attempt(owner) is not attempt:
            return False
        attempt.status = "ready"
        return True

    async def fetch_identity(self, code, verifier):
        token = await request_api(self.client, "discord", "oauth_token", "POST", f"{API}/oauth2/token", data={
            "grant_type": "authorization_code", "code": code, "redirect_uri": self.redirect_uri,
            "client_id": self.client_id, "client_secret": self.client_secret, "code_verifier": verifier,
        }, timeout=10)
        token.raise_for_status()
        payload = read_json(token, dict)
        access_token = payload.get("access_token")
        if not isinstance(access_token, str) or not access_token:
            api_issue("discord", "oauth_token", "unexpected_payload")
            raise ValueError("Invalid OAuth token response")
        response = await request_api(
            self.client, "discord", "current_user", "GET", f"{API}/users/@me",
            headers={"Authorization": f"Bearer {access_token}"}, timeout=10,
        )
        response.raise_for_status()
        profile = read_json(response, dict)
        snowflake, username = profile.get("id"), profile.get("username")
        discriminator = profile.get("discriminator")
        if (not isinstance(snowflake, str) or not re.fullmatch(r"[0-9]{1,19}", snowflake)
                or not 0 < int(snowflake) < 2**63 or not isinstance(username, str)
                or not 2 <= len(username) <= 32 or not username.isprintable()):
            api_issue("discord", "current_user", "unexpected_payload")
            raise ValueError("Invalid Discord identity")
        if isinstance(discriminator, str) and re.fullmatch(r"[0-9]{4}", discriminator):
            username = f"{username}#{discriminator}"
        if len(username) > 32:
            api_issue("discord", "current_user", "unexpected_payload")
            raise ValueError("Invalid Discord username")
        return DiscordIdentity(int(snowflake), username)

    def draft(self, telegram_id):
        draft = self.drafts.get(telegram_id)
        if not draft:
            return "telegram", None
        expires, mode, identity = draft
        if expires <= time.monotonic() and identity is not None:
            self.drafts[telegram_id] = (0, mode, None)
            identity = None
        return mode, identity

    def save_draft(self, telegram_id, mode, identity):
        self.remember(self.drafts, telegram_id, (time.monotonic() + DRAFT_TTL, mode, identity))

    def clear(self, telegram_id):
        self.attempts.pop(telegram_id, None)
        self.drafts.pop(telegram_id, None)
