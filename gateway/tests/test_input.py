from __future__ import annotations

import pytest

from chrome_cell_gateway.cast.input import InvalidInput, key_params, mouse_params


def key(event: str, key: str, code: str = "", **extra: object) -> dict:
    return key_params({"event": event, "key": key, "code": code, **extra})


def test_enter_types_a_carriage_return() -> None:
    params = key("keyDown", "Enter", "Enter")
    assert params["type"] == "keyDown"
    assert params["text"] == "\r"
    assert params["windowsVirtualKeyCode"] == 13


def test_tab_and_arrows_are_raw_key_downs_with_key_codes() -> None:
    tab = key("keyDown", "Tab", "Tab", text="\t")
    assert tab["type"] == "rawKeyDown" and "text" not in tab
    assert tab["windowsVirtualKeyCode"] == 9
    left = key("keyDown", "ArrowLeft", "ArrowLeft")
    assert left["type"] == "rawKeyDown" and left["windowsVirtualKeyCode"] == 37
    assert key("keyUp", "ArrowLeft", "ArrowLeft")["type"] == "keyUp"


def test_printable_keys_type_text_unless_a_shortcut_modifier_is_held() -> None:
    shifted = key("keyDown", "A", "KeyA", modifiers=8)
    assert shifted["text"] == "A" and shifted["windowsVirtualKeyCode"] == 65
    assert shifted["modifiers"] == 8
    ctrl = key("keyDown", "a", "KeyA", modifiers=2)
    assert ctrl["type"] == "rawKeyDown" and "text" not in ctrl
    assert ctrl["modifiers"] == 2 and ctrl["windowsVirtualKeyCode"] == 65


def test_mouse_clicks_count_and_wheel_deltas() -> None:
    press = mouse_params({"event": "mousePressed", "x": 10, "y": 20, "button": "left"})
    assert press["clickCount"] == 1 and press["buttons"] == 1
    double = mouse_params(
        {"event": "mouseReleased", "x": 1, "y": 2, "button": "left", "clickCount": 2}
    )
    assert double["clickCount"] == 2
    wheel = mouse_params({"event": "mouseWheel", "x": 5, "y": 6, "deltaY": -120, "modifiers": 4})
    assert wheel["deltaY"] == -120.0 and wheel["deltaX"] == 0.0
    assert wheel["button"] == "none" and wheel["modifiers"] == 4
    with pytest.raises(InvalidInput):
        mouse_params({"event": "mouseMoved", "x": "1", "y": 2})


def test_malformed_input_is_rejected_not_crashing() -> None:
    for message in (
        {"event": "mousePressed", "x": 1, "y": 2, "button": ["left"]},
        {"event": "mouseMoved", "x": float("nan"), "y": 2},
        {"event": "mousePressed", "x": 1, "y": 2, "clickCount": 10**400},
        {"event": "mouseWheel", "x": 1, "y": 2, "deltaY": 10**400},
    ):
        with pytest.raises(InvalidInput):
            mouse_params(message)
    with pytest.raises(InvalidInput):
        key_params({"event": "keyDown", "key": "a", "vk": "65"})
