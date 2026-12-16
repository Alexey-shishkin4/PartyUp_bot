import json
import os
from types import SimpleNamespace

import pytest
from aiohttp.test_utils import TestClient, TestServer

from app.miniapp import create_web_app
from app.services.ml_qa import History
from tests.telegram.harness import Harness
from tests.test_miniapp import signed


async def test_qa_private(service, users):
    await users(911)
    await users(912)
    bot = Harness(service).bot
    settings = SimpleNamespace(ml_qa_ids="911", ml_qa_python="")
    path = "/miniapp/api/ml-qa"
    async with TestClient(TestServer(create_web_app(service, bot, qa_settings=settings))) as client:
        assert (await client.get(path)).status == 401
        other = signed(bot.token, 912)
        assert (await client.post(path, headers=other, json={"action": "run"})).status == 403
        assert "ml_qa" not in await (await client.get("/miniapp/api/me", headers=other)).json()
        auth = signed(bot.token, 911)
        assert (await (await client.get(path, headers=auth)).json()) == {"status": "idle"}
        assert (await client.post(path, headers=auth, json={"action": "run", "games": "570=-2"})).status == 400
    async with TestClient(TestServer(create_web_app(service, bot))) as client:
        assert (await client.get(path, headers=auth)).status == 404
    await bot.session.close()


@pytest.mark.skipif(not os.getenv("PARTYUP_QA_TEST_PYTHON"), reason="requires private QA assets")
async def test_qa_browser(service, users, monkeypatch, tmp_path):
    from playwright.async_api import async_playwright, expect

    await users(911)
    bot = Harness(service).bot
    monkeypatch.setattr("app.miniapp_qa.History", lambda: History(tmp_path / "test.sqlite3"))
    settings = SimpleNamespace(ml_qa_ids="911", ml_qa_python=os.environ["PARTYUP_QA_TEST_PYTHON"])
    auth = signed(bot.token, 911)
    sdk = "window.Telegram={WebApp:{initData:" + json.dumps(auth["Authorization"][4:]) + """
      ,ready(){},expand(){},isVersionAtLeast(){return false;},onEvent(){}}};"""
    app = create_web_app(service, bot, qa_settings=settings)
    async with TestServer(app) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 375, "height": 720}, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(server.make_url("/miniapp")))
            await page.click("#open-settings")
            await page.click("#ml-qa > summary")
            await page.click(".qa-body > details > summary")
            await page.fill("#qa-games", "570=900, 730")
            await page.fill("#qa-bio", "Ищу компанию для вечерних игр")
            await page.click("#qa-run")
            await expect(page.locator("#qa-number")).to_be_visible(timeout=120000)
            await page.click("[data-qa=dual]")
            await expect(page.locator("#qa-details")).to_contain_text("Dual → CatBoost")
            await page.click("[data-qa=catboost]")
            await expect(page.locator("[data-qa=catboost]")).to_have_attribute("aria-pressed", "true")
            await expect(page.locator("#qa-features dt")).to_have_count(31)
            await page.click("[data-qa=like]")
            await expect(page.locator("#qa-status")).to_contain_text("Анкета 2 ")
            await page.click("[data-qa=dual]")
            await expect(page.locator("#qa-status")).to_contain_text("Анкета 1 ")
            assert await page.locator("#ml-qa").evaluate("e => e.scrollWidth <= e.clientWidth + 1")
            assert not (await service.profiles.user_by_telegram(911)).bio
        finally:
            await browser.close()
            await bot.session.close()
