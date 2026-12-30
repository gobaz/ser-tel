"""Tests for ser-tel-connect's pure logic: targets, status line, keys."""

import re

import pytest

from ser_tel_client import (
    PREFIX_KEY,
    KeyHandler,
    ends_mid_sequence,
    load_passwords,
    parse_target,
    RowShifter,
    render_status,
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


def make_shifter(offset=1, rows=40):
    """RowShifter as used with the status line on row 1."""
    shifter = RowShifter()
    shifter.offset, shifter.rows = offset, rows
    return shifter


def test_row_shifter_moves_addressing_down():
    """Cursor positioning and scroll regions land one row lower."""
    shifter = make_shifter()
    assert shifter.feed(b"\x1b[H\x1b[J$ ") == (b"\x1b[2H\x1b[J$ ", False)
    moved = shifter.feed(b"\x1b[5;10H\x1b[3;1f\x1b[7d")
    assert moved == (b"\x1b[6;10H\x1b[4;1f\x1b[8d", False)
    assert shifter.feed(b"\x1b[40;1H") == (b"\x1b[40;1H", False)
    assert shifter.feed(b"\x1b[r") == (b"\x1b[2;40r\x1b[2;1H", False)
    assert shifter.feed(b"\x1b[1;24r") == (b"\x1b[2;25r\x1b[2;1H", False)
    styled = b"\x1b[1;31mred\x1b[0m\x1b[?25l"
    assert shifter.feed(styled) == (styled, False)


def test_row_shifter_resets_and_redraws():
    """Erases and screen switches that hit row 1 ask for a redraw."""
    shifter = make_shifter()
    assert shifter.feed(b"\x1b[2J") == (b"\x1b[2J", True)
    assert shifter.feed(b"\x1b[J") == (b"\x1b[J", False)
    assert shifter.feed(b"\x1bc") == (b"\x1bc\x1b[2;40r\x1b[2;1H", True)
    assert shifter.feed(b"\x1b[?1049h") == (b"\x1b[?1049h\x1b7\x1b[2;40r\x1b8", True)
    assert shifter.feed(b"\x1b[!p") == (b"\x1b[!p\x1b7\x1b[2;40r\x1b8", False)


def test_row_shifter_holds_split_sequences_and_passes_when_off():
    """A sequence split across chunks is translated once complete."""
    shifter = make_shifter()
    assert shifter.feed(b"abc\x1b[1") == (b"abc", False)
    assert shifter.feed(b"0;5H") == (b"\x1b[11;5H", False)
    assert shifter.feed(b"\x1b") == (b"", False)
    assert shifter.release_held() == b"\x1b"
    off = make_shifter(offset=0)
    assert off.feed(b"\x1b[H\x1b[r\x1bc") == (b"\x1b[H\x1b[r\x1bc", False)


def test_cursor_reports_shift_back():
    """The device sees its own coordinates in cursor position reports."""
    assert make_shifter().shift_reports(b"\x1b[10;5R") == b"\x1b[9;5R"
    # Shift+F3 (ESC[1;2R) looks like a report for row 1 and stays unchanged.
    assert make_shifter().shift_reports(b"\x1b[1;2R") == b"\x1b[1;2R"
    assert make_shifter(offset=0).shift_reports(b"\x1b[10;5R") == b"\x1b[10;5R"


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


def test_password_picker_delete(tmp_path):
    """d + digit removes a saved password and keeps the picker open."""
    store = tmp_path / "passwords"
    store.write_text("admin01\nsecret\nother\n", encoding="utf-8")
    store.chmod(0o600)
    client = FakeClient()
    keys = KeyHandler(client, store=store)

    keys.feed(b"\x1dw")
    assert "d:delete" in client.notice
    keys.feed(b"d")
    assert client.notice.startswith("delete: 1:admin01 2:secret 3:other")
    keys.feed(b"2")
    assert load_passwords(store) == ["admin01", "other"]
    assert store.stat().st_mode & 0o777 == 0o600
    assert client.notice.startswith("deleted secret │ password: 1:admin01 2:other")
    assert keys.mode == "picker"

    # Esc in delete mode goes back to the picker; a digit there still picks.
    keys.feed(b"d\x1b2")
    assert client.calls[-1] == ("apply_password", "other")

    # Deleting everything does not re-seed while the picker stays open.
    keys.feed(b"\x1dwd1d1")
    assert not load_passwords(store)
    assert "d:delete" not in client.notice
    keys.feed(b"\x1b")
    assert keys.mode == "normal"
