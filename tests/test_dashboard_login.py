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
    def __init__(self, visible=True, enabled=True, checked=False, on_click=None, on_fill=None):
        self.value = ""
        self.clicks = 0
        self.visible = visible
        self.enabled, self.checked, self.on_click = enabled, checked, on_click
        self.on_fill = on_fill
        self.invalid = False

    async def fill(self, value, **_kwargs):
        self.value = value
        if self.on_fill:
            self.on_fill()

    async def click(self, **_kwargs):
        self.clicks += 1
        if self.on_click:
            self.on_click()

    async def is_visible(self):
        return self.visible

    async def is_enabled(self):
        return self.enabled

    async def is_checked(self):
        return self.checked

    async def check(self, **_kwargs):
        self.checked = True
        self.clicks += 1


class Locator:
    def __init__(self, elements=(), text=""):
        self.elements, self.text = list(elements), text

    async def all(self):
        return self.elements

    async def count(self):
        return len(self.elements)

    async def is_visible(self):
        return bool(self.elements) and await self.elements[0].is_visible()

    async def is_enabled(self):
        return await self.elements[0].is_enabled()

    async def is_checked(self):
        return await self.elements[0].is_checked()

    async def click(self, **kwargs):
        await self.elements[0].click(**kwargs)

    async def check(self, **kwargs):
        await self.elements[0].check(**kwargs)

    async def fill(self, value, **kwargs):
        await self.elements[0].fill(value, **kwargs)

    async def input_value(self, **_kwargs):
        return self.elements[0].value

    async def is_editable(self):
        return await self.is_enabled()

    async def press(self, key, **_kwargs):
        assert key == "Tab"

    async def inner_text(self, **_kwargs):
        return self.text

    async def get_attribute(self, name):
        return "true" if name == "aria-invalid" and self.elements[0].invalid else None


class Frame:
    url = "https://idmsa.apple.com/login?token=QuerySecret"

    def __init__(self):
        self.fields, self.text, self.button_name = {}, "", "Continue"
        self.button = Element()
        self.snapshots = 0

    def locator(self, selector):
        if selector == "button#sign-in":
            return Locator([self.button], self.button_name)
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


async def advance(assistant, page, count=4):
    for _ in range(count):
        await assistant.step(page)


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
        await advance(assistant, page)
        assert username.value == "owner@example.test" and frame.button.clicks == 1
        assert entry.clicks == 1
    asyncio.run(run())


def test_existing_login_iframe_has_priority_over_homepage_entry():
    frame, entry, username = Frame(), Element(), Element()
    frame.fields["#account_name_text_field"] = [username]
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, Page([frame], [entry])))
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
            frame.button_name = "Sign in"
        with patch.object(browser_auth, "device_code", return_value="123456") as code:
            await advance(assistant, page)
            assert username.value == "owner@example.test" and frame.button.clicks == 1
            code.assert_not_called()
            if not combined:
                frame.fields = {"#password_text_field": [password]}
                frame.button_name = "Sign in"
                await advance(assistant, page)
            assert password.value == "SharedPassword!"
            boxes = [Element() for _ in range(digits)]
            selector = 'input[autocomplete="one-time-code"]' if digits == 1 else 'input[maxlength="1"][inputmode="numeric"]'
            frame.fields, frame.text, frame.button_name = {selector: boxes}, "Two-factor authentication: Verification Code", "Verify"
            await assistant.step(page)
            await assistant.step(page)
            code.assert_called_once_with(browser_auth.DEFAULT_DASHBOARD, "owner@example.test")
            assert "".join(box.value for box in boxes) == "123456"
    asyncio.run(run())


@pytest.mark.parametrize("label", ["登录", "Sign in"])
def test_visible_password_during_continue_does_not_skip_final_signin(label):
    async def run():
        frame = Frame()
        username, password = Element(), Element()
        frame.fields = {"#account_name_text_field": [username], "#password_text_field": [password]}
        page = Page([frame])
        assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
        await advance(assistant, page)
        assert frame.button.clicks == 1 and assistant.username_sent and not assistant.password_sent
        assert password.value == ""
        frame.button_name, frame.button.enabled = label, False
        await assistant.step(page)
        assert frame.button.clicks == 1 and not assistant.password_sent
        frame.button.enabled = True
        await advance(assistant, page)
        assert frame.button.clicks == 2 and assistant.password_sent
        assert password.value == "SharedPassword!" and assistant.stage == "password_submitted"
    asyncio.run(run())


@pytest.mark.parametrize("combined", [False, True])
def test_button_initially_disabled_until_credentials_are_filled(combined):
    frame = Frame()
    frame.button.enabled = False
    frame.button_name = "登录" if combined else "继续"
    username, password = Element(), Element()
    field = password if combined else username
    field.on_fill = lambda: setattr(frame.button, "enabled", True)
    frame.fields = {"#account_name_text_field": [username]}
    if combined:
        frame.fields["#password_text_field"] = [password]
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, Page([frame])))
    assert frame.button.clicks == 1 and assistant.username_sent
    assert assistant.password_sent == combined


def test_password_re_render_and_validation_finish_before_one_submission():
    async def run():
        frame, username, password = Frame(), Element(), Element()
        frame.button_name = "登录"
        frame.fields = {"#account_name_text_field": [username], "#password_text_field": [password]}
        page = Page([frame])
        assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
        await assistant.step(page)
        assert assistant.stage == "account_field_prepared" and frame.button.clicks == 0
        await assistant.step(page)
        assert assistant.stage == "password_field_prepared" and frame.button.clicks == 0
        password.value = ""  # A late page render resets the controlled input.
        await assistant.step(page)
        assert password.value == "SharedPassword!" and frame.button.clicks == 0
        password.invalid = True
        await assistant.step(page)
        assert assistant.stage == "waiting_password_validation" and not assistant.password_sent
        password.invalid = False
        await advance(assistant, page)
        assert frame.button.clicks == 1 and assistant.password_sent
    asyncio.run(run())


def test_password_submit_timeout_is_not_replayed_after_field_preparation():
    frame = Frame()
    frame.button_name = "登录"
    frame.fields = {"#account_name_text_field": [Element()], "#password_text_field": [Element()]}
    def failed_click():
        raise TimeoutError("submission result is unknown")
    frame.button.on_click = failed_click
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, Page([frame]), count=6))
    assert frame.button.clicks == 1 and assistant.password_sent and assistant.stopped
    assert assistant.stage == "password_submit_clicked"


@pytest.mark.parametrize("visible,checked", [(False, False), (False, True), (True, False), (True, True)])
def test_remember_me_is_checked_before_final_submit_without_toggling_off(visible, checked):
    frame = Frame()
    frame.button_name = "登录"
    checkbox = Element(visible=visible, checked=checked)
    label = Element(on_click=lambda: setattr(checkbox, "checked", not checkbox.checked))
    frame.fields = {"#account_name_text_field": [Element()], "#password_text_field": [Element()],
                    "#remember-me": [checkbox], "#remember-me-label": [label]}
    submitted = []
    frame.button.on_click = lambda: submitted.append(checkbox.checked)
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, Page([frame])))
    assert submitted == [True] and checkbox.checked and assistant.remember_me_checked
    assert label.clicks == int(not checked)
    assert checkbox.clicks == 0


def test_remember_me_click_that_does_not_check_stops_before_submission():
    frame = Frame()
    frame.button_name = "登录"
    checkbox, label = Element(visible=False), Element()
    frame.fields = {"#account_name_text_field": [Element()], "#password_text_field": [Element()],
                    "#remember-me": [checkbox], "#remember-me-label": [label]}
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    page = Page([frame])
    asyncio.run(advance(assistant, page))
    assert label.clicks == 1 and frame.button.clicks == 0
    assert assistant.stopped and not assistant.password_sent and assistant.remember_me_checked is False
    assert page.notices and assistant.stage == "remember_login_verify"
    assert assistant.error_code == "apple_remember_login_failed" and "保持我的登录状态" in page.notices[0]


def test_label_interception_records_unchecked_state_and_specific_failure():
    frame = Frame()
    frame.button_name = "登录"
    checkbox = Element(visible=True)
    def intercept():
        raise TimeoutError("private transport detail must not be emitted")
    label = Element(on_click=intercept)
    frame.fields = {"#account_name_text_field": [Element()], "#password_text_field": [Element()],
                    "#remember-me": [checkbox], "#remember-me-label": [label]}
    page = Page([frame])
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, page))
    assert label.clicks == 1 and checkbox.clicks == 0 and frame.button.clicks == 0
    assert assistant.remember_me_checked is False and assistant.stage == "remember_login_label_click"
    assert assistant.error_code == "apple_remember_login_failed"
    assert "private transport" not in page.notices[0]


def test_native_checkbox_is_used_when_no_label_is_present():
    frame = Frame()
    frame.button_name = "登录"
    checkbox = Element(visible=True)
    frame.fields = {"#account_name_text_field": [Element()], "#password_text_field": [Element()],
                    "#remember-me": [checkbox]}
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    asyncio.run(advance(assistant, Page([frame])))
    assert checkbox.clicks == 1 and frame.button.clicks == 1 and assistant.remember_me_checked is True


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


@pytest.mark.parametrize("prompt,button", [("信任此浏览器吗？", "信任"), ("Trust this browser?", "Trust")])
@pytest.mark.parametrize("code_sent", [False, True])
def test_browser_trust_is_submitted_once_after_password_with_exact_button(prompt, button, code_sent):
    frame = Frame()
    frame.text, frame.button_name = prompt + " 下次登录不要求验证码。", button
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent, assistant.code_sent = True, code_sent
    with patch.object(browser_auth, "device_code") as code:
        asyncio.run(assistant.step(Page([frame])))
        asyncio.run(assistant.step(Page([frame])))
        code.assert_not_called()
    assert frame.button.clicks == 1 and assistant.trust_sent
    assert assistant.stage == "browser_trust_submitted"


@pytest.mark.parametrize("kind", ["before_login", "untrusted", "decline_only", "ambiguous", "disabled", "no_prompt"])
def test_browser_trust_unrecognized_or_unavailable_remains_manual(kind):
    frame = Frame()
    frame.text, frame.button_name = "信任此浏览器吗？", "信任"
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent, assistant.code_sent = kind != "before_login", True
    if kind == "untrusted":
        frame.url = "https://idmsa.apple.com.example.test/login"
    elif kind == "decline_only":
        frame.button_name = "不信任"
    elif kind == "disabled":
        frame.button.enabled = False
    elif kind == "no_prompt":
        frame.text = "Unknown page"
    if kind == "ambiguous":
        with patch.object(frame, "get_by_role", return_value=Locator([frame.button, Element()])):
            asyncio.run(assistant.step(Page([frame])))
    else:
        asyncio.run(assistant.step(Page([frame])))
    assert frame.button.clicks == 0 and not assistant.trust_sent


@pytest.mark.parametrize("count", [5, 6, 7])
@pytest.mark.parametrize("sms", [False, True])
def test_current_tel_device_code_requires_exactly_six_boxes_and_device_challenge(count, sms):
    frame = Frame()
    frame.text = "验证码已通过短信发送" if sms else "请输入发送到你的 Apple 设备的验证码。"
    boxes = [Element() for _ in range(count)]
    frame.fields = {'input.form-security-code-input[type="tel"]': boxes + [Element(visible=False)]}
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent = True
    with patch.object(browser_auth, "device_code", return_value="123456") as code:
        asyncio.run(assistant.step(Page([frame])))
        asyncio.run(assistant.step(Page([frame])))
        if count == 6 and not sms:
            code.assert_called_once()
            assert "".join(box.value for box in boxes) == "123456"
        else:
            code.assert_not_called()
            assert not assistant.code_sent


def test_disabled_tel_code_form_waits_without_consuming_the_single_attempt():
    frame = Frame()
    frame.text = "请输入发送到你的 Apple 设备的验证码。"
    boxes = [Element(enabled=False) for _ in range(6)]
    frame.fields = {'input.form-security-code-input[type="tel"]': boxes}
    assistant = browser_auth.LoginAssistant({"apple_id": "owner@example.test", "password": "SharedPassword!"})
    assistant.password_sent = True
    with patch.object(browser_auth, "device_code", return_value="123456") as code:
        asyncio.run(assistant.step(Page([frame])))
        code.assert_not_called()
        for box in boxes:
            box.enabled = True
        asyncio.run(assistant.step(Page([frame])))
        code.assert_called_once()
        assert assistant.stage == "device_code_submitted"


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
    assistant.remember_me_checked = True
    assistant.trust_sent = True
    key = asyncio.run(browser_auth.save_failure(Page(frames), tmp_path, assistant, "authorization_timeout", str(script)))
    summary = json.loads((tmp_path / (key + ".json")).read_text())
    dom = gzip.decompress((tmp_path / (key + ".dom.json.gz")).read_bytes()).decode()
    assert len(summary["frames"]) == 2 and all(frame.snapshots == 1 for frame in frames)
    assert summary["remember_me_checked"] == assistant.remember_me_checked
    assert summary["browser_trust_clicked"] is True
    assert '"id": "password_text_field"' in dom and '"visible": true' in dom
    for secret in ("SharedPassword!", "owner@example.test", "QuerySecret"):
        assert secret not in dom and secret not in json.dumps(summary)
