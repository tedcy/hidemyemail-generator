"""Exercise the pinned browser helper without contacting Apple or live accounts."""
import asyncio
import gzip
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

import pytest

from hidemyemail_generator import browser_auth


@pytest.mark.parametrize("result,expected", [
    ({"ok": True, "code": "123456", "code_kind": "local-device"}, "123456"),
    ({"ok": False, "stage": "hme-code-account-missing"}, "apple_account_not_found"),
    ({"ok": False, "stage": "hme-code-account-ambiguous"}, "apple_account_ambiguous"),
    ({"ok": False, "stage": "hme-code-pairing", "code": "123456", "code_kind": "circle"}, "apple_pairing_code_only"),
    ({"ok": True, "code": "123456", "code_kind": "circle"}, "apple_device_code_unavailable"),
    ({"ok": False, "message": "sensitive error must not escape"}, "apple_device_code_unavailable"),
])
def test_dashboard_capability_is_reused_and_response_is_checked(result, expected):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_args):
            pass

        def do_GET(self):
            self.send_response(200)
            self.end_headers()
            self.wfile.write(('<meta name="app-token" content="' + "a" * 64 + '">').encode())

        def do_POST(self):
            requests.append((self.path, self.headers.get("X-App-Token"), json.loads(self.rfile.read(int(self.headers["Content-Length"])))))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(json.dumps(result).encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        url = f"http://127.0.0.1:{server.server_port}"
        if expected == "123456":
            assert browser_auth.device_code(url, "owner@example.test") == expected
        else:
            with pytest.raises(RuntimeError, match="^" + expected + "$"):
                browser_auth.device_code(url, "owner@example.test")
        assert requests == [("/api/hme/code", "a" * 64, {"apple_id": "owner@example.test"})]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=2)


def test_dashboard_unavailable_does_not_expose_transport_error():
    with patch.object(browser_auth, "build_opener", side_effect=OSError("secret transport detail")):
        with pytest.raises(RuntimeError, match="^apple_dashboard_unavailable$"):
            browser_auth.device_code(browser_auth.DEFAULT_DASHBOARD, "owner@example.test")
    for config in (None, {"apple_id": "owner@example.test"}, {"password": "SharedPassword!"}):
        assert not browser_auth.LoginAssistant(config).enabled


class Element:
    def __init__(self, visible=True):
        self.value = ""
        self.clicks = 0
        self.visible = visible

    async def fill(self, value, **_kwargs):
        self.value = value

    async def click(self, **_kwargs):
        self.clicks += 1

    async def is_visible(self):
        return self.visible


class Locator:
    def __init__(self, elements=(), text=""):
        self.elements, self.text = list(elements), text

    async def all(self):
        return self.elements

    async def count(self):
        return len(self.elements)

    async def is_visible(self):
        return bool(self.elements)

    async def fill(self, value, **kwargs):
        await self.elements[0].fill(value, **kwargs)

    async def inner_text(self, **_kwargs):
        return self.text


class Frame:
    url = "https://idmsa.apple.com/login?token=QuerySecret"

    def __init__(self):
        self.fields, self.text, self.button_name = {}, "", "Continue"
        self.button = Element()
        self.snapshots = 0

    def locator(self, selector):
        return Locator(self.fields.get(selector, ()), self.text if selector == "body" else "")

    def get_by_role(self, role, name):
        return Locator([self.button] if role == "button" and name.fullmatch(self.button_name) else [])

    async def evaluate(self, script, secrets):
        assert "const secrets = new Set(knownSecrets);" in script
        assert "SharedPassword!" in secrets
        self.snapshots += 1
        return {"format": "rendered-dom-v1", "complete": True, "nodes": [{"tag": "input", "attrs": {"id": "password_text_field"}, "layout": {"visible": True}}]}


class Page:
    url = "https://www.icloud.com/icloudplus/"

    def __init__(self, frames, entries=()):
        self.frames, self.notices = frames, []
        self.entries = entries

    def locator(self, selector):
        assert selector == ".sign-in-button"
        return Locator(self.entries)

    async def evaluate(self, _script, message):
        self.notices.append(message)


@pytest.mark.parametrize("host", ["www.icloud.com", "www.icloud.com.cn"])
def test_homepage_opens_login_once_then_continues_in_iframe(host):
    async def run():
        entry = Element()
        page = Page([], [entry, Element(visible=False)])
        page.url = "https://" + host + "/icloudplus/"
        assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
        await assistant.step(page)
        assert entry.clicks == 1 and assistant.stage == "login_entry_clicked"
        await assistant.step(page)
        assert entry.clicks == 1
        frame, username = Frame(), Element()
        frame.fields["#account_name_text_field"] = [username]
        page.frames = [frame]
        await assistant.step(page)
        assert username.value == "owner@example.test" and frame.button.clicks == 1
        assert entry.clicks == 1
    asyncio.run(run())


def test_existing_login_iframe_has_priority_over_homepage_entry():
    frame, entry, username = Frame(), Element(), Element()
    frame.fields["#account_name_text_field"] = [username]
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(assistant.step(Page([frame], [entry])))
    assert username.value == "owner@example.test" and entry.clicks == 0


@pytest.mark.parametrize("kind", ["missing", "ambiguous", "hidden", "untrusted", "manual"])
def test_unknown_or_manual_homepage_does_not_click(kind):
    entry = Element(visible=kind != "hidden")
    page = Page([], [] if kind == "missing" else [entry, Element()] if kind == "ambiguous" else [entry])
    if kind == "untrusted":
        page.url = "https://www.icloud.com.example.test/icloudplus/"
    config = None if kind == "manual" else {"apple_id": "owner@example.test", "password": "SharedPassword!"}
    assistant = browser_auth.LoginAssistant(config)
    asyncio.run(assistant.step(page))
    assert entry.clicks == 0 and not assistant.stopped


@pytest.mark.parametrize("combined", [False, True])
@pytest.mark.parametrize("digits", [1, 6])
def test_login_each_stage_only_once_and_code_only_after_form(combined, digits):
    async def run():
        frame = Frame()
        page = Page([frame])
        assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
        username, password = Element(), Element()
        frame.fields["#account_name_text_field"] = [username]
        if combined:
            frame.fields["#password_text_field"] = [password]
        with patch.object(browser_auth, "device_code", return_value="123456") as code:
            await assistant.step(page)
            await assistant.step(page)
            assert username.value == "owner@example.test" and frame.button.clicks == 1
            code.assert_not_called()
            if not combined:
                frame.fields = {"#password_text_field": [password]}
                frame.button_name = "Sign in"
                await assistant.step(page)
                await assistant.step(page)
            assert password.value == "SharedPassword!"
            boxes = [Element() for _ in range(digits)]
            selector = 'input[autocomplete="one-time-code"]' if digits == 1 else 'input[maxlength="1"][inputmode="numeric"]'
            frame.fields, frame.text, frame.button_name = {selector: boxes}, "Two-factor authentication: Verification Code", "Verify"
            await assistant.step(page)
            await assistant.step(page)
            code.assert_called_once_with(browser_auth.DEFAULT_DASHBOARD, "owner@example.test")
            assert "".join(box.value for box in boxes) == "123456"
    asyncio.run(run())


@pytest.mark.parametrize("kind", ["sms", "unknown", "untrusted"])
def test_sms_unknown_and_other_origin_stay_manual(kind):
    frame = Frame()
    frame.text = "验证码已通过短信发送" if kind == "sms" else "验证码"
    frame.fields['input[autocomplete="one-time-code"]' if kind != "unknown" else "#unknown"] = [Element()]
    if kind == "untrusted":
        frame.url = "https://idmsa.apple.com.example.test/"
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent = True
    with patch.object(browser_auth, "device_code") as code:
        asyncio.run(assistant.step(Page([frame])))
        code.assert_not_called()


def test_code_failure_stops_auto_fill_and_displays_reason():
    frame = Frame()
    frame.text, frame.fields = "验证码", {'input[autocomplete="one-time-code"]': [Element()]}
    page = Page([frame])
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent = True
    with patch.object(browser_auth, "device_code", side_effect=RuntimeError("apple_account_not_found")) as code:
        asyncio.run(assistant.step(page))
        asyncio.run(assistant.step(page))
        code.assert_called_once()
    assert assistant.stopped and "未找到" in page.notices[0]
    assert frame.fields['input[autocomplete="one-time-code"]'][0].value == ""


def test_failure_captures_main_and_cross_origin_frame_with_secret_seed(tmp_path):
    frames = [Frame(), Frame()]
    frames[0].url = "https://account.apple.com/main?token=QuerySecret"
    frames[1].url = "https://idmsa.apple.com/owner%40example.test/SharedPassword!"
    script = tmp_path / "script.js"
    script.write_text("(() => {const secrets = new Set();return {};})()")
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    key = asyncio.run(browser_auth.save_failure(Page(frames), tmp_path, assistant, "authorization_timeout", str(script)))
    summary = json.loads((tmp_path / (key + ".json")).read_text())
    dom = gzip.decompress((tmp_path / (key + ".dom.json.gz")).read_bytes()).decode()
    assert len(summary["frames"]) == 2 and all(frame.snapshots == 1 for frame in frames)
    assert '"id": "password_text_field"' in dom and '"visible": true' in dom
    for secret in ("SharedPassword!", "owner@example.test", "QuerySecret"):
        assert secret not in dom and secret not in json.dumps(summary)
