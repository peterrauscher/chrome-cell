"""Translate dashboard input messages into CDP Input.dispatch* parameters."""

from __future__ import annotations

import math
from typing import Any

MOUSE_EVENTS = ("mouseMoved", "mousePressed", "mouseReleased", "mouseWheel")
KEY_EVENTS = ("keyDown", "keyUp", "char")
_BUTTONS = {"none": 0, "left": 1, "right": 2, "middle": 4, "back": 8, "forward": 16}

# Windows virtual key codes Chrome needs to act on keys that produce no text.
_VIRTUAL_KEYS = {
    "Backspace": 8,
    "Tab": 9,
    "Enter": 13,
    "Shift": 16,
    "Control": 17,
    "Alt": 18,
    "Pause": 19,
    "CapsLock": 20,
    "Escape": 27,
    " ": 32,
    "PageUp": 33,
    "PageDown": 34,
    "End": 35,
    "Home": 36,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
    "PrintScreen": 44,
    "Insert": 45,
    "Delete": 46,
    "Meta": 91,
    "ContextMenu": 93,
    **{f"F{n}": 111 + n for n in range(1, 13)},
}
# Keys whose text Chrome expects to differ from their `key` name.
_KEY_TEXT = {"Enter": "\r", " ": " "}
_MAX_TEXT = 64
# Modifier bits per CDP: Alt=1, Ctrl=2, Meta=4, Shift=8.
_SHIFT = 8


class InvalidInput(ValueError):
    pass


def mouse_params(message: dict[str, Any]) -> dict[str, Any]:
    event = message.get("event")
    if event not in MOUSE_EVENTS:
        raise InvalidInput(f"unknown mouse event {event!r}")
    button = message.get("button") or "none"
    if not isinstance(button, str) or button not in _BUTTONS:
        raise InvalidInput(f"unknown mouse button {button!r}")
    if event == "mouseWheel":
        button = "none"
    params: dict[str, Any] = {
        "type": event,
        "x": _number(message, "x"),
        "y": _number(message, "y"),
        "modifiers": _modifiers(message),
        "button": button,
    }
    if event in ("mousePressed", "mouseReleased"):
        # A click without a count is a single click; zero would make Chrome drop it.
        params["clickCount"] = _integer(message, "clickCount", 1, minimum=1, maximum=100)
    if event in ("mousePressed", "mouseMoved") and button != "none":
        # During a drag Chrome reads the held buttons from `buttons`, not `button`.
        params["buttons"] = _BUTTONS[button]
    if event == "mouseWheel":
        params["deltaX"] = _number(message, "deltaX", 0.0)
        params["deltaY"] = _number(message, "deltaY", 0.0)
    return params


def key_params(message: dict[str, Any]) -> dict[str, Any]:
    event = message.get("event")
    if event not in KEY_EVENTS:
        raise InvalidInput(f"unknown key event {event!r}")
    key = _string(message, "key")
    code = _string(message, "code")
    modifiers = _modifiers(message)
    if event == "char":
        text = _string(message, "text") or key
        return {"type": "char", "text": text, "unmodifiedText": text, "modifiers": modifiers}
    text = _key_text(key, _string(message, "text"), modifiers)
    vk = _integer(message, "vk", 0, minimum=0, maximum=255) or _virtual_key(key, code)
    params: dict[str, Any] = {
        # keyDown with text also types it; rawKeyDown is the non-printing press.
        "type": ("keyDown" if text else "rawKeyDown") if event == "keyDown" else "keyUp",
        "key": key,
        "code": code,
        "modifiers": modifiers,
        "windowsVirtualKeyCode": vk,
        "nativeVirtualKeyCode": vk,
    }
    if text and event == "keyDown":
        params["text"] = text
        params["unmodifiedText"] = text
    return params


def _key_text(key: str, text: str, modifiers: int) -> str:
    # Shortcuts (Ctrl/Alt/Meta held) must not type their letter.
    if modifiers & ~_SHIFT:
        return ""
    if key in _KEY_TEXT:
        return _KEY_TEXT[key]
    # Named keys (Tab, ArrowLeft, ...) act through their key code; text would be typed.
    if len(key) != 1:
        return ""
    return text or key


def _virtual_key(key: str, code: str) -> int:
    if key in _VIRTUAL_KEYS:
        return _VIRTUAL_KEYS[key]
    if code.startswith("Key") and len(code) == 4:
        return ord(code[3])
    if code.startswith("Digit") and len(code) == 6:
        return ord(code[5])
    if len(key) == 1 and key.isalnum() and key.isascii():
        return ord(key.upper())
    return 0


def _modifiers(message: dict[str, Any]) -> int:
    value = message.get("modifiers", 0)
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= 15:
        raise InvalidInput(f"modifiers must be a 4-bit mask, got {value!r}")
    return value


def _number(message: dict[str, Any], name: str, default: float | None = None) -> float:
    value = message.get(name, default)
    if not isinstance(value, int | float) or isinstance(value, bool):
        raise InvalidInput(f"{name} must be a number")
    try:
        number = float(value)
    except OverflowError:
        number = math.inf
    if not math.isfinite(number):
        raise InvalidInput(f"{name} must be finite")
    return number


def _integer(
    message: dict[str, Any], name: str, default: int, *, minimum: int, maximum: int
) -> int:
    value = message.get(name, default)
    if not isinstance(value, int) or isinstance(value, bool) or not minimum <= value <= maximum:
        raise InvalidInput(f"{name} must be an integer in [{minimum}, {maximum}]")
    return value


def _string(message: dict[str, Any], name: str) -> str:
    value = message.get(name, "")
    if not isinstance(value, str) or len(value) > _MAX_TEXT:
        raise InvalidInput(f"{name} must be a string of at most {_MAX_TEXT} characters")
    return value
