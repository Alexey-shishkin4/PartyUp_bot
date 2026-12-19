import json
import os
import re
from asyncio import Event, gather, wait_for
from datetime import datetime, timezone
from io import BytesIO

from aiohttp.test_utils import TestServer
from PIL import Image, ImageDraw
from playwright.async_api import async_playwright, expect

from app.config import ROOT
from app.domain.errors import DomainError
from app.domain.faceit import FaceitStats
from app.domain.fortnite import EpicAccount, FortniteSnapshot
from app.domain.xbox import XboxSnapshot
from app.miniapp import create_web_app
from app.persistence.models import utcnow
from app.services.game_accounts import GameAccounts
from tests.telegram.harness import Harness
from tests.test_miniapp import signed


async def test_startup_flower_stays_visible_when_animation_cannot_load():
    async with TestServer(create_web_app()) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            release_deck, fallback_requested = Event(), Event()

            async def delay_deck(route):
                await release_deck.wait()
                await route.continue_()

            async def fail_fallback(route):
                fallback_requested.set()
                await route.abort("timedout")

            await page.route("**/miniapp/deck", delay_deck)
            await page.route("**/miniapp/intro?*", fail_fallback)
            await page.route("**/miniapp/assets/*/rose-ascii.bin", lambda route: route.abort("timedout"))
            try:
                await page.goto(str(server.make_url("/miniapp/demo")))
                await wait_for(fallback_requested.wait(), timeout=6)
                await page.wait_for_function("""() => !document.querySelector('#startup-animation img').hasAttribute('src')""")
                flower = page.locator(".startup-flower-preview pre")
                await expect(flower).to_be_visible()
                box = await flower.bounding_box()
                assert abs(box["x"] + box["width"] / 2 - 195) <= 1
                assert abs(box["y"] + box["height"] / 2 - 422) <= 1
                disk = await page.locator(".startup-sun").bounding_box()
                wordmark = await page.locator(".startup-brand .brand-name").bounding_box()
                assert abs(disk["x"] + disk["width"] / 2 - 195) <= 1
                assert disk["y"] < wordmark["y"] < disk["y"] + disk["height"] < box["y"]
            finally:
                release_deck.set()
            await expect(page.locator("#loading")).to_be_hidden()
        finally:
            await browser.close()


async def test_polling_backs_off_and_write_failure_is_not_retried(service, users):
    player = await users(715)
    harness = Harness(service)
    auth = signed(harness.bot.token, player.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page()
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(server.make_url("/miniapp")))
            assert await page.evaluate("""() => {
              const realNow = Date.now;
              const realRandom = Math.random;
              try {
                let now = 1_000_000;
                Date.now = () => now;
                Math.random = () => .5;
                const backoff = pollingBackoff(8000);
                backoff.failure({status: 503, retryAfter: 20});
                now += 19_999;
                if (backoff.ready() || backoff.ready(true)) return false;
                now += 1;
                if (!backoff.ready()) return false;
                backoff.failure({status: 429});
                now += 31_999;
                if (backoff.ready() || !backoff.ready(true)) return false;
                now += 1;
                if (!backoff.ready()) return false;
                for (let i = 0; i < 8; i++) backoff.failure({network: true});
                now += 60_000;
                if (!backoff.ready()) return false;
                backoff.success();
                backoff.failure({status: 400});
                return backoff.ready();
              } finally {
                Date.now = realNow;
                Math.random = realRandom;
              }
            }""")
            writes = []

            async def fail_write(route):
                writes.append(route.request.method)
                await route.fulfill(status=503, headers={"Retry-After": "1", "X-AltTab-Outcome": "unknown"})

            await page.route("**/miniapp/api/party/stop/12", fail_write)
            outcome = await page.evaluate("""async () => {
              try { await api('party/stop/12', 'POST', {}); }
              catch (error) { return [error.outcome, error.retryAfter]; }
            }""")
            assert outcome == ["unknown", 1] and writes == ["POST"]
        finally:
            await browser.close()


async def test_city_panorama_moves_one_viewport_per_tab_and_fills_wide_screens():
    async with TestServer(create_web_app()) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.goto(str(server.make_url("/miniapp/demo")))
            city = page.locator(".city-panorama")
            track = city.locator(".city-track")
            far_track = city.locator(".city-far-track")
            await expect(city).to_be_visible()
            await expect(city).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            await expect(city).to_have_css("background-image", "none")
            await expect(city).to_have_css("pointer-events", "none")
            await expect(track.locator(".city-walls")).to_have_attribute("d", re.compile(r".+"))
            mobile = await city.bounding_box()
            assert mobile["x"] == 0 and mobile["width"] == 390
            assert mobile["y"] + mobile["height"] < (await page.locator("nav button").first.bounding_box())["y"]
            await page.evaluate("""() => {
                Object.assign(document.querySelector("main").style, {
                    position: "relative", zIndex: "1", background: "rgb(20, 40, 60)",
                });
                document.querySelector(".city-panorama .city-walls").style.fill = "rgb(245, 50, 90)";
            }""")
            strip = await page.screenshot(clip={
                "x": 195, "y": round(mobile["y"] + mobile["height"]) - 1, "width": 1, "height": 1,
            })
            with Image.open(BytesIO(strip)) as sample:
                assert sample.convert("RGB").getpixel((0, 0)) == (245, 50, 90)
            mobile_buildings = await track.locator(".city-walls").get_attribute("d")
            for index, name in enumerate(("feed", "matches", "party", "profile")):
                await page.locator(f"[data-tab={name}]").click()
                await expect(track).to_have_css("transform", f"matrix(1, 0, 0, 1, {-index * 390}, 0)")
            await page.evaluate("document.documentElement.style.setProperty('--tg-viewport-height', '710px')")
            await page.locator("[data-tab=party]").click()
            await page.wait_for_function("""() => {
                const nav = document.querySelector("nav").getBoundingClientRect();
                const city = document.querySelector(".city-panorama").getBoundingClientRect();
                return nav.bottom === 710 && Math.abs(nav.top - city.bottom) < 1;
            }""")
            await page.locator("[data-tab=profile]").click()
            await page.evaluate("document.documentElement.style.removeProperty('--tg-viewport-height')")

            await page.set_viewport_size({"width": 1920, "height": 1080})
            await expect(track).to_have_css("transform", "matrix(1, 0, 0, 1, -5760, 0)")
            desktop = await city.bounding_box()
            assert desktop["width"] == 1920 and desktop["height"] == mobile["height"]
            assert len(await track.locator(".city-walls").get_attribute("d")) > len(mobile_buildings)
            assert await page.evaluate("document.documentElement.scrollWidth === innerWidth")

            await page.emulate_media(reduced_motion="no-preference")
            await page.locator("[data-tab=party]").click()
            await page.wait_for_function("""() => {
                const track = document.querySelector(".city-track");
                const x = new DOMMatrix(getComputedStyle(track).transform).m41;
                return x > -5760 && x < -3840;
            }""")
            await expect(track).to_have_css("transform", "matrix(1, 0, 0, 1, -3840, 0)")
            await expect(far_track).to_have_css("transform", "matrix(1, 0, 0, 1, -2380.8, 0)")
            await expect(page.locator("#sky-stars")).to_have_css("transform", "matrix(1, 0, 0, 1, -72, 0)")

            await page.set_viewport_size({"width": 390, "height": 640})
            await page.locator("[data-tab=profile]").click()
            await page.wait_for_function("""() => {
                const root = document.documentElement;
                const clip = getComputedStyle(root, "::view-transition").clipPath;
                const inset = Math.ceil(innerHeight - document.querySelector("nav").getBoundingClientRect().top);
                return document.getAnimations().some(animation => animation.animationName === "panel-in")
                    && getComputedStyle(root, "::view-transition-group(tab-city)").width === `${innerWidth}px`
                    && clip === `inset(0px 0px ${inset}px)`;
            }""")
            await expect(page.locator("#profile")).to_be_visible()
            await expect(page.locator("#profile")).to_have_css("animation-name", "none")
            await expect(page.locator("#editor")).to_have_css("animation-name", "none")
            await expect(page.locator("html")).not_to_have_attribute("data-tab-motion", re.compile(".+"))
            profile_top = (await page.locator("main").bounding_box())["y"]
            await page.locator("[data-tab=matches]").click()
            await page.wait_for_function("""() => {
                const root = document.documentElement;
                const panel = document.getAnimations().find(animation => animation.animationName === "panel-in");
                if (!panel) return false;
                const [x, y = "0"] = panel.effect.getKeyframes()[0].translate.split(" ");
                return parseFloat(x) === -20 && parseFloat(y) === 0 &&
                    getComputedStyle(root, "::view-transition-group(tab-panel)").animationName === "none";
            }""")
            await expect(page.locator("#matches")).to_be_visible()
            assert abs((await page.locator("main").bounding_box())["y"] - profile_top) <= 1
        finally:
            await browser.close()


async def test_sky_follows_local_time_and_scene_controls_persist():
    async with TestServer(create_web_app()) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, timezone_id="Asia/Novosibirsk")
            await page.clock.set_fixed_time(datetime(2026, 12, 7, 5, tzinfo=timezone.utc))
            await page.goto(str(server.make_url("/miniapp/demo")))
            await expect(page.locator("html")).to_have_attribute("data-sky-period", "day")
            await expect(page.locator("#sky-stars")).to_have_css("opacity", "0")
            await expect(page.locator("#sky-stars i").first).to_be_hidden()
            async def check_night_windows(opacity):
                for layer in (".city-track", ".tower-windows"):
                    windows = page.locator(f"{layer} > .city-windows-night")
                    await expect(windows).to_have_attribute("d", re.compile(".+"))
                    await expect(windows).to_have_css("opacity", opacity)

            await check_night_windows("0")
            sun = page.locator("#sky-sun")
            await expect(sun).to_have_css("opacity", "0.83")
            scatter = page.locator(".night-sky .sun-scatter")
            await expect(scatter).to_have_css("opacity", "1")
            await expect(page.locator(".city-panorama")).to_be_visible()
            high_sun = await sun.bounding_box()
            skyline = await page.locator(".city-panorama").bounding_box()
            assert high_sun["height"] >= 72
            assert high_sun["y"] < skyline["y"] < high_sun["y"] + high_sun["height"]
            assert abs(high_sun["x"] + high_sun["width"] / 2 - 195) < 1
            await expect(page.locator("#scene-local-time")).to_have_text("День · 12:00")
            await expect(page.locator(".drift-cloud-far")).to_have_css("animation-duration", "125s")
            await expect(page.locator(".drift-cloud-near")).to_have_css("animation-duration", "64s")
            layers = page.locator(".drift-cloud-near > .cloud-frame")
            await expect(layers).to_have_count(2)
            await expect(layers.last).to_have_css("animation-name", "cloud-frame")
            frames = await layers.evaluate_all("""layers => {
                const animations = layers.map(layer => layer.getAnimations()[0]);
                const times = animations.map(animation => animation.currentTime);
                const frames = [];
                const delay = animations[0].effect.getTiming().delay;
                animations.forEach(animation => animation.pause());
                for (const phase of [1000, 9000, 6650, 7100, 7550]) {
                    animations.forEach(animation => { animation.currentTime = 16000 + phase + delay; });
                    frames.push(layers.map(layer => Number(getComputedStyle(layer).opacity)));
                }
                animations.forEach((animation, index) => {
                    animation.currentTime = times[index];
                    animation.play();
                });
                return frames;
            }""")
            for index, frame in enumerate(frames[:2]):
                assert frame[index] == 1 and sum(frame) == 1
            start, middle, end = frames[2:]
            assert 0 < end[0] < middle[0] < start[0] < 1
            assert 0 < start[1] < middle[1] < end[1] < 1
            for frame in (start, middle, end):
                assert abs(sum(frame) - 1) < .01
            await expect(layers.first).to_have_css("mix-blend-mode", "plus-lighter")
            clouds = page.locator("#sky-clouds > svg")
            await expect(clouds).to_have_count(3)
            assert await clouds.evaluate_all("""clouds => clouds.every(cloud => {
                const timings = [...cloud.children].map(layer => layer.getAnimations()[0].effect.getTiming());
                return timings.length === 2 && timings.every(timing => timing.duration === 16000) &&
                    Math.abs(timings[0].delay - timings[1].delay - 8000) < .1;
            })""")
            contours = await page.locator("#sky-clouds .cloud-shade").evaluate_all(
                "paths => paths.map(path => path.getAttribute('d'))",
            )
            assert all(contours) and len(set(contours)) == 6
            all_layers = page.locator("#sky-clouds .cloud-frame")
            await all_layers.evaluate_all("layers => layers.forEach(layer => layer.getAnimations()[0].updatePlaybackRate(10))")
            await page.wait_for_function("""known =>
                [...document.querySelectorAll("#sky-clouds > svg")].every(cloud =>
                    [...cloud.querySelectorAll(".cloud-shade")].some(path => !known.includes(path.getAttribute("d"))))
            """, arg=contours)
            await all_layers.evaluate_all("layers => layers.forEach(layer => layer.getAnimations()[0].updatePlaybackRate(1))")
            far_cloud = page.locator(".drift-cloud-far")
            sky_height = await far_cloud.evaluate("""async cloud => {
                const crossing = cloud.getAnimations().find(animation => animation.animationName === "cloud-crossing");
                await crossing.ready;
                const {duration, delay} = crossing.effect.getTiming();
                const before = parseFloat(cloud.style.getPropertyValue("--cloud-y"));
                crossing.currentTime = duration + delay - 30;
                return before;
            }""")
            await page.wait_for_function("""before => {
                const cloud = document.querySelector(".drift-cloud-far");
                return Math.abs(parseFloat(cloud.style.getPropertyValue("--cloud-y")) - before) > .09;
            }""", arg=sky_height)
            await page.set_viewport_size({"width": 1920, "height": 900})
            await expect(clouds).to_have_count(14)
            wide_sun = await sun.bounding_box()
            wide_skyline = await page.locator(".city-panorama").bounding_box()
            assert wide_sun["y"] < wide_skyline["y"] < wide_sun["y"] + wide_sun["height"]
            await page.wait_for_function("""() => {
                const skyline = document.querySelector(".city-panorama").getBoundingClientRect().top;
                const clouds = [...document.querySelectorAll("#sky-clouds > svg")]
                    .map(cloud => cloud.getBoundingClientRect());
                const stars = document.querySelector("#sky-stars").getBoundingClientRect();
                return clouds.some(cloud => cloud.top < skyline * .3) &&
                    clouds.some(cloud => cloud.top > skyline * .65) &&
                    clouds.every(cloud => cloud.bottom <= skyline) &&
                    stars.bottom < skyline * .52;
            }""")
            assert await page.locator("#sky-stars i:not([hidden])").evaluate_all("""stars =>
                new Set(stars.map(star => Math.floor((parseFloat(star.style.getPropertyValue("--star-y")) - 3) / 23))).size === 4
            """)
            await page.set_viewport_size({"width": 390, "height": 844})
            await expect(clouds).to_have_count(3)
            assert "linear-gradient" in await page.locator("body").evaluate(
                'body => getComputedStyle(body, "::before").backgroundImage'
            )

            await page.clock.set_fixed_time(datetime(2026, 12, 7, 17, tzinfo=timezone.utc))
            await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
            await expect(page.locator("html")).to_have_attribute("data-sky-period", "night")
            await expect(page.locator("#sky-stars")).to_have_css("opacity", "1")
            await expect(page.locator("#sky-stars i").first).to_be_visible()
            await check_night_windows("1")
            await expect(sun).to_have_css("opacity", "0")
            await expect(scatter).to_have_css("opacity", "0")
            assert (await sun.bounding_box())["y"] > skyline["y"] + skyline["height"]
            await expect(page.locator("#sky-stars i").first).to_have_css("animation-name", "star-twinkle")
            await expect(page.locator("#sky-stars i").first).to_have_css("width", "5px")

            await page.locator("#open-settings").click()
            await page.locator("#scene-settings summary").click()
            preview = page.locator("#sun-time")
            preview_background = await page.locator(".scene-preview").evaluate(
                "scene => getComputedStyle(scene).backgroundImage",
            )
            for minutes, phase in ((360, "dawn"), (720, "day"), (1080, "dusk")):
                await preview.fill(str(minutes))
                await expect(page.locator("html")).to_have_attribute("data-sky-period", phase)
                await expect(page.locator("#sun-time-value")).to_have_text(f"{minutes // 60:02}:00")
                if minutes == 360:
                    sunrise = await sun.bounding_box()
                elif minutes == 720:
                    await check_night_windows("0")
                else:
                    sunset = await sun.bounding_box()
            assert sunrise["x"] == high_sun["x"] == sunset["x"]
            assert high_sun["y"] < sunrise["y"]
            assert abs(sunrise["y"] - sunset["y"]) <= 1
            assert await page.locator(".scene-preview").evaluate(
                "scene => getComputedStyle(scene).backgroundImage",
            ) != preview_background
            await preview.fill("350")
            await expect(page.locator("#sun-time-value")).to_have_text("05:50")
            await page.wait_for_function("""() => {
                const sun = parseFloat(getComputedStyle(document.querySelector("#sky-sun")).opacity);
                const scatter = parseFloat(getComputedStyle(document.querySelector(".night-sky .sun-scatter")).opacity);
                const preview = parseFloat(getComputedStyle(document.querySelector(".scene-preview .sun-scatter")).opacity);
                return sun > .38 && sun < .45 && Math.abs(sun - scatter * .83) < .01 && Math.abs(scatter - preview) < .01;
            }""")
            await page.locator("#sun-time-auto").click()
            await expect(page.locator("#scene-local-time")).to_have_text("Ночь · 00:00")
            await check_night_windows("1")
            await page.locator("#background-dots").uncheck()
            await expect(page.locator("body")).to_have_css("background-image", "none")
            shape_interval = page.locator("#cloud-shape-interval")
            await expect(shape_interval).to_have_value("8")
            await expect(page.locator('output[for="cloud-shape-interval"]')).to_have_text("8 с")
            await page.locator("#cloud-speed").press("Home")
            await page.wait_for_function("""() =>
                document.querySelector(".drift-cloud-near").getAnimations()[0].playbackRate === 0 &&
                document.querySelector(".drift-cloud-near .cloud-frame").getAnimations()[0].playbackRate === 1
            """)
            await shape_interval.press("Home")
            await expect(page.locator('output[for="cloud-shape-interval"]')).to_have_text("4 с")
            await page.wait_for_function("""() =>
                document.querySelector(".drift-cloud-near").getAnimations()[0].playbackRate === 0 &&
                document.querySelector(".drift-cloud-near .cloud-frame").getAnimations()[0].playbackRate === 2
            """)
            near_cloud = page.locator(".drift-cloud-near")
            await near_cloud.evaluate("""cloud => {
                const crossing = cloud.getAnimations()[0];
                const {duration, delay} = crossing.effect.getTiming();
                crossing.currentTime = delay + duration * 1.5;
            }""")
            cloud_x = (await near_cloud.bounding_box())["x"]
            await page.locator("#cloud-speed").press("End")
            await page.wait_for_function("""() =>
                document.querySelector(".drift-cloud-near").getAnimations()[0].playbackRate === 2 &&
                document.querySelector(".drift-cloud-near .cloud-frame").getAnimations()[0].playbackRate === 2
            """)
            assert abs((await near_cloud.bounding_box())["x"] - cloud_x) < 10
            await shape_interval.fill("16")
            await page.wait_for_function("""() =>
                document.querySelector(".drift-cloud-near").getAnimations()[0].playbackRate === 2 &&
                document.querySelector(".drift-cloud-near .cloud-frame").getAnimations()[0].playbackRate === .5
            """)
            await shape_interval.press("Home")
            await page.locator("#cloud-speed").press("Home")
            await page.locator("#cloud-size").press("Home")
            await expect(near_cloud).to_have_css("width", "55.5px")
            small_cloud = await near_cloud.bounding_box()
            await page.locator("#cloud-size").press("End")
            await expect(near_cloud).to_have_css("width", "194.25px")
            large_cloud = await near_cloud.bounding_box()
            assert abs((small_cloud["y"] + small_cloud["height"] / 2) -
                       (large_cloud["y"] + large_cloud["height"] / 2)) <= 1
            await expect(clouds).to_have_count(3)
            await page.locator("#cloud-density").press("Home")
            await expect(clouds).to_have_count(0)
            await page.locator("#cloud-density").press("End")
            await expect(clouds).to_have_count(6)
            await page.locator("#twinkle-speed").press("End")
            await expect(page.locator("#sky-stars i").first).to_have_css("animation-duration", "0.75s")
            await page.locator("#twinkle-speed").press("Home")
            await expect(page.locator("#sky-stars i").first).to_have_css("animation-play-state", "paused")
            await page.locator("#star-count").press("End")
            await expect(page.locator("#sky-stars i:not([hidden])")).to_have_count(48)
            await page.locator("#building-height").press("End")
            await expect(page.locator(".city-panorama")).to_have_css("height", "55px")
            walls = page.locator(".city-track .city-walls")
            before = await walls.get_attribute("d")
            await page.locator("#building-width").press("Home")
            await expect(walls).not_to_have_attribute("d", before)
            before = await walls.get_attribute("d")
            await page.locator("#building-density").press("End")
            await expect(walls).not_to_have_attribute("d", before)
            assert (await walls.get_attribute("d")).count("M") > before.count("M")

            await page.reload()
            await expect(clouds).to_have_count(6)
            await expect(page.locator("#sky-stars i:not([hidden])")).to_have_count(48)
            await expect(page.locator(".city-panorama")).to_have_css("height", "55px")
            await page.locator("#open-settings").click()
            await page.locator("#scene-settings summary").click()
            await expect(page.locator("#building-width")).to_have_value("65")
            await expect(page.locator("#cloud-size")).to_have_value("175")
            await expect(shape_interval).to_have_value("4")
            await expect(page.locator("#building-density")).to_have_value("145")
            await expect(page.locator("#twinkle-speed")).to_have_value("0")
            await expect(page.locator("#background-dots")).not_to_be_checked()
            await expect(page.locator("body")).to_have_css("background-image", "none")
            scroller = page.locator("#app-settings .settings-body")
            await scroller.evaluate("async body => { body.scrollTop = 260; await new Promise(requestAnimationFrame); }")
            saved_scroll = await scroller.evaluate("body => body.scrollTop")
            assert saved_scroll > 0
            await page.get_by_role("button", name="Закрыть настройки").click()
            await page.locator("#open-settings").click()
            assert await scroller.evaluate("body => body.scrollTop") == saved_scroll
            await expect(page.locator("#app-settings")).to_have_css("animation-name", "none")
            wheel = await page.evaluate("""() => [true, false].map(ctrlKey =>
                window.dispatchEvent(new WheelEvent("wheel", {ctrlKey, cancelable: true}))
            )""")
            assert wheel == [False, True]
            await page.locator("#scene-reset").click()
            await expect(shape_interval).to_have_value("8")
            await expect(page.locator("#background-dots")).to_be_checked()
            await expect(page.locator("#sun-time-auto")).to_be_disabled()
            await expect(clouds).to_have_count(3)
            await expect(page.locator(".drift-cloud-near")).to_have_css("width", "111px")
            await expect(page.locator("#sky-stars i:not([hidden])")).to_have_count(24)
            await expect(page.locator(".city-panorama")).to_have_css("height", "42px")
        finally:
            await browser.close()


async def test_tower_heart_only_lights_on_a_mutual_like():
    async with TestServer(create_web_app()) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.goto(str(server.make_url("/miniapp/demo")))
            await page.locator("[data-tab=matches]").click()
            hearts = await page.locator("#match-empty .empty-art use").evaluate_all(
                'icons => icons.map(icon => icon.getBoundingClientRect().toJSON())'
            )
            assert hearts[0]["right"] < hearts[1]["left"]
            await page.locator("[data-tab=feed]").click()
            tower_heart = page.locator(".city-heart")
            await expect(tower_heart).to_have_css("opacity", "0")
            await expect(tower_heart).to_have_css("animation-name", "none")
            player = page.locator("#player")
            await player.press("ArrowRight")
            await expect(page.locator("#mutual")).to_be_visible()
            await expect(tower_heart).to_have_css("opacity", "1")
            await expect(tower_heart).to_have_css("opacity", "0", timeout=2500)
            await page.locator("#continue").click()
            await player.press("ArrowRight")
            await expect(page.locator("#mutual")).to_be_hidden()
            await expect(tower_heart).to_have_css("opacity", "0")
        finally:
            await browser.close()


async def test_game_accounts_is_opened_from_profile_and_updates_linked_logos(service, users):
    player = await users(714)
    calls = []

    async def xbox(name, *, xuid, previous):
        calls.append(name)
        return XboxSnapshot("42", name, utcnow(), [])

    accounts = GameAccounts(service, xbox=xbox)
    harness = Harness(service)
    auth = signed(harness.bot.token, player.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with harness.bot.context(), TestServer(create_web_app(service, harness.bot, accounts=accounts)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(server.make_url("/miniapp")))
            await page.locator("[data-tab=profile]").click()
            manage = page.get_by_role("button", name="Управлять аккаунтами")
            await expect(page.locator("nav button")).to_have_count(4)
            async with page.expect_request("**/miniapp/api/accounts"):
                await manage.click()
            screen = page.locator("#game-accounts")
            await expect(screen.get_by_role("heading", name="Игровые аккаунты.")).to_be_visible()
            await expect(page.locator("#profile")).to_be_hidden()
            assert calls == []
            await screen.get_by_role("button", name="Подключить Xbox").click()
            dialog = page.get_by_role("dialog", name="Подключить Xbox")
            await dialog.get_by_role("textbox", name="Gamertag").fill("Player#1234")
            await dialog.get_by_role("button", name="Подключить").click()
            await expect(screen.get_by_text("Player#1234")).to_be_visible()
            assert calls == ["Player#1234"]

            await page.locator("#go-back").click()
            await expect(manage).to_be_focused()
            await expect(page.locator("#profile-account-logos").get_by_role("img", name="Xbox")).to_be_visible()
            await manage.click()
            await screen.get_by_role("button", name="Отключить Xbox").click()
            dialog = page.get_by_role("dialog", name="Отключить Xbox")
            await dialog.get_by_role("button", name="Отмена").click()
            await expect(screen.get_by_text("Player#1234")).to_be_visible()
            await screen.get_by_role("button", name="Отключить Xbox").click()
            await dialog.get_by_role("button", name="Отключить").click()
            await expect(screen.get_by_role("button", name="Подключить Xbox")).to_be_visible()
            assert await service.xbox.get(player.id) is None
            assert calls == ["Player#1234"]
        finally:
            await browser.close()


async def test_epic_account_errors_are_visible_without_closing_the_form(service, users):
    player = await users(715)
    epic = EpicAccount("a" * 32, "ИГРОК ПРОФИЛЯ")
    await service.fortnite.save(player.id, FortniteSnapshot(epic, utcnow()))
    calls = []

    async def fortnite(nickname, *, account_id):
        calls.append((nickname, account_id))
        raise DomainError("Профиль Epic не найден.")

    accounts = GameAccounts(service, fortnite=fortnite)
    harness = Harness(service)
    auth = signed(harness.bot.token, player.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with harness.bot.context(), TestServer(create_web_app(service, harness.bot, accounts=accounts)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844})
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(server.make_url("/miniapp")))
            await page.locator("[data-tab=profile]").click()
            await expect(page.locator("#profile-account-logos").get_by_role("img", name="Fortnite")).to_be_visible()
            await page.get_by_role("button", name="Управлять аккаунтами").click()
            await expect(page.locator("#connected-game-accounts")).to_contain_text(epic.display_name)
            await expect(page.get_by_role("button", name="Подключить Fortnite")).to_have_count(0)
            await page.get_by_role("button", name="Сменить Fortnite").click()
            dialog = page.get_by_role("dialog", name="Сменить Fortnite")
            nickname = dialog.get_by_role("textbox", name="Ник Epic Games")
            status = dialog.get_by_role("status")
            await nickname.fill(epic.display_name.lower())
            await dialog.get_by_role("button", name="Сохранить").click()
            await expect(status).to_contain_text("Этот аккаунт Epic уже подключён.")
            await expect(dialog).to_be_visible()
            assert calls == []

            await nickname.fill("Другой игрок")
            await dialog.get_by_role("button", name="Сохранить").click()
            await expect(status).to_have_text("Профиль Epic не найден.")
            await expect(status).to_have_attribute("data-error", "")
            await expect(nickname).to_have_value("Другой игрок")
            assert calls == [("Другой игрок", None)]
            assert (await service.fortnite.get(player.id)).account.display_name == epic.display_name
        finally:
            await browser.close()


async def test_party_filter_discards_stale_responses_and_keeps_catalog(service, users):
    viewer, a, b = [await users(i) for i in range(696, 699)]
    for offset in range(19):
        host = await users(1100 + offset)
        await service.party.create(host.id, 730, 1, 1, f"Другое лобби {offset}", True)
    await service.party.create(a.id, 730, 1, 1, "Матч CS2", True)
    await service.party.create(b.id, 570, 1, 1, "Матч Dota", True)
    harness = Harness(service)
    auth = signed(harness.bot.token, viewer.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        cs2, dota, release_cs2, release_dota = Event(), Event(), Event(), Event()
        requests = []

        async def hold(route):
            requests.append(route.request.url)
            if "game=730" in route.request.url:
                cs2.set()
                await release_cs2.wait()
            elif "game=570" in route.request.url:
                dota.set()
                await release_dota.wait()
            await route.continue_()

        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.route(re.compile(r"/miniapp/api/party(?:\?.*)?$"), hold)
            await page.goto(str(server.make_url("/miniapp")))
            await page.locator("[data-tab=party]").click()
            listings = page.locator("#party-lobbies")
            await expect(listings.get_by_text("Матч CS2")).to_be_visible()
            picker = page.get_by_role("button", name="Фильтр по игре")
            await picker.click()
            await page.get_by_role("option", name="Counter-Strike 2").click()
            await wait_for(cs2.wait(), timeout=6)
            await picker.click()
            await page.get_by_role("option", name="Dota 2").click()
            release_cs2.set()
            await wait_for(dota.wait(), timeout=6)
            await expect(listings).to_have_text("Загружаем лобби…")
            release_dota.set()
            await expect(listings.get_by_text("Матч Dota")).to_be_visible()
            await expect(listings.get_by_text("Матч CS2")).to_have_count(0)
            assert all("catalog=0" in url for url in requests if "game=" in url)
            await picker.click()
            await page.get_by_role("option", name="Все игры").click()
            await expect(page.locator("#party-pagination")).to_contain_text("1 / 2")
            await expect(listings.locator(".party-lobby")).to_have_count(20)
            await page.get_by_role("button", name="Дальше →").click()
            await expect(page.locator("#party-pagination")).to_contain_text("2 / 2")
            await expect(listings.locator(".party-lobby")).to_have_count(1)
            await expect(listings.get_by_text("Другое лобби 0")).to_be_visible()
        finally:
            release_cs2.set()
            release_dota.set()
            await browser.close()


async def test_manual_party_filter_skips_polling_delay_but_respects_retry_after(service, users):
    player, host = await users(9071), await users(9072)
    await service.party.create(host.id, 730, 1, 1, "Контрольное лобби", True)
    harness = Harness(service)
    auth = signed(harness.bot.token, player.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        calls = []

        async def respond(route):
            url = route.request.url
            calls.append(url)
            if "game=730" in url:
                await route.fulfill(status=503, body="Busy")
            elif "game=570" in url:
                await route.fulfill(status=429, headers={"Retry-After": "2"}, body="Слишком много запросов.")
            else:
                await route.continue_()

        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.route(re.compile(r"/miniapp/api/party(?:\?.*)?$"), respond)
            await page.goto(str(server.make_url("/miniapp")))
            await page.locator("[data-tab=party]").click()
            listing = page.locator("#party-lobbies").get_by_text("Контрольное лобби")
            await expect(listing).to_be_visible()
            picker = page.get_by_role("button", name="Фильтр по игре")
            status = page.locator("#party-status")
            await picker.click()
            await page.get_by_role("option", name="Counter-Strike 2").click()
            await expect(status).to_contain_text("временно недоступен")
            await picker.click()
            await page.get_by_role("option", name="Dota 2").click()
            await expect(status).to_have_text("Слишком много запросов.", timeout=1500)
            seen = len(calls)
            await picker.click()
            await page.get_by_role("option", name="Все игры").click()
            await expect(status).to_contain_text("Сервер попросил подождать")
            assert len(calls) == seen
            await expect(listing).to_be_visible(timeout=5000)
            await expect(status).to_be_empty()
            assert len(calls) == seen + 1
        finally:
            await browser.close()


async def test_party_tab_browses_creates_and_accepts_lobby_requests(service, users, steam_library):
    a, b, c = await users(701), await users(702), await users(703)
    await steam_library(a.id, [{"appid": 730, "playtime_forever": 133}])
    await service.faceit.save(a.id, FaceitStats(
        "1efd000a-30e6-408b-8aaa-dd8219860b4b", "AltTabPlayer", 7, 1600, 100, 55, 55,
    ), expected_checked_at=None)
    await service.faceit.save(b.id, FaceitStats(
        "2efd000a-30e6-408b-8aaa-dd8219860b4b", "Teammate", 4, 900, 100, 55, 55,
    ), expected_checked_at=None)
    await service.party.create(c.id, 570, 3, 2, "Дота вечером", True)
    harness = Harness(service)
    auth = signed(harness.bot.token, a.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with harness.bot.context(), TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            notices_started, release_notices = Event(), Event()
            lobbies_started, release_lobbies = Event(), Event()

            async def delay_notices(route):
                notices_started.set()
                await release_notices.wait()
                await route.continue_()

            async def fail_first_lobbies(route):
                if lobbies_started.is_set():
                    await route.continue_()
                    return
                lobbies_started.set()
                await release_lobbies.wait()
                await route.fulfill(status=503)

            await page.route("**/miniapp/api/party/notices", delay_notices)
            await page.route("**/miniapp/api/party", fail_first_lobbies)
            await page.goto(str(server.make_url("/miniapp")))
            await expect(page.locator("#loading")).to_be_hidden()
            try:
                await page.evaluate("document.dispatchEvent(new Event('visibilitychange'))")
                await wait_for(notices_started.wait(), timeout=6)
                await page.locator("[data-tab=party]").click()
                await expect(page.locator("#party-load-message")).to_have_text("Загружаем лобби…")
                await wait_for(lobbies_started.wait(), timeout=6)
                release_lobbies.set()
                await expect(page.locator("#party-load-message")).to_have_text("Не удалось загрузить лобби.")
                await page.locator("#party-retry").click()
                await expect(page.locator("#party-load-state")).to_be_hidden()
            finally:
                release_notices.set()
                release_lobbies.set()
            lobby_list = page.locator("#party-lobbies")
            await expect(lobby_list.get_by_role("heading", name="Dota 2")).to_be_visible()
            await expect(lobby_list.locator("h3 .game-media-icon")).to_have_attribute(
                "src", re.compile(r"/game-media/game-570\.[0-9a-f]{12}\.webp$"),
            )
            await expect(lobby_list.get_by_text("Дота вечером")).to_be_visible()
            await expect(lobby_list.locator(".party-lobby-count")).to_have_text("3/5")
            await expect(lobby_list.locator(".party-seat.is-occupied")).to_have_count(3)
            await expect(lobby_list.get_by_text("Ищут +2", exact=True)).to_be_visible()
            await expect(lobby_list.get_by_role("button", name="Подать заявку")).to_be_visible()
            filter_button = page.get_by_role("button", name="Фильтр по игре")
            form = page.locator("#party-form")
            new_lobby = page.get_by_role("button", name="Создать лобби")
            await new_lobby.click()
            await expect(page.locator("#party-status")).to_have_text("Выберите игру.")
            await expect(form).to_be_hidden()
            await expect(filter_button).to_be_focused()
            await filter_button.press("ArrowDown")
            menu = page.get_by_role("listbox", name="Игры для фильтра")
            assert (await menu.bounding_box())["width"] > 280
            assert await menu.evaluate("(list) => list.scrollHeight > list.clientHeight")
            await expect(menu.get_by_role("option", name="Все игры")).to_have_attribute("aria-selected", "true")
            game_query = page.get_by_role("combobox", name="Поиск по играм")
            await expect(game_query).to_be_focused()
            await game_query.fill("cs2")
            await expect(menu.get_by_role("option")).to_have_text("Counter-Strike 2")
            await game_query.press("Enter")
            await expect(filter_button).to_have_attribute("aria-expanded", "false")
            await expect(lobby_list).to_contain_text("Свободных лобби пока нет.")
            await expect(page.locator("#party-status")).to_be_empty()
            await new_lobby.click()
            await expect(form).to_be_visible()
            await expect(form.get_by_role("combobox")).to_have_count(0)
            submit = page.locator("#party-submit")
            await expect(submit).to_be_disabled()
            await expect(page.locator("#party-preview-game")).to_have_text("Counter-Strike 2")
            await expect(page.locator("#party-preview-stats")).to_contain_text("FACEIT 7")
            await expect(page.locator("#party-preview-stats .game-media-icon")).to_have_attribute(
                "alt", "",
            )
            await expect(page.locator("#party-preview-stats img")).not_to_have_js_property("naturalWidth", 0)
            await expect(page.locator("#party-preview-stats")).to_contain_text("2 ч 13 мин")
            seats = page.get_by_role("group", name="Сколько вас сейчас, включая тебя?")
            wanted = page.get_by_role("group", name="Сколько игроков ищете?")
            await expect(seats.get_by_role("radio")).to_have_count(4)
            await expect(wanted.get_by_role("radio")).to_have_count(4)
            await expect(seats.get_by_role("radio", name="1", exact=True)).to_be_checked()
            await expect(wanted.get_by_role("radio", name="+1", exact=True)).to_be_checked()
            await expect(page.locator("#party-preview-sizes")).to_have_text("1/2")
            await wanted.get_by_text("+4", exact=True).tap()
            await expect(seats.get_by_role("radio", name="2", exact=True)).to_be_disabled()
            await expect(page.locator("#party-preview-sizes")).to_have_text("1/5")
            await wanted.get_by_text("+1", exact=True).tap()
            await seats.get_by_text("3", exact=True).tap()
            await expect(wanted.get_by_role("radio", name="+3", exact=True)).to_be_disabled()
            await expect(wanted.get_by_role("radio", name="+4", exact=True)).to_be_disabled()
            await wanted.get_by_text("+2", exact=True).tap()
            await expect(seats.get_by_role("radio", name="3", exact=True)).to_be_checked()
            await expect(seats.get_by_role("radio", name="4", exact=True)).to_be_disabled()
            await expect(wanted.get_by_role("radio", name="+2", exact=True)).to_be_checked()
            await expect(seats.get_by_role("radio", checked=True)).to_have_count(1)
            await expect(wanted.get_by_role("radio", checked=True)).to_have_count(1)
            await expect(submit).to_be_disabled()
            await page.locator("#party-consent").check()
            await expect(submit).to_be_enabled()
            await filter_button.click()
            await menu.get_by_role("option", name="Все игры").click()
            await expect(lobby_list.get_by_role("heading", name="Dota 2")).to_be_visible()
            await expect(page.locator("#party-preview")).to_be_hidden()
            await expect(page.locator("#party-missing")).to_have_text("Выберите игру.")
            await expect(submit).to_be_disabled()
            await filter_button.click()
            await menu.get_by_role("option", name="Dota 2").click()
            await expect(page.locator("#party-preview-game")).to_have_text("Dota 2")
            await filter_button.click()
            await menu.get_by_role("option", name="Counter-Strike 2").click()
            await expect(page.locator("#party-preview-game")).to_have_text("Counter-Strike 2")
            await expect(submit).to_be_enabled()
            await expect(page.locator("#party-preview-sizes")).to_have_text("3/5")
            await submit.click()
            await expect(page.get_by_role("heading", name="Моё лобби")).to_be_visible()
            await expect(page.get_by_text("Лобби открыто для заявок")).to_be_visible()
            radar = page.locator(".party-radar > span").first
            await expect(radar).to_have_css("animation-name", "none")
            await page.emulate_media(reduced_motion="no-preference")
            await expect(radar).to_have_css("animation-name", "party-radar")
            await page.locator("[data-tab=profile]").click()
            own = (await service.party.state(a.id))["mine"]
            assert own["game_id"] == 730
            await service.party.propose(b.id, own["id"], seats=2, consent=True, username="teammate702")
            toast = page.get_by_role("button", name="Новая заявка на вступление · Counter-Strike 2")
            await expect(toast).to_be_visible(timeout=12000)
            await expect(page.locator("[data-tab=profile]")).to_have_attribute("aria-current", "page")
            await toast.click()
            await expect(page.locator("[data-tab=party]")).to_have_attribute("aria-current", "page")
            await expect(page.get_by_role("heading", name="Входящие заявки")).to_be_visible()
            await expect(page.get_by_text("Игроков в компании: 2 · Итог: 5/5")).to_be_visible()
            await expect(page.locator("#party-offers").get_by_text("Ранг: FACEIT 4")).to_be_visible()
            await expect(page.locator("#party-offers .game-media-icon[data-kind=rank]")).to_be_visible()
            await page.get_by_role("button", name="Принять", exact=True).click()
            await expect(page.get_by_role("link", name="@teammate702")).to_have_attribute("href", "https://t.me/teammate702")
            await expect(page.get_by_role("link", name="@teammate702").locator('img[data-platform="telegram"]')).to_be_visible()
            await expect(page.locator("#party-active .party-lobby-count")).to_have_text("5/5")
            await expect(page.get_by_text("Лобби заполнено", exact=True)).to_be_visible()
            await page.get_by_role("button", name="Закрыть лобби", exact=True).click()
            modal = page.get_by_role("dialog", name="Закрыть лобби?")
            await modal.get_by_role("button", name="Закрыть лобби").click()
            await expect(page.get_by_role("button", name="Создать лобби")).to_be_visible()
            await expect(page.locator("#party-lobby-filter-value")).to_have_text("Counter-Strike 2")
            await expect(page.get_by_role("link", name="@teammate702")).to_have_count(0)
        finally:
            await browser.close()


async def test_party_tab_selects_sizes_for_resize_merge_and_join(service, users):
    a, b, viewer = await users(711), await users(712), await users(713)
    party = service.party
    source = await party.create(a.id, 730, 1, 2, "", True, username="source711")
    target = await party.create(b.id, 730, 2, 3, "Играем вечером", True, username="target712")
    harness = Harness(service)
    auth = signed(harness.bot.token, a.telegram_id)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}, onEvent() {}
    }};"""
    async with harness.bot.context(), TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion="reduce")
            await page.route("https://telegram.org/**", lambda route: route.fulfill(body=sdk, content_type="text/javascript"))
            await page.goto(str(server.make_url("/miniapp")))
            await page.locator("[data-tab=party]").click()
            await page.get_by_role("button", name="Изменить размер компании").click()
            dialog = page.get_by_role("dialog", name="Размер твоей компании")
            await expect(dialog.get_by_role("radio", name="1", exact=True)).to_be_checked()
            await dialog.get_by_text("2", exact=True).tap()
            await dialog.get_by_role("button", name="Сохранить").click()
            await expect(page.locator("#party-active .party-lobby-count")).to_have_text("2/3")
            await page.locator(".party-lobby summary").click()
            await expect(page.get_by_text("Играем вечером")).to_be_visible()
            await page.get_by_role("button", name="Предложить объединение").click()
            dialog = page.get_by_role("dialog", name="Объединить лобби")
            await expect(dialog.get_by_text("2/3 + 2/5 → 4/5")).to_be_visible()
            await expect(dialog.get_by_role("radio", name="2", exact=True)).to_be_disabled()
            await expect(dialog.get_by_role("radio", name="3", exact=True)).to_be_disabled()
            await expect(dialog.get_by_role("radio", name="5", exact=True)).to_be_checked()
            await dialog.get_by_text("4", exact=True).tap()
            await expect(dialog.get_by_text("2/3 + 2/5 → 4/4")).to_be_visible()
            await dialog.get_by_role("checkbox").check()
            await dialog.get_by_role("button", name="Предложить объединение").click()
            await expect(page.get_by_role("heading", name="Отправленные предложения")).to_be_visible()
            offer = (await party.state(b.id))["incoming"][0]
            assert (offer["used"], offer["capacity"]) == (4, 4)
            assert (await party.state(a.id))["mine"]["id"] == source
            assert await party.respond(b.id, offer["id"], "accept")
            assert not (await party.state(viewer.id))["lobbies"]
            await page.reload()
            await page.locator("[data-tab=party]").click()
            await expect(page.get_by_role("link", name="@target712")).to_be_visible()
            await page.get_by_role("button", name="Изменить размер компании").click()
            dialog = page.get_by_role("dialog", name="Размер твоей компании")
            await expect(dialog.get_by_role("radio", name="2", exact=True)).to_be_checked()
            await expect(dialog.get_by_role("radio", name="3", exact=True)).to_be_disabled()
            await dialog.get_by_role("button", name="Отмена").click()
            await page.get_by_role("button", name="Выйти", exact=True).click()
            await page.get_by_role("dialog").get_by_role("button", name="Выйти", exact=True).click()
            await page.locator(".party-lobby summary").click()
            await page.get_by_role("button", name="Подать заявку").click()
            dialog = page.get_by_role("dialog", name="Подать заявку")
            await expect(dialog.get_by_role("radio", name="3", exact=True)).to_be_disabled()
            await expect(dialog.get_by_role("radio", name="4", exact=True)).to_be_disabled()
            await dialog.get_by_text("2", exact=True).tap()
            await expect(dialog.get_by_role("textbox", name="Имя Discord")).to_have_count(0)
            await dialog.get_by_role("checkbox", name="Согласен поделиться контактами").check()
            await dialog.get_by_role("button", name="Отправить заявку").click()
            await expect(page.get_by_role("heading", name="Отправленные предложения")).to_be_visible()
            offer = (await party.state(b.id))["incoming"][0]
            assert offer["target_id"] == target
            assert offer["size"] == 2
            assert await party.respond(b.id, offer["id"], "accept")
            player = next(member for member in (await party.state(b.id))["mine"]["members"] if member["id"] == a.id)
            assert player["contact"]["discord"] is None
        finally:
            await browser.close()


async def test_mobile_card_fills_photo_frame_and_old_preview_opens_feed():
    async with TestServer(create_web_app()) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True, reduced_motion="reduce")
            async def long_bio(route):
                response = await route.fetch()
                cards = await response.json()
                cards[0]["bio"] = "Один два три четыре " + "Длинное описание " * 27
                cards[1]["bio"] = "Один два три четыре пять"
                ranked_game = next(game for game in cards[1]["game_entries"] if game["id"] == 730)
                ranked_game["rank"] = {"id": "4", "label": "FACEIT 4"}
                await route.fulfill(json=cards)

            await page.route("**/miniapp/deck", long_bio)
            await page.goto(str(server.make_url("/miniapp/demo?view=garden")))
            await expect(page.locator("#player")).to_be_visible()
            assert await page.locator("nav [data-tab]").evaluate_all(
                "buttons => buttons.map(button => button.dataset.tab)"
            ) == ["feed", "matches", "party", "profile"]
            await expect(page.locator("#common .tag")).to_have_text(["ELDEN RING", "Phasmophobia"])
            await expect(page.locator("#games .tag")).to_have_text(["Stardew Valley"])
            assert await page.evaluate("""() => {
                const card = document.querySelector('#player').cloneNode(true);
                const game = {id: 730, name: "Counter-Strike 2", rank: {id: "4", label: "FACEIT 4"}};
                renderDeckGames(card, [game, game], [{id: 730, name: "CS2"}]);
                return card.querySelectorAll('.tag').length === 1 &&
                    !!card.querySelector('#common img[alt="FACEIT 4"]') &&
                    card.querySelector('#games').parentElement.hidden;
            }""")
            card_heights = {}
            for width, height in ((320, 568), (390, 844), (390, 1400), (480, 640), (600, 700)):
                await page.set_viewport_size({"width": width, "height": height})
                await expect(page.locator("#photo")).to_have_css("object-fit", "cover")
                await expect(page.locator("#card-stack .portrait-fallback")).to_have_count(0)
                await expect(page.locator("#player")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                await expect(page.locator("#player .info")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                await expect(page.locator("#player .card-footer")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
                # ResizeObserver can refit the card between separate Playwright measurements.
                photo, name, common, games, footer, card, nav = await page.evaluate("""async () => {
                    await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                    return ["#photo", "#name", "#common", "#games", "#player .card-footer", "#player", "nav"]
                        .map(selector => document.querySelector(selector).getBoundingClientRect().toJSON());
                }""")
                assert abs(photo["width"] - (card["width"] - 2)) <= 1
                assert 0 < photo["height"] <= photo["width"] + 1
                if width == 390:
                    assert abs(photo["height"] - photo["width"]) <= 1
                assert photo["top"] < name["top"] < common["top"] < games["bottom"] <= photo["bottom"]
                assert abs(footer["top"] - photo["bottom"]) <= 1
                assert footer["bottom"] <= card["bottom"] + 1
                assert card["bottom"] <= nav["top"]
                card_heights[width, height] = card["height"]
                assert await page.evaluate("document.documentElement.scrollHeight <= innerHeight")
                assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert abs(card_heights[390, 844] - card_heights[390, 1400]) <= 1
            await page.set_viewport_size({"width": 320, "height": 568})
            await page.locator("#games").evaluate("""games => {
                games.replaceChildren(...Array.from({length: 10}, (_, i) => {
                    const tag = document.createElement('span');
                    tag.className = 'tag';
                    tag.textContent = 'Counter-Strike ' + i;
                    return tag;
                }));
            }""")
            player = page.locator("#player")
            bio = page.locator("#bio")
            async def geometry():
                return await bio.evaluate("""p => {
                    const overlay = getComputedStyle(p, '::after');
                    return {
                        blur: parseFloat(overlay.backdropFilter.slice(5)),
                        start: parseFloat(overlay.top),
                        line: parseFloat(getComputedStyle(p).lineHeight),
                        card: document.querySelector('#player').offsetHeight,
                        photo: document.querySelector('#photo').getBoundingClientRect().height,
                        clipped: p.scrollHeight - p.clientHeight,
                    };
                }""")

            closed = await geometry()
            assert abs(closed["start"] - closed["line"]) < 1
            assert closed["blur"] == 1.5 and closed["clipped"] > 80
            touch = await page.context.new_cdp_session(page)
            await touch_swipe(page, touch, 0, dy=-25)
            first = await geometry()
            await touch_swipe(page, touch, 0, dy=-25)
            second = await geometry()
            assert 0 < second["blur"] < first["blur"] < closed["blur"]
            assert closed["card"] < first["card"] < second["card"]
            assert abs((first["card"] - closed["card"]) - (second["card"] - first["card"])) <= 2
            assert abs((closed["blur"] - first["blur"]) - (first["blur"] - second["blur"])) < .02
            assert abs(second["photo"] - closed["photo"]) <= 1
            assert await page.evaluate("document.documentElement.scrollHeight <= innerHeight")
            await touch_swipe(page, touch, 0, dy=25)
            assert abs((await geometry())["card"] - first["card"]) <= 1
            await player.press("ArrowUp")
            assert (await geometry())["card"] == closed["card"]

            await page.emulate_media(reduced_motion="no-preference")
            await bio.hover()
            await page.mouse.wheel(0, 25)
            await page.wait_for_function("""() => {
                const card = document.querySelector('#player');
                return Math.abs(card.offsetHeight - parseFloat(card.style.getPropertyValue('--bio-base-height')) - 25) <= 1;
            }""")
            assert abs((await geometry())["blur"] - first["blur"]) < .02
            await page.mouse.wheel(0, -25)
            await expect(player).not_to_have_attribute("data-bio-expanded", "")
            await page.emulate_media(reduced_motion="reduce")
            await player.press("ArrowDown")
            opened = await geometry()
            assert opened["blur"] == 0 and opened["clipped"] <= 1
            assert abs(opened["photo"] - closed["photo"]) <= 1
            await touch_swipe(page, touch, -128)
            await expect(page.locator("#position")).to_contain_text("2 /")
            assert abs((await geometry())["photo"] - closed["photo"]) <= 1
            ranked_tag = page.locator("#games .tag").filter(has_text="Counter-Strike 2")
            await expect(ranked_tag).to_have_text("Counter-Strike 2")
            await expect(ranked_tag.get_by_role("img", name="FACEIT 4")).to_be_visible()
            await expect(player).not_to_have_attribute("data-bio-expanded", "")
            await page.set_viewport_size({"width": 1000, "height": 844})
            portrait = await page.locator("#photo").bounding_box()
            games = await page.locator("#games").bounding_box()
            assert games["x"] >= portrait["x"] + portrait["width"]
            assert await bio.evaluate("p => p.offsetHeight <= parseFloat(getComputedStyle(p).lineHeight) + 1")
            await player.press("ArrowDown")
            await expect(player).not_to_have_attribute("data-bio-expanded", "")
            await page.locator("#undo-button").click()
            await expect(page.locator("#position")).to_contain_text("1 /")
            closed = await geometry()
            await player.press("ArrowDown")
            opened = await geometry()
            assert opened["card"] > closed["card"] and opened["blur"] == 0
            assert abs(opened["photo"] - closed["photo"]) <= 1
            for tab in ("matches", "profile", "feed"):
                await page.locator(f"[data-tab={tab}]").click()
                await expect(page.locator(f"#{tab} .heading")).to_be_visible()
                await expect(page.locator(f"#{tab} .print-star")).to_have_css("animation-name", "none")
            indicator = page.locator("nav > div")
            assert await indicator.evaluate("el => getComputedStyle(el, '::before').transitionDuration") == "0s"
            await page.emulate_media(reduced_motion="no-preference")
            await page.locator("nav [data-tab=matches]").click()
            await expect(page.locator("#matches")).to_be_visible()
            assert await indicator.evaluate("el => getComputedStyle(el, '::before').transitionDuration") == "0.56s"
            await expect(page.locator("#empty button")).to_have_css("clip-path", "none")
        finally:
            await browser.close()


async def test_theme_palette_updates_artwork_and_keeps_profile_photos_original():
    async with TestServer(create_web_app()) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 820})
            await page.goto(str(server.make_url("/miniapp/demo")))
            photo = page.locator("#photo")
            await expect(photo).to_be_visible()
            original_photo = await photo.get_attribute("src")
            await page.locator("#open-settings").click()
            await page.locator('[data-theme-choice="dark"]').click()
            await page.locator("#palette-editor summary").click()
            hex_input = page.locator("#palette-hex")
            await hex_input.fill("#C9F7FF")
            await hex_input.press("Enter")
            await expect(page.locator("body")).to_have_css("color", "rgb(201, 247, 255)")
            assert "rgb(201, 247, 255)" in await page.locator("#feed .heading").evaluate(
                'el => getComputedStyle(el, "::before").backgroundImage',
            )
            await expect(photo).to_have_attribute("src", original_photo)
            await expect(photo).to_have_css("filter", "none")
            assert (await page.locator("#player").evaluate("el => getComputedStyle(el).clipPath")).startswith("polygon(")
            await page.locator('[data-theme-choice="light"]').click()
            await expect(hex_input).to_have_value("#24172D")
            await page.locator('[data-theme-choice="dark"]').click()
            await expect(hex_input).to_have_value("#C9F7FF")
            await page.reload()
            await expect(page.locator("body")).to_have_css("color", "rgb(201, 247, 255)")
            await page.locator("#open-settings").click()
            await page.locator("#palette-editor summary").click()
            await page.locator("#palette-reset").click()
            await expect(hex_input).to_have_value("#FFF0DB")
            await expect(page.locator(".mast .sun-mark")).to_have_css("background-color", "rgb(241, 185, 155)")
        finally:
            await browser.close()


async def test_soft_pink_theme_persists_and_resets_to_its_own_palette():
    async with TestServer(create_web_app()) as server, async_playwright() as playwright:
        browser = await playwright.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, reduced_motion="reduce")

            async def ranked_deck(route):
                response = await route.fetch()
                cards = await response.json()
                cards[0]["game_entries"][0] = {
                    "id": 4294967298, "name": "Valorant", "rank": {"id": "diamond-1", "label": "Diamond 1"},
                }
                await route.fulfill(json=cards)

            await page.route("**/miniapp/deck", ranked_deck)
            await page.goto(str(server.make_url("/miniapp/demo")))
            await expect(page.locator("#photo")).to_be_visible()
            await expect(page.locator("html")).to_have_attribute("data-palette", "soft-pink")
            original_art = await page.locator("#photo, #games img").evaluate_all("images => images.map(img => img.src)")
            await page.locator("#open-settings").click()
            soft_pink = page.get_by_role("button", name="Нежно-розовая")
            await soft_pink.click()
            await expect(soft_pink).to_have_attribute("aria-pressed", "true")
            await expect(page.locator("body")).to_have_css("background-color", "rgb(21, 22, 36)")
            await expect(page.locator("body")).to_have_css("color", "rgb(245, 240, 255)")
            await expect(page.locator("nav button[aria-current]")).to_have_css("background-color", "rgb(42, 45, 65)")
            await expect(page.locator("#save-profile")).to_have_css("background-color", "rgb(242, 203, 231)")
            await expect(page.locator("#save-profile")).to_have_css("color", "rgb(36, 27, 45)")
            await expect(page.locator(".mast .sun-mark")).to_have_css("background-color", "rgb(242, 203, 231)")
            assert await page.locator("#photo, #games img").evaluate_all(
                "images => images.map(img => [img.src, getComputedStyle(img).filter])"
            ) == [[src, "none"] for src in original_art]
            ratios = await page.evaluate("""() => {
                const css = getComputedStyle(document.documentElement);
                const pairs = [["ink", "bg"], ["ink", "surface"], ["muted", "surface"],
                    ["ink", "input-bg"], ["primary-ink", "mint"]];
                return pairs.map(pair => {
                    const [a, b] = pair.map(token => colourLuminance(css.getPropertyValue(`--${token}`).trim()));
                    return (Math.max(a, b) + .05) / (Math.min(a, b) + .05);
                });
            }""")
            assert min(ratios) >= 4.5

            await page.locator("#palette-editor summary").click()
            hex_input = page.locator("#palette-hex")
            await expect(hex_input).to_have_css("background-color", "rgb(34, 36, 55)")
            await expect(hex_input).to_have_css("border-top-color", "rgb(112, 118, 152)")
            await page.locator('[data-color-role="accent"]').click()
            await expect(hex_input).to_have_value("#F2CBE7")
            await hex_input.fill("#AACCEE")
            await hex_input.press("Enter")
            await expect(page.locator(".mast .sun-mark")).to_have_css("background-color", "rgb(170, 204, 238)")
            await expect(page.locator("#photo")).to_have_css("filter", "none")
            await page.locator('[data-theme-choice="light"]').click()
            await expect(hex_input).to_have_value("#7734AC")
            await expect(page.locator(".mast .sun-mark")).to_have_css("background-color", "rgb(119, 52, 172)")
            await soft_pink.click()
            await expect(hex_input).to_have_value("#AACCEE")

            await page.reload()
            await expect(page.locator("html")).to_have_attribute("data-palette", "soft-pink")
            await expect(page.locator("#save-profile")).to_have_css("background-color", "rgb(170, 204, 238)")
            await page.locator("#open-settings").click()
            await expect(soft_pink).to_have_attribute("aria-pressed", "true")
            await page.locator("#palette-editor summary").click()
            await page.locator("#palette-reset").click()
            await page.locator('[data-color-role="accent"]').click()
            await expect(hex_input).to_have_value("#F2CBE7")
            await expect(page.locator(".mast .sun-mark")).to_have_css("background-color", "rgb(242, 203, 231)")
        finally:
            await browser.close()


async def touch_swipe(page, session, distance, *, dy=0, release=True):
    portrait = page.locator("#player .portrait")
    await portrait.scroll_into_view_if_needed()
    rect = await portrait.bounding_box()
    x, y = rect["x"] + rect["width"] / 2, rect["y"] + min(95, rect["height"] / 2)
    await session.send("Input.dispatchTouchEvent", {"type": "touchStart", "touchPoints": [{"x": x, "y": y}]})
    for step in range(1, 6):
        await session.send("Input.dispatchTouchEvent", {
            "type": "touchMove", "touchPoints": [{"x": x + distance * step / 5, "y": y + dy * step / 5}]
        })
    if release:
        await session.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})


async def test_next_card_photo_is_prefetched_before_reaction(service, users):
    await users(701)
    first = await users(702)
    following = await users(703)
    await service.profiles.set_photo(following.id, "prefetched-photo")
    harness = Harness(service)
    auth = signed(harness.bot.token, 701)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return false;}
    }};"""
    async with TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            touch = await page.context.new_cdp_session(page)
            requests = []
            page.on("request", lambda request: requests.append(request.url))
            await page.route("https://telegram.org/js/telegram-web-app.js",
                             lambda route: route.fulfill(body=sdk, content_type="application/javascript"))
            photo = f"/miniapp/api/photo/{following.id}"
            full_photo = Event()

            async def photo_response(route):
                is_preview = "size=preview" in route.request.url
                if not is_preview:
                    await full_photo.wait()
                output = BytesIO()
                Image.new("RGB", (120, 160) if is_preview else (480, 640), "#695cbb").save(output, "WEBP")
                await route.fulfill(body=output.getvalue(), content_type="image/webp")

            await page.route("**" + photo + "*", photo_response)
            async with page.expect_response("**" + photo + "?prefetch=1&size=preview") as warmed:
                await page.goto(str(server.make_url("/miniapp")))
            await (await warmed.value).finished()
            await expect(page.locator("#name")).to_contain_text(first.name)
            await expect(page.locator('#upcoming-player img[data-card-field="photo"]:not([hidden])')).to_have_count(1)
            await page.locator("#player").evaluate("""card => {
                card.addEventListener("transitionrun", function sampleFade(event) {
                    if (event.target !== card || event.propertyName !== "background-color") return;
                    card.removeEventListener("transitionrun", sampleFade);
                    const fade = card.getAnimations().find(animation => animation.transitionProperty === "background-color");
                    fade.currentTime = fade.effect.getTiming().duration / 2;
                    card.dataset.swipeMidpoint = getComputedStyle(card).backgroundColor;
                    card.dataset.nextTextOpacity = getComputedStyle(
                        document.querySelector("#upcoming-player .card-footer")).opacity;
                });
            }""")
            await touch_swipe(page, touch, -42, release=False)
            await page.wait_for_function("""() => {
                const opacity = Number(getComputedStyle(document.querySelector('#player .swipe-skip')).opacity);
                return opacity > .2 && opacity < .7;
            }""")
            await expect(page.locator("#player .swipe-like")).to_have_css("opacity", "0")
            await expect(page.locator("#player")).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
            await expect(page.locator("#player")).to_have_attribute(
                "data-swipe-midpoint", re.compile(r"rgba\(.*?, 0\.\d+\)"),
            )
            await expect(page.locator("#player")).to_have_attribute("data-next-text-opacity", "0")
            await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            await expect(page.locator("#upcoming-player")).to_be_hidden()
            await expect(page.locator("#player .swipe-skip")).to_have_css("opacity", "0")
            await expect(page.locator("#player")).to_have_css("background-color", "rgba(0, 0, 0, 0)")
            await expect(page.locator("#name")).to_contain_text(first.name)
            assert not any(url.endswith("/miniapp/api/react") for url in requests)

            await touch_swipe(page, touch, -128, release=False)
            await expect(page.locator("#player")).to_have_attribute("data-swipe-ready", "")
            await expect(page.locator("#player .swipe-skip")).to_have_css("opacity", "1")
            await expect(page.locator('#upcoming-player [data-card-field="name"]')).to_be_visible()
            await expect(page.locator('#upcoming-player [data-card-field="name"]')).to_contain_text(following.name)
            await expect(page.locator("#name")).to_contain_text(first.name)
            await page.locator("#player").evaluate("""card => {
                const animate = card.animate.bind(card);
                card.animate = (frames, options) => {
                    const flight = animate(frames, options);
                    flight.pause();
                    flight.currentTime = options.duration / 3;
                    return flight;
                };
            }""")
            await touch.send("Input.dispatchTouchEvent", {"type": "touchEnd", "touchPoints": []})
            player = page.locator("#player")
            await page.wait_for_function("""() =>
                document.querySelector("#player").getAnimations().some(animation => animation.playState === "paused")
            """)
            await expect(player).to_have_css("opacity", "1")
            await expect(player).not_to_have_css("background-color", "rgba(0, 0, 0, 0)")
            await player.evaluate("card => card.getAnimations().find(animation => animation.playState === 'paused').play()")
            await expect(page.locator("#name")).to_contain_text(following.name)
            await expect(page.locator("#photo")).to_be_visible()
            assert await page.locator("#photo").evaluate("img => img.naturalWidth") == 120
            full_photo.set()
            await expect(page.locator("#photo")).to_have_js_property("naturalWidth", 480)
            assert sum(photo in url for url in requests) == 2
            assert not any(url.endswith("/miniapp/api/feed") for url in requests)
        finally:
            await browser.close()
            await harness.bot.session.close()


async def test_mobile_and_desktop_miniapp(service, users):
    a, b = await users(501, game_ids=[730]), await users(502)
    harness = Harness(service)
    await service.profiles.set_photo(a.id, "own-photo")
    await service.profiles.set_photo(b.id, None, use_default_avatar=True)
    harness.session.usernames = {501: "current501", 502: "current502"}
    await service.profiles.update_telegram_account(502, "old502", share_username=True)
    await harness.update(502, "/find")
    await harness.update(502, callback=f"react:like:{a.id}", username="current502")
    auth = signed(harness.bot.token, 501)["Authorization"].removeprefix("tma ")
    sdk = "window.Telegram = {WebApp: {initData: " + json.dumps(auth) + """,
      ready() {}, expand() {}, isVersionAtLeast() {return true;},
      colorScheme: "light", themeParams: {bg_color: "#eef6fb", text_color: "#192430"},
      onEvent(name, callback) { this[name] = callback; },
      BackButton: {onClick() {}, hide() {}, show() {}}
    }};"""
    async with TestServer(create_web_app(service, harness.bot)) as server, async_playwright() as p:
        browser = await p.chromium.launch(executable_path=os.environ.get("PARTYUP_TEST_CHROME") or None)
        try:
            page = await browser.new_page(viewport={"width": 390, "height": 844}, has_touch=True)
            touch = await page.context.new_cdp_session(page)
            errors = []
            requests = []
            finish_photo = Event()
            photo_requested = Event()
            own_icon_requested, release_own_icon = Event(), Event()
            photo_responses = iter([
                {"status": 502, "body": "Bad Gateway"},
                {"status": 200, "body": "not an image", "content_type": "image/webp"},
            ])
            page.on("pageerror", lambda error: errors.append(str(error)))
            # Separate background +1 badges from requests caused by feed and profile navigation.
            page.on("request", lambda request: requests.append(request.url)
                    if not request.url.endswith("/miniapp/api/party/notices") else None)
            intro_requested, bootstrap_requested = Event(), Event()
            release_intro, release_bootstrap = Event(), Event()

            async def hold_intro(route):
                intro_requested.set()
                await release_intro.wait()
                await route.continue_()

            async def hold_bootstrap(route):
                bootstrap_requested.set()
                await release_bootstrap.wait()
                await route.continue_()

            async def slow_photo(route):
                photo_requested.set()
                await finish_photo.wait()
                response = next(photo_responses, None)
                if response:
                    await route.fulfill(**response)
                else:
                    await route.fulfill(path=ROOT / "static/miniapp/avatar.webp", content_type="image/webp")

            async def hold_own_game_icon(route):
                own_icon_requested.set()
                await release_own_icon.wait()
                await route.continue_()

            await page.route(f"**/miniapp/api/photo/{a.id}", slow_photo)
            await page.route(f"**/miniapp/api/photo/{a.id}?size=preview", lambda route: route.fulfill(status=503))
            await page.route("**/miniapp/game-media/game-730.*.webp", hold_own_game_icon)
            await page.route("**/miniapp/assets/*/rose-ascii.bin", hold_intro)
            await page.route("**/miniapp/api/bootstrap", hold_bootstrap)
            await page.route("https://telegram.org/js/telegram-web-app.js",
                             lambda route: route.fulfill(body=sdk, content_type="application/javascript"))
            await page.goto(str(server.make_url("/miniapp")), wait_until="domcontentloaded")
            try:
                await wait_for(gather(intro_requested.wait(), bootstrap_requested.wait()), timeout=8)
                await expect(page.locator("#startup-animation")).to_be_visible()
                await expect(page.locator(".startup-flower-preview pre")).to_be_visible()
                await expect(page.locator("#loading")).to_have_css("background-color", "rgb(238, 246, 251)")
                assert await page.locator("#loading").bounding_box() == {"x": 0, "y": 0, "width": 390, "height": 844}
                await expect(page.locator("#startup-animation")).to_have_css("width", "390px")
                async with page.expect_response("**/miniapp/api/bootstrap") as bootstrap:
                    release_bootstrap.set()
                assert await (await bootstrap.value).finished() is None
                await expect(page.locator("#loading")).to_be_visible()
                release_intro.set()
                canvas = page.locator("#startup-animation canvas")
                await expect(canvas).to_be_visible()
                await expect(page.locator(".startup-flower-preview")).to_be_hidden()
                await page.wait_for_function("""() => {
                    const canvas = document.querySelector('#startup-animation canvas');
                    if (![8, 9, 10].includes(Number(canvas.dataset.frame))) return false;
                    const {width, height} = canvas;
                    const alpha = canvas.getContext('2d').getImageData(0, 0, width, height).data;
                    let left = width, top = height, right = 0, bottom = 0;
                    for (let index = 0; index < width * height; index++) {
                        if (alpha[index * 4 + 3] < 160) continue;
                        const x = index % width, y = Math.floor(index / width);
                        left = Math.min(left, x); right = Math.max(right, x);
                        top = Math.min(top, y); bottom = Math.max(bottom, y);
                    }
                    return right > left && bottom > top && Math.abs(left + right - width) < width * .14
                        && Math.abs(top + bottom - height) < height * .14;
                }""")
                await wait_for(photo_requested.wait(), timeout=5)
                await wait_for(own_icon_requested.wait(), timeout=5)
                await expect(page.locator("#loading")).to_be_visible()
                await expect(page.locator("#player")).to_be_hidden()
                finish_photo.set()
                await expect(page.locator("#loading")).to_be_visible()
                release_own_icon.set()
                await expect(page.locator("#loading")).to_be_hidden()
                await expect(page.locator("#name")).to_be_visible()
                await expect(page.locator("#name")).to_contain_text(b.name)
                await expect(page.locator("#profile")).to_be_hidden()
                await expect(page.locator("#own-games img")).to_have_js_property("complete", True)
                assert await page.locator("#own-games img").evaluate("img => img.naturalWidth > 0")
            finally:
                release_bootstrap.set()
                release_intro.set()
                finish_photo.set()
                release_own_icon.set()
            assert [url.split("/api/")[1] for url in requests if "/api/" in url and "size=preview" not in url] == [
                "bootstrap", f"photo/{b.id}", f"photo/{a.id}",
            ]
            assert await page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            await expect(page.locator("html")).to_have_attribute("data-theme", "telegram")
            await expect(page.locator("body")).to_have_css("background-color", "rgb(238, 246, 251)")
            await page.evaluate("""() => {
                const telegram = window.Telegram.WebApp;
                telegram.colorScheme = 'dark';
                telegram.themeParams.bg_color = '#202333';
                telegram.themeParams.text_color = '#f2edff';
                telegram.themeChanged();
            }""")
            await expect(page.locator("body")).to_have_css("background-color", "rgb(32, 35, 51)")
            await page.locator("#open-settings").click()
            await expect(page.locator("#achievement-list li")).to_have_count(10)
            await expect(page.locator('#achievement-list [data-code="profile"]')).to_have_attribute(
                "data-unlocked", "true",
            )
            assert len(set(await page.locator("#achievement-list svg use").evaluate_all(
                "icons => icons.map(icon => icon.getAttribute('href'))",
            ))) == 10
            await page.locator('[data-theme-choice="light"]').click()
            await expect(page.locator("html")).to_have_attribute("data-palette", "light")
            await page.locator('[data-theme-choice="sunset"]').click()
            await expect(page.locator("html")).to_have_attribute("data-palette", "sunset")
            await page.get_by_role("button", name="Закрыть настройки").click()
            await page.locator("[data-tab=profile]").click()
            await expect(page.locator("#own-name")).to_contain_text(a.name)
            await expect(page.locator("#edit-profile")).to_be_enabled()
            retry_photo = page.locator("#own-card .retry-photo")
            await expect(retry_photo).to_be_visible()
            await expect(page.locator("#own-photo")).to_be_hidden()
            await retry_photo.click()
            await expect(retry_photo).to_be_visible()
            await expect(page.locator("#own-photo")).to_be_hidden()
            await retry_photo.click()
            await expect(page.locator("#own-photo")).to_be_visible()
            assert await page.locator("#own-photo").evaluate("(img) => img.naturalWidth > 0")
            await expect(page.locator("#own-photo")).to_have_css("object-fit", "cover")
            portrait, name, games, footer = await page.evaluate("""() =>
                ["#own-photo", "#own-name", "#own-games", "#own-card .card-footer"]
                    .map(selector => document.querySelector(selector).getBoundingClientRect().toJSON())
            """)
            assert portrait["width"] > 340 and abs(portrait["width"] - portrait["height"]) <= 1
            assert portrait["top"] < name["top"] < games["bottom"] <= portrait["bottom"]
            assert abs(footer["top"] - portrait["bottom"]) <= 1
            await page.set_viewport_size({"width": 390, "height": 640})
            await page.wait_for_function("""() => {
                const city = document.querySelector(".city-panorama").getBoundingClientRect();
                const nav = document.querySelector("nav").getBoundingClientRect();
                return Math.abs(city.bottom - nav.top) < 1;
            }""")
            edit_position = await page.evaluate("""() => {
                const main = document.querySelector("main");
                const button = document.querySelector("#edit-profile");
                const city = document.querySelector(".city-panorama").getBoundingClientRect();
                main.scrollTop += button.getBoundingClientRect().bottom - city.bottom + 2;
                const edit = button.getBoundingClientRect();
                const x = (edit.left + edit.right) / 2;
                const y = (Math.max(edit.top, city.top) + edit.bottom) / 2;
                return {
                    cityTop: city.top, cityBottom: city.bottom, clickY: y, editBottom: edit.bottom,
                    clickable: button.contains(document.elementFromPoint(x, y)),
                };
            }""")
            assert edit_position["cityTop"] < edit_position["clickY"] < edit_position["cityBottom"], edit_position
            assert edit_position["editBottom"] <= edit_position["cityBottom"], edit_position
            assert edit_position["clickable"], edit_position
            await page.locator("#manage-game-accounts").scroll_into_view_if_needed()
            assert await page.evaluate("""() => {
                const main = document.querySelector("main");
                const nav = document.querySelector("nav");
                return main.scrollTop > 0 && window.scrollY === 0 &&
                  Math.abs(main.getBoundingClientRect().bottom - nav.getBoundingClientRect().top) < 1;
            }""")
            await page.set_viewport_size({"width": 390, "height": 844})
            loaded = len(requests)
            await page.locator("[data-tab=matches]").click()
            await expect(page.locator("#match-empty")).to_be_visible()
            await page.locator("[data-tab=feed]").click()
            await expect(page.locator("#name")).to_contain_text(b.name)
            await page.locator("[data-tab=profile]").click()
            await expect(page.locator("#own-photo")).to_be_visible()
            assert len(requests) == loaded
            await page.locator("#edit-profile").click()
            await expect(page.locator("#about-group summary")).to_contain_text(a.name)
            await page.locator("#about-group summary").click()
            await page.locator("#nickname").fill("Мобильный игрок")
            await page.locator("#purpose-group summary").click()
            await page.locator("#purpose label").filter(has_text="Друзья и тиммейты").click()
            await expect(page.locator("#purpose-summary")).to_have_text("Друзья и тиммейты")
            await page.locator("#avatar-tools summary").click()
            sample = Image.new("RGB", (450, 180), "#e33235")
            ImageDraw.Draw(sample).rectangle((245, 0, 449, 179), fill="#226ee8")
            source = BytesIO()
            sample.save(source, format="PNG")
            upload = {"name": "crop-test.png", "mimeType": "image/png", "buffer": source.getvalue()}
            await page.locator("#avatar-file").set_input_files(upload)
            await expect(page.locator("#photo-crop-image")).to_be_visible()
            await page.locator("#photo-crop-cancel").click()
            await expect(page.locator("#photo-crop")).to_be_hidden()
            await expect(page.locator("#file-name")).to_have_text("JPEG или PNG · до 10 МБ")

            assert await page.locator("#nickname").evaluate("""field => {
                const clipboardData = new DataTransfer();
                clipboardData.setData('text/plain', 'Новый ник');
                return field.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData}));
            }""")
            assert not await page.locator("#avatar-tools summary").evaluate("""(target, bytes) => {
                const clipboardData = new DataTransfer();
                clipboardData.items.add(new File([new Uint8Array(bytes)], 'clipboard.png', {type: 'image/png'}));
                return target.dispatchEvent(new ClipboardEvent('paste', {bubbles: true, cancelable: true, clipboardData}));
            }""", list(upload["buffer"]))
            await expect(page.locator("#photo-crop-image")).to_be_visible()
            await page.locator("#photo-crop-zoom").press("End")
            frame = page.locator("#photo-crop-frame")
            size = await frame.bounding_box()
            assert abs(size["width"] - size["height"]) <= 1
            await page.mouse.move(size["x"] + size["width"] * .85, size["y"] + size["height"] / 2)
            await page.mouse.down()
            await page.mouse.move(size["x"] + size["width"] * .15, size["y"] + size["height"] / 2, steps=8)
            await page.mouse.up()
            await page.locator("#photo-crop-confirm").click()
            await expect(page.locator("#photo-crop")).to_be_hidden()
            await expect(page.locator("#draft-photo")).to_be_visible()
            await expect(page.locator("#file-name")).to_have_text("clipboard.jpg")
            await expect(page.locator("#share")).to_have_count(0)
            async with page.expect_request("**/miniapp/api/me/photo") as upload_request:
                await page.locator("#save-profile").click()
            captured = await upload_request.value
            assert captured.method == "PUT" and captured.headers["content-type"] == "image/jpeg"
            with Image.open(BytesIO(captured.post_data_buffer)) as cropped:
                assert cropped.width == cropped.height
                red, green, blue = cropped.getpixel((cropped.width // 2, cropped.height // 2))
                assert blue > 150 and red < 80
            await expect(page.locator("#status")).to_have_text("Анкета сохранена.")
            await expect(page.locator("#own-name")).to_contain_text("Мобильный игрок")
            await page.locator("#go-back").click()
            await touch_swipe(page, touch, -128)
            await expect(page.locator("#empty")).to_be_visible()
            await page.reload()
            await expect(page.locator("html")).to_have_attribute("data-palette", "sunset")
            await page.locator("#undo-button").click()
            await expect(page.locator("#player")).to_be_visible()
            await expect(page.locator("#photo")).to_be_visible()
            await touch_swipe(page, touch, 128)
            await expect(page.locator("#mutual")).to_be_visible()
            await expect(page.locator("#mutual .match-picture img:visible")).to_have_count(2)
            await expect(page.locator("#mutual-contact a")).to_have_text("@current502")
            await expect(page.locator('#mutual-contact img[data-platform="telegram"]')).to_be_visible()
            await page.locator("#show-matches").click()
            await expect(page.get_by_role("link", name="@current502")).to_have_attribute("href", "https://t.me/current502")
            await expect(page.locator("#match-list .liked-avatar img")).to_be_visible()
            loaded = len(requests)
            await page.locator("[data-tab=feed]").click()
            await page.locator("[data-tab=matches]").click()
            await expect(page.get_by_role("link", name="@current502")).to_be_visible()
            assert len(requests) == loaded
            await page.locator("#match-list .liked-row").click()
            await expect(page.locator("#liked-name")).to_contain_text(b.name)
            await expect(page.locator("#liked-photo")).to_be_visible()
            await expect(page.locator("#liked-games .tag").first).to_be_visible()
            await expect(page.locator("#liked-contact a")).to_have_attribute("href", "https://t.me/current502")
            await page.locator("#liked-card button[type=submit]").click()
            await expect(page.locator("#liked-card")).to_be_hidden()
            await page.locator("#view-likes").click()
            await expect(page.locator("#likes-count")).to_have_text("1")
            await expect(page.locator("#likes-list .liked-avatar img")).to_be_visible()
            await page.locator("#view-mutual").click()
            await page.locator("#view-likes").click()
            assert sum(url.endswith(f"photo/{b.id}?liked=1&size=thumb") for url in requests) == 1
            await page.set_viewport_size({"width": 600, "height": 700})
            await page.locator("#likes-list button").click()
            await expect(page.locator("#liked-name")).to_contain_text(b.name)
            games, about, done = await page.evaluate("""() =>
                ["#liked-games", "#liked-about", "#liked-card button[type=submit]"]
                  .map(selector => document.querySelector(selector).getBoundingClientRect().toJSON())
            """)
            assert games["bottom"] <= about["top"] < about["bottom"] <= done["top"]
            await expect(page.locator("#liked-card").get_by_role("link")).to_have_count(0)
            await page.set_viewport_size({"width": 320, "height": 420})
            await page.locator("#liked-about").evaluate("""element => {
                element.textContent = "Длинное описание анкеты. ".repeat(30);
            }""")
            assert await page.locator("#liked-card").evaluate("""dialog =>
                dialog.scrollWidth === dialog.clientWidth &&
                dialog.scrollHeight > dialog.clientHeight &&
                dialog.getBoundingClientRect().bottom <= innerHeight
            """)
            await page.locator("#liked-card button[type=submit]").click()
            await expect(page.locator("#liked-card")).to_be_hidden()
            await page.locator("#likes-list button").click()
            assert await page.locator("#liked-card").evaluate("dialog => dialog.scrollTop") == 0
            await page.locator("#liked-card button[type=submit]").click()
            await page.set_viewport_size({"width": 390, "height": 844})
            await page.reload()
            await page.locator("[data-tab=profile]").click()
            await expect(page.locator("#own-name")).to_contain_text("Мобильный игрок")
            await page.locator("#edit-profile").click()
            await page.locator("#go-back").click()
            await expect(page.locator("#own-card")).to_be_visible()
            first = signed(harness.bot.token, 503)["Authorization"].removeprefix("tma ")
            await page.unroute("https://telegram.org/js/telegram-web-app.js")
            await page.route("https://telegram.org/js/telegram-web-app.js", lambda route: route.fulfill(
                body=sdk.replace(json.dumps(auth), json.dumps(first)), content_type="application/javascript"))
            await page.reload()
            await expect(page.locator("#profile-title")).to_have_text("Создать анкету")
            await page.locator("#nickname").fill("Новый игрок")
            await page.locator("#age").fill("24")
            await page.locator("#zone").fill("Novosibirsk")
            await expect(page.get_by_role("option", name="Asia/Novosibirsk")).to_be_visible()
            await page.locator("#zone").press("ArrowDown")
            await page.locator("#zone").press("Enter")
            await expect(page.locator("#zone")).to_have_value("Asia/Novosibirsk")
            await page.locator("#save-profile").click()
            await page.locator("#game-search").fill("элден")
            await page.locator("#choices label:visible").first.click()
            await page.locator("#save-profile").click()
            await page.get_by_text("Много", exact=True).click()
            await page.get_by_label("Точное число часов").fill("250")
            await page.locator("#save-profile").click()
            await page.locator("#consent").check()
            await page.locator("#save-profile").click()
            await expect(page.locator("#own-games")).to_contain_text("ELDEN RING")
            new_user = await service.profiles.user_by_telegram(503)
            assert new_user.age == 24
            assert (new_user.games[0].reported_hours, new_user.games[0].playtime_level) == (250, "high")
            await page.set_viewport_size({"width": 1280, "height": 860})
            await page.goto(str(server.make_url("/miniapp/demo")))
            await expect(page.locator("#name")).to_have_text("Мира, 24")
            await page.locator("[data-tab=profile]").click()
            search = page.get_by_role("searchbox", name="Найти игру")
            await search.fill("икском")
            await expect(page.locator("#choices label:visible")).to_have_text("XCOM 2")
            await search.press("ArrowDown")
            await page.keyboard.press("Space")
            await search.fill("zzznomatch")
            await expect(page.locator("#game-search-status")).to_contain_text("не найдено")
            await page.locator("#save-profile").click()
            await page.reload()
            await page.locator("[data-tab=profile]").click()
            await search.fill("xcom")
            await expect(page.get_by_role("checkbox", name="XCOM 2")).to_be_checked()
            await page.locator("[data-tab=feed]").click()
            await page.emulate_media(reduced_motion="reduce")
            await page.locator("#player").press("ArrowRight")
            await expect(page.locator("#mutual")).to_be_visible()
            assert not errors
        finally:
            await browser.close()
            await harness.bot.session.close()
