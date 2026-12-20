"""Optional real layout regression using an inert page and no external requests."""
import asyncio
import os
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from hidemyemail_generator.browser_auth import LoginAssistant


@pytest.mark.skipif(os.environ.get("HME_TEST_LOCAL_BROWSER") != "1", reason="local browser layout check is opt-in")
@pytest.mark.parametrize("hidden_style", ["opacity:0", "display:none"])
def test_visible_label_checks_hidden_input_without_replaying(hidden_style):
    playwright_api = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright_api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                context = await browser.new_context()

                async def block_requests(route):
                    await route.abort()

                await context.route("**/*", block_requests)
                page = await context.new_page()
                await page.set_content("""
                  <style>
                  .field {position:relative; width:260px; height:40px}
                  input {position:absolute; left:0; top:0; width:16px; height:16px; HIDDEN_STYLE}
                  label {position:absolute; left:0; top:0; display:block; width:260px; height:24px}
                  .form-checkbox-indicator {display:inline-block; width:16px; height:16px; background:#ccc}
                  </style>
                  <div class="field">
                    <input id="remember-me" type="checkbox">
                    <label id="remember-me-label" for="remember-me"><span class="form-checkbox-indicator"></span>Keep me signed in</label>
                  </div>
                """.replace("HIDDEN_STYLE", hidden_style))
                checkbox = page.locator("#remember-me")
                if hidden_style == "opacity:0":
                    assert await checkbox.is_visible()  # Playwright ignores opacity.
                assistant = LoginAssistant()
                await assistant._remember_login(page.main_frame)
                assert await checkbox.is_checked() and assistant.remember_me_checked is True
                await assistant._remember_login(page.main_frame)
                assert await checkbox.is_checked()  # Never toggle an already checked input off.
            finally:
                await browser.close()

    asyncio.run(run())


@pytest.mark.skipif(os.environ.get("HME_TEST_LOCAL_BROWSER") != "1", reason="local browser layout check is opt-in")
@pytest.mark.parametrize("paced", [False, True])
def test_credentials_focus_blur_validation_and_rerender_before_submit(paced):
    playwright_api = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright_api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                context = await browser.new_context()

                async def block_requests(route):
                    await route.abort()

                await context.route("**/*", block_requests)
                page = await context.new_page()
                await page.set_content("""
                  <input id="account_name_text_field">
                  <input id="password_text_field" type="password">
                  <p id="error">无法验证</p>
                  <button id="sign-in" disabled>登录</button>
                  <script>
                  window.focused=false;window.validated=false;window.submissions=0;window.typedKeys=0;
                  document.addEventListener('keydown',event=>{if(event.key.length===1)window.typedKeys++;});
                  document.addEventListener('pointerdown',event=>{
                    if(event.target.id==='password_text_field'){
                      window.focused=true;document.querySelector('#error').textContent='';
                    }
                  });
                  document.addEventListener('focusout',event=>{
                    if(event.target.id==='password_text_field'){
                      window.validated=window.focused && !!event.target.value;
                      document.querySelector('#sign-in').disabled=!window.validated;
                    }
                  });
                  document.querySelector('#sign-in').onclick=()=>window.submissions++;
                  </script>
                """)
                frame = SimpleNamespace(url="https://idmsa.apple.com/appleauth/auth/authorize/signin",
                    locator=page.locator, get_by_role=page.get_by_role)
                target = SimpleNamespace(frames=[frame], evaluate=page.evaluate)
                config = {"apple_id": "fixture@example.test", "password": "FixturePassword!"}
                if paced:
                    config["pacing"] = {"enabled": True, "browser_actions": True, "factor": 1.0,
                        "delays": {kind: [0, 0] for kind in ("click", "keystroke", "typing_pause", "form")}}
                assistant = LoginAssistant(config)
                await assistant.step(target)
                await assistant.step(target)
                assert await page.evaluate("window.focused && window.validated")
                assert await page.locator("#error").inner_text() == ""
                assert await page.evaluate("window.submissions") == 0
                # Simulate late framework hydration replacing and clearing the field.
                await page.evaluate("""()=>{const old=document.querySelector('#password_text_field');
                  const next=old.cloneNode();next.value='';old.replaceWith(next);
                  window.validated=false;document.querySelector('#sign-in').disabled=true;}""")
                await assistant.step(target)
                assert await page.evaluate("window.submissions") == 0
                assert await page.locator("#password_text_field").input_value() == "FixturePassword!"
                await assistant.step(target)
                await assistant.step(target)
                assert await page.evaluate("window.submissions") == 1
                if paced:
                    assert await page.evaluate("window.typedKeys") >= len(config["apple_id"]) + len(config["password"])
                assert assistant.password_sent and not assistant.stopped
            finally:
                await browser.close()

    asyncio.run(run())


@pytest.mark.skipif(os.environ.get("HME_TEST_LOCAL_BROWSER") != "1", reason="local browser layout check is opt-in")
def test_device_code_tel_boxes_without_maxlength_or_inputmode():
    playwright_api = pytest.importorskip("playwright.async_api")

    async def run():
        async with playwright_api.async_playwright() as playwright:
            browser = await playwright.chromium.launch(channel="chrome", headless=True)
            try:
                context = await browser.new_context()

                async def block_requests(route):
                    await route.abort()

                await context.route("**/*", block_requests)
                page = await context.new_page()
                await page.set_content('<p>请输入发送到你的 Apple 设备的验证码。</p>' +
                    '<input class="form-security-code-input" autocomplete="off" type="tel">' * 6 +
                    '<input class="form-security-code-input" type="tel" style="display:none">' +
                    """<script>window.submissions=0;document.addEventListener('input',()=>{
                    const boxes=[...document.querySelectorAll('input')].slice(0,6);
                    if(boxes.every(el=>/^\\d$/.test(el.value)))window.submissions++;
                    });</script>""")
                # Adapt the inert local frame to the helper's trusted-origin
                # check without navigating or connecting to an external host.
                frame = SimpleNamespace(url="https://idmsa.apple.com/appleauth/auth/authorize/signin",
                    locator=page.locator, get_by_role=page.get_by_role)
                target = SimpleNamespace(frames=[frame], evaluate=page.evaluate)
                assistant = LoginAssistant({"apple_id": "fixture@example.test", "password": "FixturePassword!"})
                assistant.password_sent = True
                with patch("hidemyemail_generator.browser_auth.device_code", return_value="123456") as code:
                    await assistant.step(target)
                    await assistant.step(target)
                    code.assert_called_once()
                assert await page.locator('input').evaluate_all("els=>els.slice(0,6).map(el=>el.value).join('')") == "123456"
                assert await page.evaluate("window.submissions") == 1
                assert assistant.stage == "device_code_submitted" and not assistant.stopped
                await page.set_content("""
                  <h1>信任此浏览器吗？</h1>
                  <p>如果你选择信任此浏览器，下次登录时将不要求验证码。</p>
                  <button onclick="window.selected='upgrade'">升级</button>
                  <button onclick="window.selected='decline'">不信任</button>
                  <button type="submit" onclick="window.trustClicks=(window.trustClicks||0)+1">信任</button>
                """)
                await assistant.step(target)
                await assistant.step(target)
                assert await page.evaluate("window.trustClicks") == 1
                assert await page.evaluate("window.selected || null") is None
                assert assistant.stage == "browser_trust_submitted" and not assistant.stopped
            finally:
                await browser.close()

    asyncio.run(run())
