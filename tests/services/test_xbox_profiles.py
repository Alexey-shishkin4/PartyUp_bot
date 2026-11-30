from datetime import datetime

import pytest

from app.domain.errors import DomainError
from app.domain.xbox import XboxSnapshot, XboxTitleData


def test_xbox_saves_null_minutes_and_publishes_recent_games(service, users):
    user = users(1001)
    now = datetime(2026, 11, 30, 12)
    snapshot = XboxSnapshot("123", "Player#1234", now, [
        XboxTitleData(1, "Example Xbox game", ["XboxOne"], now),
        XboxTitleData(2, "Another Xbox game", ["PC"], now, minutes=0),
    ])
    service.xbox.save(user.id, snapshot, expected=None)
    account = service.xbox.get(user.id)
    service.xbox.save(user.id, snapshot, expected=(account.id, account.checked_at))
    assert account.external_account_id == "123"
    assert {title.title_id: title.minutes for title in service.xbox.titles(account.id)} == {1: None, 2: 0}
    assert "Example Xbox game" in service.profiles.public_profile(user)["games"]
    service.xbox.disconnect(user.id)
    assert service.xbox.get(user.id) is None
    assert service.xbox.titles(account.id) == []
    with pytest.raises(DomainError, match="изменилась"):
        service.xbox.save(user.id, snapshot, expected=(account.id, account.checked_at))
