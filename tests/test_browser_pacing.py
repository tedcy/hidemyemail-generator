import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from hidemyemail_generator.browser_auth import LoginAssistant


def assistant(enabled=True, browser_actions=True, factor=2.0):
    # Delays are supplied by turb's registration settings, never maintained here.
    return LoginAssistant({"pacing": {"enabled": enabled, "browser_actions": browser_actions,
        "factor": factor, "delays": {"click": [0.1, 0.2], "keystroke": [0.03, 0.1],
        "typing_pause": [0.2, 0.8], "form": [1.0, 2.0], "otp_input": [2.0, 3.0]}}})


def test_shared_ranges_factor_real_key_events_and_occasional_pause():
    target = SimpleNamespace(fill=AsyncMock(), press_sequentially=AsyncMock())
    helper = assistant()
    with patch("hidemyemail_generator.browser_auth.random.random", return_value=0.5), \
         patch("hidemyemail_generator.browser_auth.random.uniform", return_value=0.1) as uniform, \
         patch("hidemyemail_generator.browser_auth.asyncio.sleep", new_callable=AsyncMock) as sleep:
        asyncio.run(helper._type(target, "abc"))
    target.fill.assert_awaited_once_with("", timeout=2000)
    assert [call.args[0] for call in target.press_sequentially.await_args_list] == ["a", "b", "c"]
    assert [call.args for call in uniform.call_args_list] == [(0.06, 0.2)] * 3
    assert sleep.await_count == 3
    with patch("hidemyemail_generator.browser_auth.random.random", return_value=0.0), \
         patch.object(helper, "_pause", new_callable=AsyncMock) as pause:
        asyncio.run(helper._type(target, "abc"))
    assert [call.args[0] for call in pause.await_args_list] == ["keystroke", "typing_pause", "keystroke"]


@pytest.mark.parametrize("enabled,browser_actions", [(False, True), (True, False), (False, False)])
def test_existing_switches_control_pauses_and_sequential_input_independently(enabled, browser_actions):
    helper = assistant(enabled, browser_actions)
    field = SimpleNamespace(fill=AsyncMock(), press_sequentially=AsyncMock())
    with patch("hidemyemail_generator.browser_auth.asyncio.sleep", new_callable=AsyncMock) as sleep:
        asyncio.run(helper._type(field, "abc"))
        asyncio.run(helper._pause("form"))
    assert bool(field.press_sequentially.await_count) == browser_actions
    assert bool(sleep.await_count) == enabled
    if not browser_actions:
        field.fill.assert_awaited_once_with("abc", timeout=2000)


def test_async_pacing_is_cancelled_by_existing_authorization_deadline():
    async def run():
        helper = assistant(factor=100)
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(helper._pause("form"), timeout=0.01)
    asyncio.run(run())


def test_field_preparation_reuses_form_pause_without_submitting_or_logging_values():
    helper = assistant()
    field = SimpleNamespace(input_value=AsyncMock(return_value=""), is_editable=AsyncMock(return_value=True),
        click=AsyncMock(), fill=AsyncMock(), press_sequentially=AsyncMock(), press=AsyncMock())
    with patch.object(helper, "_pause", new_callable=AsyncMock) as pause:
        assert not asyncio.run(helper._prepare_field(field, "SyntheticPassword!", "password"))
    kinds = [call.args[0] for call in pause.await_args_list]
    assert kinds[0] == "click" and "keystroke" in kinds and kinds[-1] == "form"
    assert helper.stage == "password_field_prepared" and not helper.password_sent
