import asyncio
import os
from getpass import getpass
from json import JSONDecodeError
from secrets import token_urlsafe
from tempfile import NamedTemporaryFile
from urllib.parse import parse_qs, urlsplit

import httpx
from pydantic import ValidationError
from xbox.webapi.authentication.manager import AuthenticationManager
from xbox.webapi.authentication.models import OAuth2TokenResponse
from xbox.webapi.common.exceptions import AuthenticationException

from app.config import Settings
from app.domain.errors import DomainError

from .http import api_issue, request_api


class XboxAuthHTTP:
    def __init__(self, client):
        self.client = client

    async def post(self, url, **kwargs):
        return await request_api(self.client, "xbox", "oauth", "POST", url, **kwargs)


class XboxAuth:
    def __init__(self, http, settings):
        self.path = settings.xbox_token_file
        self.manager = AuthenticationManager(
            http, settings.xbox_client_id, settings.xbox_client_secret.get_secret_value(), settings.xbox_redirect_uri,
        )
        # The SDK's token exchanges use session.post. Keep the existing shared client and bound those reads too.
        self.manager.session = XboxAuthHTTP(http)

    def save_oauth(self):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with NamedTemporaryFile(mode="w", encoding="utf-8", dir=self.path.parent, delete=False) as file:
            temporary = file.name
            try:
                file.write(self.manager.oauth.model_dump_json())
                file.close()
                os.replace(temporary, self.path)
            finally:
                if os.path.exists(temporary):
                    os.unlink(temporary)

    async def authorization(self):
        auth = self.manager
        try:
            if auth.xsts_token and auth.xsts_token.is_valid():
                return auth.xsts_token.authorization_header_value
            if auth.oauth is None:
                auth.oauth = OAuth2TokenResponse.model_validate_json(self.path.read_text(encoding="utf-8-sig"))
            if not auth.oauth.is_valid():
                previous = auth.oauth.refresh_token
                auth.oauth = await auth.refresh_oauth_token()
                if not auth.oauth.refresh_token:
                    auth.oauth.refresh_token = previous
                self.save_oauth()
                auth.user_token = None
            if not auth.user_token or not auth.user_token.is_valid():
                auth.user_token = await auth.request_user_token()
            auth.xsts_token = await auth.request_xsts_token()
            return auth.xsts_token.authorization_header_value
        except (httpx.HTTPError, AuthenticationException, ValueError, OSError, KeyError, IndexError) as error:
            reason = "invalid_json" if isinstance(error, JSONDecodeError) else (
                "unexpected_payload" if isinstance(error, (ValidationError, KeyError, IndexError)) else "sdk_error"
            )
            api_issue("xbox", "authorization", reason)
            raise DomainError("Серверная авторизация Xbox недоступна. Сообщи администратору бота.") from None

    def invalidate(self):
        self.manager.xsts_token = None
        self.manager.user_token = None


async def setup(settings, http):
    auth = XboxAuth(http, settings)
    state = token_urlsafe(24)
    print("Открой ссылку и войди под серверным Microsoft-аккаунтом:")
    print(auth.manager.generate_authorization_url(state))
    redirect = urlsplit(getpass("Вставь полный URL перенаправления: ").strip())
    expected = urlsplit(settings.xbox_redirect_uri)
    query = parse_qs(redirect.query)
    if redirect[:3] != expected[:3] or query.get("state") != [state] or len(query.get("code", [])) != 1:
        raise DomainError("Неверный URL перенаправления или Microsoft не вернул код.")
    await auth.manager.request_tokens(query["code"][0])
    if not auth.manager.oauth.refresh_token:
        raise DomainError("Microsoft не выдал refresh token. Проверь разрешение Xboxlive.offline_access.")
    auth.save_oauth()
    print("Серверный Xbox-аккаунт авторизован.")


async def main():
    settings = Settings()
    if not (settings.xbox_client_id and settings.xbox_client_secret.get_secret_value()):
        raise SystemExit("Укажи XBOX_CLIENT_ID и XBOX_CLIENT_SECRET в .env.")
    try:
        async with httpx.AsyncClient(timeout=20) as http:
            await setup(settings, http)
    except DomainError as error:
        raise SystemExit(str(error)) from None
    except (httpx.HTTPError, AuthenticationException, ValueError, OSError) as error:
        raise SystemExit(f"Не удалось авторизовать Xbox ({type(error).__name__}).") from None


if __name__ == "__main__":
    asyncio.run(main())
