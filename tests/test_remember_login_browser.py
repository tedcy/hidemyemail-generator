"""Optional real layout regression using an inert page and no external requests."""
import asyncio
import os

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
