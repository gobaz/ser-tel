"""Tests for ser-tel-connect's pure logic: targets, status line, keys."""

import re

import pytest

from ser_tel_client import (
    PREFIX_KEY,
    KeyHandler,
    ends_mid_sequence,
    load_passwords,
    parse_target,
    render_status,
    scan_output,
)

SGR_RE = re.compile(r"\x1b\[[0-9;]*m")


def bridge(port, device, serial_up=True, enabled=True):
    """One bridge entry as the control socket reports it."""
    return {
        "device": device,
        "port": port,
        "serial_up": serial_up,
        "clients": 1,
        "autologin": {"enabled": enabled, "user": "root", "password": "admin01"},
    }


BRIDGES = [
    bridge(2000, "/dev/ttyUSB0"),
    bridge(2001, "/dev/ttyUSB1", serial_up=False),
    bridge(3000, "/dev/ttyACM0", enabled=False),
]


def test_parse_target():
    """Same mapping as ~/bin/t.sh, plus bare ports."""
    assert parse_target("t0") == 2000
    assert parse_target("t12") == 2012
    assert parse_target("tt1") == 3001
    assert parse_target("4000") == 4000
    for bad in ("x1", "t", "70000", "t63536"):
        with pytest.raises(ValueError):
            parse_target(bad)


def test_render_status_content_and_width():
    """Lists all ttys, shows current auto-login, truncates to width."""
    text = SGR_RE.sub("", render_status(BRIDGES, 2000, True, None, 200))
    assert text.startswith("1:USB0● 2:USB1○ 3:ACM0● │ AL:on root/admin01")
    assert "^] h help" in text
    text = SGR_RE.sub("", render_status(BRIDGES, 3000, False, "hello", 200))
    assert "AL:off" in text and "[disconnected]" in text and text.endswith("hello")
    assert len(SGR_RE.sub("", render_status(BRIDGES, 2000, True, None, 20))) == 20
    assert "control n/a" in render_status(None, 2000, True, None, 80)


def test_scan_output():
    """Region resets reclaim the row; smaller device regions are respected."""
    rows = 40
    assert scan_output(b"\x1b[r", rows) == (True, True)
    assert scan_output(b"\x1bc", rows) == (True, True)
    assert scan_output(b"\x1b[1;40r", rows) == (True, True)
    assert scan_output(b"\x1b[1;24r", rows) == (False, False)
    assert scan_output(b"\x1b[H\x1b[J", rows) == (False, True)
    assert scan_output(b"\x1b[?1049l", rows) == (False, True)
    assert scan_output(b"plain text\r\n", rows) == (False, False)
    # Matches that end inside the already-seen prefix are not counted again.
    assert scan_output(b"\x1b[rabc", rows, start=4) == (False, False)


def test_ends_mid_sequence():
    """Status drawing must wait for complete escapes and UTF-8 characters."""
    assert ends_mid_sequence(b"abc\x1b")
    assert ends_mid_sequence(b"abc\x1b[1;3")
    assert ends_mid_sequence(b"\x1b]0;title")
    assert ends_mid_sequence("é".encode()[:1])
    assert not ends_mid_sequence(b"abc\x1b[1;3m")
    assert not ends_mid_sequence(b"\x1b]0;title\x07")
    assert not ends_mid_sequence("é".encode())
    assert not ends_mid_sequence(b"plain")


class FakeClient:
    """Records what KeyHandler asks the client to do."""

    def __init__(self):
        self.calls = []
        self.notice = None

    def __getattr__(self, name):
        def record(*args):
            self.calls.append((name, *args))

        return record

    def set_notice(self, text):
        """Remember the latest prompt instead of recording it."""
        self.notice = text

    def current_password(self):
        """Password the server currently reports."""
        return "admin01"


def test_keys_passthrough_and_prefix():
    """Plain bytes go to the device; Ctrl-] commands become actions."""
    client = FakeClient()
    keys = KeyHandler(client, store=None)
    keys.feed(b"ab\x1d2cd")
    keys.feed(bytes([PREFIX_KEY, PREFIX_KEY]))
    keys.feed(b"\x1dn\x1da\x1dq\x1dz")
    assert client.calls == [
        ("send_to_device", b"ab"),
        ("switch_index", 1),
        ("send_to_device", b"cd"),
        ("send_to_device", bytes([PREFIX_KEY])),
        ("switch_relative", 1),
        ("toggle_autologin",),
        ("quit",),
    ]
    assert keys.mode == "normal" and client.notice is None


def test_password_picker_and_new_password(tmp_path):
    """Picker seeds the store, picks by digit, and saves typed passwords."""
    store = tmp_path / "ser-tel" / "passwords"
    client = FakeClient()
    keys = KeyHandler(client, store=store)

    keys.feed(b"\x1dw")
    assert "1:admin01" in client.notice
    keys.feed(b"1")
    assert client.calls[-1] == ("apply_password", "admin01")
    assert store.stat().st_mode & 0o777 == 0o600

    keys.feed(b"\x1dwnse\x7fecret")
    assert client.notice.startswith("new password: ******")
    keys.feed(b"\r")
    assert client.calls[-1] == ("apply_password", "secret")
    assert load_passwords(store) == ["admin01", "secret"]

    keys.feed(b"\x1dwnabc\x1b")
    assert client.calls[-1] == ("apply_password", "secret")
    assert keys.mode == "normal"
