import asyncio
import os
from time import perf_counter

import pytest

from app.services.ml_qa import History, Run
from app.telegram.routers import ml_qa
from tests.telegram.harness import Harness


def test_order_and_exclusions():
    data = {"results": {mode: {"recommendations": [{"user_id": -1}], "tail_bio": [-2], "tail_games": [-3]}
                        for mode in ml_qa.MODES},
            "cards": {str(-i): {"age": 20 + i, "gender": "female"} for i in range(1, 4)}}
    run = Run(data, ())
    filters = dict(age_min=18, age_max=35, looking_for="any")
    assert run.current("dual", 0, {-1}, filters)[1]["channel"] == "tail_bio"
    assert run.current("games", 0, {-1, -2}, filters)[1]["channel"] == "tail_games"
    del data["cards"]["-3"]
    assert run.current("games", 0, {-1, -2}, filters)[1] is None
    assert run.current("catboost", 0, set(), dict(filters, age_max=20))[1] is None


async def test_worker_failure(service, users, monkeypatch, tmp_path):
    await users(901)
    monkeypatch.setenv("ML_QA_IDS", "901")
    monkeypatch.setenv("ML_QA_PYTHON", str(tmp_path / "missing-python"))
    monkeypatch.setattr("app.services.ml_qa.catalog_stamp", lambda: (1, 1))
    monkeypatch.setattr(ml_qa, "History", lambda: History(tmp_path / "runs.sqlite3"))
    bot = Harness(service)
    try:
        await bot.update(901, "/mlqa")
        await bot.update(901, callback=bot.sent()[-1].reply_markup.inline_keyboard[0][0].callback_data)
        async with asyncio.timeout(10):
            while bot.sent()[-1].text.startswith("Считаю"):
                await asyncio.sleep(.05)
        assert bot.sent()[-1].text == ml_qa.ERROR
        await bot.update(901, "/start")
        assert bot.sent()[-1].text != ml_qa.ERROR
    finally:
        await bot.dp.emit_shutdown()
        await bot.bot.session.close()


@pytest.mark.skipif(not os.getenv("PARTYUP_QA_TEST_PYTHON"), reason="requires private QA assets")
async def test_private_flow(service, users, monkeypatch, tmp_path):
    await users(901)
    monkeypatch.setenv("ML_QA_IDS", "901")
    monkeypatch.setenv("ML_QA_PYTHON", os.environ["PARTYUP_QA_TEST_PYTHON"])
    monkeypatch.setattr(ml_qa, "History", lambda: History(tmp_path / "runs.sqlite3"))
    bot = Harness(service)

    def button(action):
        return next(b.callback_data for row in bot.sent()[-1].reply_markup.inline_keyboard
                    for b in row if b.callback_data.endswith(":" + action))

    async def click(action):
        await bot.update(901, callback=button(action))

    async def compute():
        await click("run")
        async with asyncio.timeout(150):
            while bot.sent()[-1].text.startswith("Считаю"):
                await asyncio.sleep(.05)
        if not bot.sent()[-1].text.startswith("🧪"):
            pytest.fail("worker did not return a QA card", pytrace=False)

    try:
        await bot.update(902, "/mlqa")
        assert bot.sent()[-1].text == "Нет доступа."
        await bot.update(901, "/mlqa")
        await click("toggle")
        await bot.update(901, "/mlbio Ищу спокойную компанию для вечерних игр")
        await bot.update(901, "/mlgames 570=900, 730")
        await compute()
        assert "Прогон" not in bot.sent()[-1].text
        await click("toggle")
        await click("dual")
        await click("features")
        assert "game_score =" in bot.sent()[-1].text
        token = button("like")
        start = perf_counter()
        await bot.update(901, callback=token)
        print("cached delivery ms", round((perf_counter() - start) * 1000, 2))
        count = len(bot.sent())
        await bot.update(901, callback=token)
        assert len(bot.sent()) == count
        await click("catboost")
        assert "Dual → CatBoost" in bot.sent()[-1].text
        await click("dual")
        assert "2/" in bot.sent()[-1].text.splitlines()[0]
        await click("reset")
        assert "1/" in bot.sent()[-1].text.splitlines()[0]
        await click("block")
        await click("reset")
        assert "2/" in bot.sent()[-1].text.splitlines()[0]
        await bot.update(901, "/mlbio -")
        await compute()
        assert not (await service.profiles.user_by_telegram(901)).bio
    finally:
        await bot.dp.emit_shutdown()
        await bot.bot.session.close()
