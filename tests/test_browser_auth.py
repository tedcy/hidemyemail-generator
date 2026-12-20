import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from click.testing import CliRunner

from hidemyemail_generator.browser_auth import LoginAssistant, dashboard_url, save_failure
from hidemyemail_generator.main import _capture_cookie, capturecookiecommand


class BrowserAuthTests(unittest.TestCase):
    def test_login_pipe_is_optional_and_kept_out_of_arguments(self):
        observed = []

        async def capture(*args, **kwargs):
            observed.append(dict(kwargs["login"]))
            return True

        login = {"apple_id": "owner@example.test", "password": "公共密码!"}
        with patch("hidemyemail_generator.main._capture_cookie", side_effect=capture):
            result = CliRunner().invoke(capturecookiecommand, ["--login-stdin"], input=json.dumps(login) + "\n")
        self.assertEqual(0, result.exit_code, result.output)
        self.assertEqual([login], observed)
        self.assertNotIn(login["password"], result.output)

    def test_bad_private_input_never_echoes_it(self):
        result = CliRunner().invoke(capturecookiecommand, ["--login-stdin"], input="private-password\n")
        self.assertNotEqual(0, result.exit_code)
        self.assertNotIn("private-password", result.output)

    def test_only_local_dashboard_is_accepted(self):
        self.assertEqual("http://127.0.0.1:18741", dashboard_url(""))
        for address in ("https://example.test", "http://127.0.0.1:18741/?token=secret", "http://user:pass@127.0.0.1:1"):
            with self.assertRaises(ValueError):
                dashboard_url(address)

    def test_timeout_saves_diagnostic_before_browser_closes(self):
        try:
            import playwright.async_api
        except ImportError:
            self.skipTest("Playwright capture extra not installed")
        context = MagicMock()
        page = SimpleNamespace(goto=AsyncMock())
        context.pages = [page]
        context.close = AsyncMock()
        chromium = SimpleNamespace(launch_persistent_context=AsyncMock(return_value=context))
        manager = MagicMock()
        manager.__aenter__ = AsyncMock(return_value=SimpleNamespace(chromium=chromium))
        manager.__aexit__ = AsyncMock(return_value=False)

        async def save(*args):
            context.close.assert_not_awaited()
            return "a" * 32

        with tempfile.TemporaryDirectory() as temp, patch("playwright.async_api.async_playwright", return_value=manager), patch("hidemyemail_generator.browser_auth.save_failure", side_effect=save) as diagnostic, patch("hidemyemail_generator.main.Path", return_value=Path(temp)):
            result = asyncio.run(_capture_cookie("cookie.txt", timeout_seconds=0, diagnostics_dir=temp, diagnostics_script="fixture.js"))
        self.assertFalse(result)
        diagnostic.assert_awaited_once()
        context.close.assert_awaited_once()

    def test_unavailable_iframe_is_recorded_without_exception_text(self):
        frame = SimpleNamespace(url="https://idmsa.apple.com/login?token=secret", evaluate=AsyncMock(side_effect=RuntimeError("private-password")))
        with tempfile.TemporaryDirectory() as temp:
            script = Path(temp) / "capture.js"
            script.write_text("(() => {const secrets = new Set();return {};})()")
            key = asyncio.run(save_failure(SimpleNamespace(frames=[frame]), Path(temp) / "diagnostics", LoginAssistant(), "authorization_timeout", str(script)))
            self.assertTrue(key)
            meta = (Path(temp) / "diagnostics" / (key + ".json")).read_text()
        self.assertNotIn("private-password", meta)
        self.assertNotIn("token=secret", meta)
        self.assertEqual("unavailable", json.loads(meta)["frames"][0]["state"])


if __name__ == "__main__":
    unittest.main()
