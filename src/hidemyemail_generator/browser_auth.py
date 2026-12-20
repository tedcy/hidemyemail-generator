"""Optional browser login assistance; credentials live only in this process."""
from __future__ import annotations

import asyncio
import gzip
import json
import random
import re
import uuid
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener


DEFAULT_DASHBOARD = "http://127.0.0.1:18741"
_ACCOUNT_BUTTON = re.compile(r"^(继续|Continue)$", re.I)
_PASSWORD_BUTTON = re.compile(r"^(登录|登入|Sign\s+in)$", re.I)
_VERIFY_BUTTON = re.compile(r"^(继续|验证|Continue|Verify)$", re.I)
_TRUST_TEXT = re.compile(r"信任此浏览器|信任此瀏覽器|trust this browser", re.I)
_TRUST_BUTTON = re.compile(r"^(信任|Trust)$", re.I)
_CODE_TEXT = re.compile(r"双重认证|two.factor authentication|verification code|验证码", re.I)
_SMS_TEXT = re.compile(r"短信|text message|sent.{0,30}(phone|number)", re.I)
LOGIN_ERRORS = {
    "apple_dashboard_unavailable": "Apple dashboard 无法连接，请确认进程及地址；请在当前窗口手动完成验证。",
    "apple_account_not_found": "Apple dashboard 未找到该 Apple ID；已停止自动取码，请手动完成验证。",
    "apple_account_ambiguous": "Apple dashboard 中该 Apple ID 有重复记录；已停止自动取码，请手动完成验证。",
    "apple_device_code_unavailable": "该 Apple 账号的设备无法取验证码；已停止自动取码，请手动完成验证。",
    "apple_pairing_code_only": "设备返回了配对码，不能用于网页授权；请手动获取验证码。",
    "apple_remember_login_failed": "未能勾选并确认“保持我的登录状态”，尚未自动提交密码；请手动勾选后继续登录。",
    "apple_login_assistance_failed": "自动填写未完成；请在当前窗口手动继续登录和验证。",
}


def dashboard_url(value: str) -> str:
    value = str(value or DEFAULT_DASHBOARD).strip().rstrip("/")
    parsed = urlsplit(value)
    if (parsed.scheme != "http" or parsed.hostname != "127.0.0.1" or not parsed.port
            or parsed.username or parsed.password or parsed.path or parsed.query or parsed.fragment):
        raise ValueError("apple_dashboard_url_invalid")
    return value


class _Token(HTMLParser):
    value = ""

    def handle_starttag(self, tag, attrs):
        attributes = dict(attrs)
        if tag == "meta" and attributes.get("name") == "app-token":
            self.value = attributes.get("content", "")


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def device_code(base: str, apple_id: str) -> str:
    """Fetch the current dashboard capability, then request one account's code."""
    error_code = "apple_dashboard_unavailable"
    try:
        base = dashboard_url(base)
        opener = build_opener(ProxyHandler({}), _NoRedirect())
        with opener.open(base + "/", timeout=8) as response:
            raw = response.read((1 << 20) + 1)
        if len(raw) > 1 << 20:
            raise ValueError()
        parser = _Token()
        parser.feed(raw.decode("utf-8"))
        if not re.fullmatch(r"[a-f0-9]{64}", parser.value):
            raise ValueError()
        request = Request(base + "/api/hme/code", method="POST",
                          data=json.dumps({"apple_id": apple_id}).encode(),
                          headers={"Content-Type": "application/json", "X-App-Token": parser.value})
        with opener.open(request, timeout=50) as response:
            raw = response.read(8193)
        if len(raw) > 8192:
            raise ValueError()
        result = json.loads(raw)
        error_code = {
            "hme-code-account-missing": "apple_account_not_found",
            "hme-code-account-ambiguous": "apple_account_ambiguous",
            "hme-code-pairing": "apple_pairing_code_only",
        }.get(result.get("stage"), "apple_device_code_unavailable")
        code = result.get("code", "")
        if result.get("ok") is not True or result.get("code_kind") != "local-device" or not re.fullmatch(r"[0-9]{6}", code):
            raise ValueError()
        return code
    except Exception:
        raise RuntimeError(error_code) from None


class LoginAssistant:
    def __init__(self, config: dict | None = None):
        config = config or {}
        self.apple_id = str(config.get("apple_id") or "").strip()
        self.password = str(config.get("password") or "")
        self.dashboard = str(config.get("dashboard_url") or DEFAULT_DASHBOARD)
        self.pacing = config.get("pacing") or {}
        self.entry_clicked = False
        self.username_sent = self.password_sent = self.code_sent = self.stopped = False
        self.remember_me_checked = None
        self.trust_sent = False
        self.prepared_fields = set()
        self.stage = "manual" if not self.apple_id or not self.password else "login_page"
        self.error_code = None
        self.secrets = [v for v in (self.apple_id, self.password) if v]

    @property
    def enabled(self):
        return bool(self.apple_id and self.password) and not self.stopped

    async def _pause(self, kind):
        if not self.pacing.get("enabled", False):
            return
        minimum, maximum = self.pacing.get("delays", {}).get(kind, (0, 0))
        factor = float(self.pacing.get("factor", 1.0) or 1.0)
        lo = max(0.0, float(minimum) * factor)
        hi = max(lo, float(maximum) * factor)
        seconds = random.uniform(lo, hi)
        if seconds > 0:
            await asyncio.sleep(seconds)

    async def _click(self, target):
        await self._pause("click")
        await target.click(timeout=2000)

    async def _type(self, field, value):
        if not self.pacing.get("browser_actions", False):
            await field.fill(value, timeout=2000)
            return
        await field.fill("", timeout=2000)
        index = 0
        while index < len(value):
            step = 2 if random.random() < 0.12 and index + 1 < len(value) else 1
            await field.press_sequentially(value[index:index + step], timeout=2000)
            index += step
            await self._pause("keystroke")
            if index < len(value) and random.random() < 0.08:
                await self._pause("typing_pause")

    async def _button(self, frame, name, *, credential=False):
        # Apple's two-step form reuses this ID while changing Continue to Sign in.
        # Read the actual label so a visible password field cannot skip the final submit.
        if credential:
            known = frame.locator("button#sign-in")
            if await known.count() == 1 and await known.is_visible():
                label = await known.get_attribute("aria-label") or await known.inner_text(timeout=2000)
                text = " ".join(label.split())
                return known if name.fullmatch(text) else None
        button = frame.get_by_role("button", name=name)
        candidates = [item for item in await button.all()
                      if await item.is_visible() and (credential or await item.is_enabled())]
        if len(candidates) != 1:
            return None
        return candidates[0]

    async def _remember_login(self, frame):
        checkbox = frame.locator("#remember-me")
        count = await checkbox.count()
        if count == 0:
            return
        self.stage = "remember_login"
        if count != 1 or not await checkbox.is_enabled():
            raise RuntimeError("remember_login_unavailable")
        self.remember_me_checked = await checkbox.is_checked()
        if not self.remember_me_checked:
            # Playwright treats opacity:0 inputs as visible. Apple's overlaid
            # label owns pointer hits, so always prefer that visible control.
            label = frame.locator("#remember-me-label")
            if await label.count() == 1 and await label.is_visible():
                self.stage = "remember_login_label_click"
                await self._click(label)
            elif await checkbox.is_visible():
                self.stage = "remember_login_input_check"
                await checkbox.check(timeout=2000)
            else:
                raise RuntimeError("remember_login_unavailable")
        self.stage = "remember_login_verify"
        self.remember_me_checked = await checkbox.is_checked()
        if not self.remember_me_checked:
            raise RuntimeError("remember_login_unavailable")

    async def _prepare_field(self, field, value, kind):
        self.stage = "waiting_" + kind + "_field"
        actual = await field.input_value(timeout=2000)
        matches = actual == value if kind == "password" else actual.strip().casefold() == value.casefold()
        if kind not in self.prepared_fields or not matches:
            if not await field.is_editable():
                return False
            self.stage = kind + "_field_prepare"
            await self._click(field)
            await self._type(field, value)
            await field.press("Tab", timeout=2000)
            await self._pause("form")
            self.prepared_fields.add(kind)
            self.stage = kind + "_field_prepared"
            # Return to the existing polling loop before submitting so the
            # page can finish validation or replace the input during rendering.
            return False
        if await field.get_attribute("aria-invalid") == "true":
            self.stage = "waiting_" + kind + "_validation"
            return False
        return True

    async def step(self, page):
        if not self.enabled:
            return
        try:
            frames = [frame for frame in page.frames
                      if urlsplit(frame.url).hostname in {"idmsa.apple.com", "idmsa.apple.com.cn"}]
            if not frames and not self.entry_clicked and not self.username_sent:
                if urlsplit(page.url).hostname in {"icloud.com", "www.icloud.com", "icloud.com.cn", "www.icloud.com.cn"}:
                    entries = [item for item in await page.locator(".sign-in-button").all() if await item.is_visible()]
                    if len(entries) == 1:
                        self.entry_clicked = True
                        self.stage = "login_entry_clicked"
                        await self._click(entries[0])
                        await self._pause("page_warmup")
                return
            for frame in frames:
                username = frame.locator("#account_name_text_field")
                password = frame.locator("#password_text_field")
                has_user = await username.count() == 1 and await username.is_visible()
                has_password = await password.count() == 1 and await password.is_visible()
                if has_user and not self.username_sent:
                    button = await self._button(frame, _ACCOUNT_BUTTON, credential=True)
                    if button is not None:
                        if not await self._prepare_field(username, self.apple_id, "account"):
                            return
                        button = await self._button(frame, _ACCOUNT_BUTTON, credential=True)
                        if button is None or not await button.is_enabled():
                            self.stage = "waiting_account_submit"
                            return
                        self.username_sent = True
                        self.stage = "account_submit_clicked"
                        await self._click(button)
                        self.stage = "account_submitted"
                        return
                if has_password and not self.password_sent:
                    button = await self._button(frame, _PASSWORD_BUTTON, credential=True)
                    if button is None:
                        self.stage = "waiting_password_submit"
                        continue
                    if has_user and not self.username_sent:
                        if not await self._prepare_field(username, self.apple_id, "account"):
                            return
                    if not await self._prepare_field(password, self.password, "password"):
                        return
                    await self._remember_login(frame)
                    button = await self._button(frame, _PASSWORD_BUTTON, credential=True)
                    if button is None or not await button.is_enabled() or await password.input_value(timeout=2000) != self.password:
                        self.stage = "waiting_password_submit"
                        return
                    # Set before clicking: navigation/timeouts must never replay credentials.
                    self.username_sent = self.password_sent = True
                    self.stage = "password_submit_clicked"
                    await self._click(button)
                    self.stage = "password_submitted"
                    return
                if self.password_sent and not self.trust_sent:
                    text = await frame.locator("body").inner_text(timeout=2000)
                    if _TRUST_TEXT.search(text):
                        button = await self._button(frame, _TRUST_BUTTON)
                        if button is None:
                            self.stage = "waiting_browser_trust"
                            continue
                        # Trust prompts mention verification codes too, so
                        # handle this confirmed page before looking for 2FA.
                        self.trust_sent = True
                        self.stage = "browser_trust_clicked"
                        await self._click(button)
                        self.stage = "browser_trust_submitted"
                        return
                if self.password_sent and not self.code_sent and not self.trust_sent:
                    text = await frame.locator("body").inner_text(timeout=2000)
                    if not _CODE_TEXT.search(text) or _SMS_TEXT.search(text):
                        continue
                    single = frame.locator('input[autocomplete="one-time-code"]')
                    boxes = frame.locator('input[maxlength="1"][inputmode="numeric"]')
                    visible_single = [item for item in await single.all() if await item.is_visible() and await item.is_enabled()]
                    visible_boxes = [item for item in await boxes.all() if await item.is_visible() and await item.is_enabled()]
                    if len(visible_boxes) != 6:
                        # Apple's current device-code form has six tel inputs
                        # without maxlength/inputmode; retain the known class.
                        boxes = frame.locator('input.form-security-code-input[type="tel"]')
                        visible_boxes = [item for item in await boxes.all() if await item.is_visible() and await item.is_enabled()]
                    if len(visible_single) != 1 and len(visible_boxes) != 6:
                        self.stage = "unknown_verification_form"
                        continue
                    self.code_sent = True
                    self.stage = "device_code_prepare"
                    await self._pause("otp_input")
                    self.stage = "device_code_request"
                    code = await asyncio.to_thread(device_code, self.dashboard, self.apple_id)
                    self.secrets.append(code)
                    if len(visible_single) == 1:
                        await self._type(visible_single[0], code)
                    else:
                        for item, digit in zip(visible_boxes, code):
                            await self._type(item, digit)
                    self.stage = "device_code_submitted"
                    # Many Apple forms submit after the sixth digit; only click a visible button.
                    button = await self._button(frame, _VERIFY_BUTTON)
                    if button is not None:
                        await self._click(button)
                    return
        except Exception as exc:
            self.stopped = True
            if self.stage.startswith("remember_login"):
                self.error_code = "apple_remember_login_failed"
            else:
                self.error_code = str(exc) if self.stage == "device_code_request" and str(exc) in LOGIN_ERRORS else "apple_login_assistance_failed"
            try:
                await page.evaluate("""message => {
                  const notice = document.createElement('div');
                  notice.setAttribute('role', 'status');
                  notice.style.cssText = 'position:fixed;top:0;left:0;right:0;padding:16px;background:#fff3cd;color:#533f03;z-index:2147483647;font:16px sans-serif';
                  notice.textContent = message;
                  document.documentElement.appendChild(notice);
                }""", LOGIN_ERRORS[self.error_code])
            except Exception:
                pass

    def clear(self):
        self.apple_id = self.password = ""
        self.secrets.clear()


def _route(url: str, secrets=()) -> str:
    parsed = urlsplit(url)
    host = parsed.hostname or ""
    if not (host == "apple.com" or host.endswith(".apple.com") or host.endswith(".apple.com.cn") or host.endswith(".icloud.com") or host.endswith(".icloud.com.cn")):
        return "[other-frame]"
    path = unquote(parsed.path)
    for secret in secrets:
        if secret:
            path = path.replace(secret, "[redacted]")
    path = re.sub(r"[\w.+%-]+@[\w.-]+|[A-Za-z0-9_-]{32,}|\d{4,}", "[redacted]", path)[:1024]
    return "https://" + host + path


async def save_failure(page, directory, assistant: LoginAssistant, reason: str, script_path: str):
    """Evaluate each frame directly so Apple's cross-origin iframe is captured."""
    diagnostic_id = uuid.uuid4().hex
    meta = {"id": diagnostic_id, "timestamp": datetime.now(timezone.utc).isoformat(),
            "stage": assistant.stage, "reason": reason, "error_code": assistant.error_code,
            "remember_me_checked": assistant.remember_me_checked,
            "browser_trust_clicked": assistant.trust_sent,
            "frames": [], "complete": False}
    try:
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        source = Path(script_path).read_text(encoding="utf-8")
        if source.count("const secrets = new Set();") != 1:
            return None
        source = source.replace("const secrets = new Set();", "const secrets = new Set(knownSecrets);")
        script = "(knownSecrets) => " + source
        frames = []
        size = 0
        deadline = asyncio.get_running_loop().time() + 12
        for frame in list(page.frames):
            item = {"url": _route(frame.url, assistant.secrets), "state": "unavailable"}
            try:
                remaining = deadline - asyncio.get_running_loop().time()
                if remaining <= 0:
                    raise TimeoutError()
                snapshot = await asyncio.wait_for(frame.evaluate(script, list(assistant.secrets)), timeout=min(3, remaining))
                if not isinstance(snapshot, dict) or snapshot.get("format") != "rendered-dom-v1" or not isinstance(snapshot.get("nodes"), list):
                    raise ValueError()
                encoded = json.dumps(snapshot, ensure_ascii=False).encode()
                size += len(encoded)
                if size > 20 * 1024 * 1024:
                    item["reason"] = "dom_size_limit"
                else:
                    item.update(state="saved", dom=snapshot)
            except Exception:
                item["reason"] = "frame_unavailable"
            frames.append(item)
            meta["frames"].append({key: value for key, value in item.items() if key != "dom"})
        meta["complete"] = bool(frames) and all(f.get("state") == "saved" and f.get("dom", {}).get("complete") for f in frames)
        (directory / (diagnostic_id + ".dom.json.gz")).write_bytes(gzip.compress(json.dumps({"frames": frames}, ensure_ascii=False).encode()))
        (directory / (diagnostic_id + ".json")).write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        # Keep the same 2 GiB total bound as turb's existing DOM artifacts.
        packages = []
        for summary in directory.glob("*.json"):
            if not re.fullmatch(r"[a-f0-9]{32}", summary.stem):
                continue
            dom = summary.with_suffix(".dom.json.gz")
            packages.append((summary.stat().st_mtime, summary, dom, summary.stat().st_size + (dom.stat().st_size if dom.exists() else 0)))
        total = sum(item[3] for item in packages)
        for _, summary, dom, length in sorted(packages):
            if total <= 2 * 1024**3:
                break
            if summary.stem != diagnostic_id:
                dom.unlink(missing_ok=True)
                summary.unlink(missing_ok=True)
                total -= length
        return diagnostic_id
    except Exception:
        return None
