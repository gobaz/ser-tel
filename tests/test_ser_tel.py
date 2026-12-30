"""Tests for runtime auto-login control and the control socket."""

import asyncio
import json
import shutil
import tempfile
from pathlib import Path
from types import SimpleNamespace

import ser_tel
from ser_tel import AutoLogin, AutoLoginStore, BridgeConfig, ControlServer, SerialTelnetRepeater


def make_args(**overrides):
    """CLI-like args for constructing a repeater without parsing argv."""
    values = {
        "serial_write_queue_size": 16,
        "login_user": "root",
        "login_password": "admin01",
        "login_retry_delay": 2.0,
        "auto_login": True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def make_repeater(port=2000, **overrides):
    """A repeater that is never started (no serial, no Telnet server)."""
    bridge = BridgeConfig(device=f"/dev/ttyUSB{port - 2000}", baud=115200, port=port)
    return SerialTelnetRepeater(make_args(**overrides), bridge)


def test_disabled_autologin_ignores_prompt_until_enabled():
    """A prompt seen while disabled is answered as soon as it is enabled."""
    auto_login = AutoLogin("root", "pw", retry_delay=2.0, enabled=False)
    assert auto_login.feed(b"device login: ") == (None, None)
    auto_login.set_enabled(True)
    assert auto_login.feed(b"") == ("user", b"root\r")
    assert auto_login.feed(b"Password: ") == ("password", b"pw\r")


def test_new_credentials_skip_retry_delay():
    """Changing credentials allows an immediate new attempt with them."""
    auto_login = AutoLogin("root", "old", retry_delay=60.0)
    assert auto_login.feed(b"login: ") == ("user", b"root\r")
    assert auto_login.feed(b"Login incorrect\r\nlogin: ") == (None, None)
    auto_login.set_credentials(user="admin", password="new")
    assert auto_login.feed(b"") == ("user", b"admin\r")
    assert auto_login.feed(b"Password: ") == ("password", b"new\r")
    assert auto_login.snapshot() == {"enabled": True, "user": "admin", "password": "new"}


def test_repeater_status_and_disabled_flag():
    """--no-auto-login still builds AutoLogin, reported as disabled."""
    status = make_repeater(auto_login=False).status()
    assert status["port"] == 2000
    assert status["serial_up"] is False
    assert status["autologin"] == {"enabled": False, "user": "root", "password": "admin01"}


def test_control_requests():
    """Requests are validated and applied to the right bridge."""
    first, second = make_repeater(2000), make_repeater(2001)
    control = ControlServer("/nonexistent/ctl.sock", [first, second])

    def request(message):
        return control.handle_request(json.dumps(message).encode())

    assert [b["port"] for b in request({"cmd": "status"})["bridges"]] == [2000, 2001]
    reply = request({"cmd": "autologin", "port": 2001, "enabled": "toggle"})
    assert reply["bridges"][1]["autologin"]["enabled"] is False
    assert reply["bridges"][0]["autologin"]["enabled"] is True
    reply = request({"cmd": "credentials", "port": 2000, "password": "x"})
    assert reply["bridges"][0]["autologin"]["password"] == "x"

    assert "error" in control.handle_request(b"not json")
    assert "error" in request({"cmd": "nope"})
    assert "error" in request({"cmd": "autologin", "port": 9, "enabled": True})
    assert "error" in request({"cmd": "autologin", "port": 2000, "enabled": "yes"})
    assert "error" in request({"cmd": "credentials", "port": 2000})
    assert "error" in request({"cmd": "credentials", "port": 2000, "user": ""})


def test_control_socket_subscribe_and_cleanup():
    """Subscribers get pushed updates; socket is 0600 and removed on close."""
    directory = Path(tempfile.mkdtemp(prefix="st", dir="/tmp"))
    path = directory / "ctl.sock"
    try:
        asyncio.run(_subscribe_roundtrip(path))
    finally:
        shutil.rmtree(directory)


async def _subscribe_roundtrip(path: Path):
    repeater = make_repeater(2000)
    repeater.loop = asyncio.get_running_loop()
    control = ControlServer(str(path), [repeater])
    await control.start()
    try:
        assert path.stat().st_mode & 0o777 == 0o600
        reader, writer = await asyncio.open_unix_connection(str(path))
        writer.write(b'{"cmd": "subscribe"}\n')
        first = json.loads(await reader.readline())
        assert first["bridges"][0]["autologin"]["enabled"] is True

        _, other = await asyncio.open_unix_connection(str(path))
        other.write(b'{"cmd": "autologin", "port": 2000, "enabled": false}\n')
        pushed = json.loads(await asyncio.wait_for(reader.readline(), 2))
        assert pushed["bridges"][0]["autologin"]["enabled"] is False

        # A second server on the same path refuses while the first runs.
        try:
            await ControlServer(str(path), []).start()
            raise AssertionError("second ControlServer should not start")
        except OSError:
            pass
        writer.close()
        other.close()
    finally:
        await control.close()
    assert not path.exists()


def test_default_control_socket_path(monkeypatch, tmp_path):
    """XDG_RUNTIME_DIR is preferred, with a per-user /tmp fallback."""
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    assert ser_tel.default_control_socket_path() == str(tmp_path / "ser-tel.sock")
    monkeypatch.delenv("XDG_RUNTIME_DIR")
    assert ser_tel.default_control_socket_path().startswith("/tmp/ser-tel-")


def test_unavailable_serial_warns_once_per_outage(monkeypatch, caplog):
    """Retries for a missing device are logged at DEBUG after one warning."""
    repeater = make_repeater(serial_reconnect_delay=0.001)
    attempts = []

    def fail_open():
        attempts.append(1)
        if len(attempts) >= 5:
            repeater.stop_event.set()
        raise ser_tel.serial.SerialException("could not open port")

    monkeypatch.setattr(repeater, "_open_serial", fail_open)
    caplog.set_level("DEBUG")
    assert repeater._get_or_reconnect_serial() is None  # pylint: disable=protected-access
    warnings = [r for r in caplog.records if r.levelname == "WARNING"]
    debugs = [r for r in caplog.records if "still unavailable" in r.getMessage()]
    assert len(attempts) == 5
    assert len(warnings) == 1 and "serial unavailable" in warnings[0].getMessage()
    assert len(debugs) == 4


def test_autologin_store_roundtrip_and_merge(tmp_path):
    """Saving one tty keeps the others; the file is private."""
    path = tmp_path / "state" / "autologin.json"
    store = AutoLoginStore(str(path))
    assert store.load() == {}
    usb = {"enabled": False, "user": "root", "password": "a"}
    acm = {"enabled": True, "user": "admin", "password": "b", "clients": 3}
    assert store.save("/dev/ttyUSB0", usb)
    assert AutoLoginStore(str(path)).save("/dev/ttyACM0", acm)
    assert store.load() == {
        "/dev/ttyUSB0": usb,
        "/dev/ttyACM0": {"enabled": True, "user": "admin", "password": "b"},
    }
    assert path.stat().st_mode & 0o777 == 0o600


def test_autologin_store_ignores_bad_data(tmp_path, caplog):
    """A corrupt file or malformed entries never break startup."""
    path = tmp_path / "autologin.json"
    path.write_text("{not json", encoding="utf-8")
    assert AutoLoginStore(str(path)).load() == {}
    assert "ignoring auto-login state" in caplog.text
    path.write_text(
        json.dumps({"/dev/ttyUSB0": {"enabled": "yes"}, "/dev/ttyUSB1": 5}), encoding="utf-8"
    )
    assert AutoLoginStore(str(path)).load() == {}


def test_repeater_restores_and_remembers_autologin(tmp_path):
    """Saved settings beat -n/-U/-P; runtime changes are written back."""
    store = AutoLoginStore(str(tmp_path / "autologin.json"))
    saved = {"enabled": False, "user": "admin", "password": "saved"}
    bridge = BridgeConfig(device="/dev/ttyUSB0", baud=115200, port=2000)
    repeater = SerialTelnetRepeater(make_args(), bridge, store, saved)
    assert repeater.status()["autologin"] == saved

    repeater.set_auto_login_enabled(True)
    repeater.set_auto_login_credentials(None, "new")
    assert store.load() == {"/dev/ttyUSB0": {"enabled": True, "user": "admin", "password": "new"}}

    other = SerialTelnetRepeater(make_args(), BridgeConfig("/dev/ttyUSB1", 115200, 2001), store)
    assert other.status()["autologin"] == {"enabled": True, "user": "root", "password": "admin01"}
