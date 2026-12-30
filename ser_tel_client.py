#!/usr/bin/env python3
"""Interactive ser-tel client: Telnet session, Ctrl-] hotkeys, in-pane status line.

Connects to one ser-tel bridge like `telnet`, but can switch to another bridge
in place, toggle auto-login and change its password through the ser-tel
control socket, and keeps a status line on the top row of the terminal.
"""

import argparse
import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import signal
import sys
import termios
import tty
from pathlib import Path
from typing import Optional

import telnetlib3

from ser_tel import (
    TTYACM_PORT_BASE,
    TTYUSB_PORT_BASE,
    add_control_socket_argument,
    read_lines,
)

PREFIX_KEY = 0x1D  # Ctrl-]
ESC = 0x1B
MESSAGE_SECONDS = 3.0
RECONNECT_DELAY = 1.0
CONTROL_RETRY_DELAY = 2.0
CONTROL_LINE_LIMIT = 1024 * 1024
TAIL_SIZE = 32
MAX_PICKER_PASSWORDS = 9
HELP_TEXT = "1-9 tty  n/p next/prev  a autologin  w password  s status  r redraw  q quit"

RESET = "\x1b[0m"
DIM = "\x1b[2m"
REVERSE = "\x1b[7m"
GREEN = "\x1b[32m"
RED = "\x1b[31m"

# Complete CSI sequence (params, intermediates, final byte) or RIS (full reset).
CSI_RE = re.compile(rb"\x1b\[([0-?]*)([ -/]*)([@-~])|\x1bc")
# Unfinished escape sequence at the end of a chunk: held until the rest arrives.
PARTIAL_CSI_RE = re.compile(rb"\x1b(?:\[[0-?]*[ -/]*)?\Z")
# Cursor position report (reply to ESC[6n) coming from the terminal.
CPR_RE = re.compile(rb"\x1b\[(\d+);(\d+)R")
# Alternate screen switches: the new screen lacks our status line.
SCREEN_SWITCHES = (b"?1049", b"?1047", b"?47")


def parse_target(text: str) -> int:
    """Map tN -> 2000+N, ttN -> 3000+N (like ~/bin/t.sh); a bare number is a port."""
    match = re.fullmatch(r"(tt|t)(\d+)", text)
    if match:
        base = TTYUSB_PORT_BASE if match.group(1) == "t" else TTYACM_PORT_BASE
        port = base + int(match.group(2))
    elif text.isdigit():
        port = int(text)
    else:
        raise ValueError(f"target must be tN, ttN or a TCP port, not {text!r}")
    if not 0 < port <= 65535:
        raise ValueError(f"port {port} is outside the valid range")
    return port


def short_name(device: str) -> str:
    """/dev/ttyUSB0 -> USB0."""
    name = Path(device).name
    return name[3:] if name.startswith("tty") else name


def password_store_path() -> Path:
    """Saved auto-login passwords, one per line."""
    config_home = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(config_home) / "ser-tel" / "passwords"


def load_passwords(path: Path) -> list[str]:
    """Read saved passwords, skipping blanks and duplicates."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    passwords = []
    for line in lines:
        if line and line not in passwords:
            passwords.append(line)
    return passwords


def save_password(path: Path, password: str) -> bool:
    """Append a password to the store (file mode 0600); return False on failure."""
    if not password or "\n" in password or "\r" in password:
        return False
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "a", encoding="utf-8") as handle:
            handle.write(password + "\n")
    except OSError:
        return False
    return True


def remove_password(path: Path, password: str) -> bool:
    """Delete every copy of a password from the store; return False on failure."""
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
        kept = "".join(line + "\n" for line in lines if line != password)
        temp = path.with_name(path.name + ".tmp")
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(kept)
        os.replace(temp, path)
    except OSError:
        return False
    return True


def fit_segments(segments, width: int) -> str:
    """Join (text, style) pieces, truncated to `width` visible characters."""
    out = []
    remaining = width
    for text, style in segments:
        if remaining <= 0:
            break
        text = text[:remaining]
        remaining -= len(text)
        out.append(f"{style}{text}{RESET}" if style else text)
    return "".join(out)


def find_bridge(bridges, port: int) -> Optional[dict]:
    """Return the bridge serving `port`, if known."""
    for bridge in bridges or ():
        if bridge.get("port") == port:
            return bridge
    return None


def render_status(bridges, port: int, connected: bool, notice: Optional[str], width: int) -> str:
    """Build the status line text (with SGR colors) for the top row."""
    segments = []
    if bridges is None:
        segments += [(f"port {port} ", ""), ("control n/a", DIM)]
    else:
        for index, bridge in enumerate(bridges, 1):
            mark = REVERSE if bridge["port"] == port else ""
            color = GREEN if bridge["serial_up"] else RED
            segments += [
                (f"{index}:{short_name(bridge['device'])}", mark),
                ("●" if bridge["serial_up"] else "○", color + mark),
                (" ", ""),
            ]
        segments.append(("│ ", DIM))
        current = find_bridge(bridges, port)
        if current is None:
            segments.append((f"port {port} not served", RED))
        elif current["autologin"]["enabled"]:
            autologin = current["autologin"]
            segments += [("AL:on ", GREEN), (f"{autologin['user']}/{autologin['password']}", "")]
        else:
            segments.append(("AL:off", DIM))
    if not connected:
        segments.append((" [disconnected]", RED))
    segments.append((" │ ", DIM))
    segments.append((notice, "") if notice else ("^] h help", DIM))
    return fit_segments(segments, width)


class RowShifter:
    """Moves the device's screen addressing down by `offset` rows.

    With the status line on row 1, the device's row N is shown on row N+1:
    cursor positioning (CUP/HVP/VPA) and scroll regions (DECSTBM) are shifted,
    resets re-establish our scroll region, and cursor position reports from
    the terminal are shifted back. With offset 0 everything passes unchanged.
    """

    def __init__(self):
        self.offset = 0
        self.rows = 0
        self.held = b""

    def region(self) -> bytes:
        """Scroll region that excludes the status line."""
        return f"\x1b[{self.offset + 1};{self.rows}r".encode()

    def feed(self, data: bytes) -> tuple[bytes, bool]:
        """Translate device output; return (bytes to write, status needs redraw)."""
        data = self.held + data
        partial = PARTIAL_CSI_RE.search(data)
        cut_at = partial.start() if partial else len(data)
        data, self.held = data[:cut_at], data[cut_at:]
        redraw = False

        def translate(match):
            nonlocal redraw
            out, erased = self._translate(match)
            redraw = redraw or erased
            return out

        return CSI_RE.sub(translate, data), redraw

    def release_held(self) -> bytes:
        """Give up waiting for the rest of a sequence; return it untranslated."""
        held, self.held = self.held, b""
        return held

    def _translate(self, match) -> tuple[bytes, bool]:
        if not self.offset:
            return match.group(0), False
        reset = self._translate_reset(match)
        if reset is not None:
            return reset
        return self._translate_position(match), False

    def _translate_reset(self, match) -> Optional[tuple[bytes, bool]]:
        """Resets, erases and screen switches; None for anything else."""
        whole = match.group(0)
        if whole == b"\x1bc":
            # Full reset: restore our region and start the device at its row 1.
            return whole + self.region() + f"\x1b[{self.offset + 1};1H".encode(), True
        params, intermediates, final = match.groups()
        if intermediates == b"!" and final == b"p":
            # Soft reset clears the scroll region.
            return whole + b"\x1b7" + self.region() + b"\x1b8", False
        if params in SCREEN_SWITCHES and final in (b"h", b"l"):
            return whole + b"\x1b7" + self.region() + b"\x1b8", True
        if final == b"J":
            return whole, params in (b"1", b"2")
        return None

    def _translate_position(self, match) -> bytes:
        """Shift CUP/HVP/VPA rows and DECSTBM margins by the offset."""
        whole = match.group(0)
        params, intermediates, final = match.groups()
        if (
            intermediates
            or params[:1] in (b"<", b"=", b">", b"?")
            or final not in (b"H", b"f", b"d", b"r")
        ):
            return whole
        try:
            values = [int(value) if value else 0 for value in params.split(b";")]
        except ValueError:
            return whole
        if final == b"r":
            top = max(values[0], 1) + self.offset
            bottom = values[1] + self.offset if len(values) > 1 and values[1] else self.rows
            # DECSTBM homes the cursor to the device's row 1, i.e. ours row 2.
            return f"\x1b[{top};{min(bottom, self.rows)}r\x1b[{self.offset + 1};1H".encode()
        values[0] = min(max(values[0], 1) + self.offset, self.rows)
        return f"\x1b[{';'.join(map(str, values))}".encode() + final

    def shift_reports(self, data: bytes) -> bytes:
        """Translate cursor position reports from the terminal for the device."""
        if not self.offset:
            return data

        def shift(match):
            row = max(int(match.group(1)) - self.offset, 1)
            return f"\x1b[{row};".encode() + match.group(2) + b"R"

        return CPR_RE.sub(shift, data)


def ends_mid_sequence(tail: bytes) -> bool:
    """True if output stops inside an escape sequence or a UTF-8 character."""
    return _ends_mid_escape(tail) or _ends_mid_utf8(tail)


def _ends_mid_escape(tail: bytes) -> bool:
    esc = tail.rfind(b"\x1b")
    if esc == -1:
        return False
    rest = tail[esc + 1 :]
    kind = rest[:1]
    return (
        not rest
        or (kind == b"[" and not re.search(rb"[\x40-\x7e]", rest[1:]))
        or (kind == b"]" and b"\x07" not in rest)
        or (kind in (b"(", b")", b"#", b"%") and len(rest) < 2)
    )


def _ends_mid_utf8(tail: bytes) -> bool:
    for back in range(1, min(4, len(tail)) + 1):
        byte = tail[-back]
        if byte & 0xC0 == 0x80:
            continue
        if byte >= 0xC0:
            need = 2 if byte < 0xE0 else 3 if byte < 0xF0 else 4
            return back < need
        return False
    return False


class StatusScreen:  # pylint: disable=too-many-instance-attributes
    """Owns the terminal's top row: scroll region, status drawing, restore."""

    def __init__(self, fd: int):
        self.fd = fd
        self.rows, self.cols = self._size()
        self.visible = True
        self.active = False
        self.tail = b""
        self.need_region = False
        self.need_draw = True
        self.line = ""
        self.retry_handle = None
        self.retry_count = 0
        self.cursor_query = None
        self.shifter = RowShifter()
        self.shifter.rows = self.rows

    def _size(self) -> tuple[int, int]:
        try:
            size = os.get_terminal_size(self.fd)
        except OSError:
            return 0, 0
        return size.lines, size.columns

    @property
    def usable(self) -> bool:
        """Whether the status line is shown at all."""
        return self.visible and self.rows >= 3 and self.cols >= 10

    def write(self, data: bytes):
        """Write all bytes to the terminal."""
        view = memoryview(data)
        while view:
            written = os.write(self.fd, view)
            view = view[written:]

    def output(self, data: bytes):
        """Translate and write device output; note whether it hit our row."""
        out, redraw = self.shifter.feed(data)
        self.write(out)
        self.tail = (self.tail + out)[-TAIL_SIZE:]
        self.need_draw = self.need_draw or redraw
        self.retry_count = 0
        if self.shifter.held:
            self._schedule_retry()
        self.flush()

    def set_line(self, text: str):
        """Replace the status text and draw it when safe."""
        if text != self.line or not self.active:
            self.line = text
            self.need_draw = True
        self.flush()

    def force(self):
        """Re-apply the scroll region and redraw."""
        self.need_region = self.need_draw = True
        self.flush()

    def flush(self):
        """Apply pending work unless output stopped mid escape sequence."""
        if not (self.need_region or self.need_draw):
            return
        if ends_mid_sequence(self.tail) and self.retry_count < 5:
            self._schedule_retry()
            return
        if not self.usable:
            self._release()
        elif not self.active:
            self._query_cursor()
            return
        else:
            if self.need_region:
                self._set_region()
            self._draw()
        self.need_region = self.need_draw = False

    def _schedule_retry(self):
        if self.retry_handle is not None:
            return

        def retry():
            self.retry_handle = None
            self.retry_count += 1
            if self.shifter.held:
                self.write(self.shifter.release_held())
            self.flush()

        self.retry_handle = asyncio.get_running_loop().call_later(0.2, retry)

    def _query_cursor(self):
        """Ask where the cursor is before taking row 1 (reply: cursor_reported)."""
        if self.cursor_query is None:
            self.write(b"\x1b[6n")
            self.cursor_query = asyncio.get_running_loop().call_later(
                0.3, self._claim, None
            )

    def cursor_reported(self, row: int) -> bool:
        """Handle a cursor position report; False if we did not ask for one."""
        if self.cursor_query is None:
            return False
        self.cursor_query.cancel()
        self._claim(row)
        return True

    async def settle(self):
        """Wait (briefly) until the status line has taken row 1."""
        for _ in range(50):
            if self.cursor_query is None:
                return
            await asyncio.sleep(0.01)

    def _claim(self, cursor_row: Optional[int]):
        """Take row 1 for the status line and shift the device below it."""
        self.cursor_query = None
        if self.active or not self.usable:
            return
        if cursor_row == 1:
            # Push the cursor's line down instead of drawing over it.
            self.write(b"\x1b7\x1b[L\x1b8\x1b[B")
        self.active = True
        self.shifter.offset = 1
        self._set_region()
        self._draw()
        self.need_region = self.need_draw = False

    def _set_region(self):
        # DECSTBM homes the cursor, hence DECSC/DECRC around it.
        self.shifter.rows = self.rows
        self.write(b"\x1b7" + self.shifter.region() + b"\x1b8")

    def _draw(self):
        self.write(b"\x1b7" + f"\x1b[1;1H{RESET}\x1b[2K{self.line}{RESET}".encode() + b"\x1b8")

    def _release(self):
        """Give the whole screen back and blank our row."""
        if self.active:
            self.write(b"\x1b7\x1b[r\x1b[1;1H\x1b[2K\x1b8")
            self.active = False
            self.shifter.offset = 0

    def resize(self):
        """Follow a terminal size change."""
        self.rows, self.cols = self._size()
        self.shifter.rows = self.rows
        self.force()

    def toggle(self):
        """Hide or show the status line."""
        self.visible = not self.visible
        self.force()

    def restore(self):
        """Leave the terminal as we found it."""
        for handle in (self.retry_handle, self.cursor_query):
            if handle is not None:
                handle.cancel()
        self.retry_handle = self.cursor_query = None
        if self.shifter.held:
            self.write(self.shifter.release_held())
        self._release()


class ControlLink:
    """Subscription to the ser-tel control socket, reconnecting as needed."""

    def __init__(self, path: str, on_status, on_error):
        self.path = path
        self.on_status = on_status
        self.on_error = on_error
        self.writer = None
        self.bridges: Optional[list] = None

    async def run(self, stop: asyncio.Event):
        """Keep a subscription open until `stop` is set."""
        while not stop.is_set():
            try:
                reader, writer = await asyncio.open_unix_connection(
                    self.path, limit=CONTROL_LINE_LIMIT
                )
            except OSError:
                await wait_or_timeout(stop, CONTROL_RETRY_DELAY)
                continue
            self.writer = writer
            self.send({"cmd": "subscribe"})
            try:
                async for line in read_lines(reader):
                    self.handle_line(line)
            except (OSError, ValueError):
                pass
            finally:
                self.writer = None
                writer.close()
                self.bridges = None
                self.on_status()
            await wait_or_timeout(stop, CONTROL_RETRY_DELAY)

    def handle_line(self, line: bytes):
        """Process one message from the server."""
        try:
            message = json.loads(line)
        except ValueError:
            return
        if not isinstance(message, dict):
            return
        if isinstance(message.get("bridges"), list):
            self.bridges = message["bridges"]
            self.on_status()
        elif "error" in message:
            self.on_error(f"control: {message['error']}")

    def send(self, request: dict) -> bool:
        """Send a request; False when the socket is not connected."""
        if self.writer is None or self.writer.is_closing():
            return False
        self.writer.write(json.dumps(request).encode("utf-8") + b"\n")
        return True


async def wait_or_timeout(event: asyncio.Event, timeout: float):
    """Wait until `event` is set or `timeout` seconds pass."""
    with contextlib.suppress(asyncio.TimeoutError):
        await asyncio.wait_for(event.wait(), timeout)


class KeyHandler:  # pylint: disable=too-few-public-methods
    """Turns keyboard input into device bytes or client actions.

    Modes: normal (pass-through), prefix (after Ctrl-]), picker (choose a
    saved password), delete (remove a saved password), input (type a new
    password).
    """

    def __init__(self, client, store: Path):
        self.client = client
        self.store = store
        self.mode = "normal"
        self.passwords: list[str] = []
        self.typed = bytearray()

    def feed(self, data: bytes):
        """Handle a chunk of keyboard input."""
        passthrough = bytearray()
        for byte in data:
            if self.mode == "normal" and byte != PREFIX_KEY:
                passthrough.append(byte)
                continue
            if passthrough:
                self.client.send_to_device(bytes(passthrough))
                passthrough.clear()
            if self.mode == "normal":
                self.mode = "prefix"
                self.client.set_notice("^] " + HELP_TEXT)
            else:
                getattr(self, f"_key_{self.mode}")(byte)
        if passthrough:
            self.client.send_to_device(bytes(passthrough))

    def _finish(self):
        self.mode = "normal"
        self.client.set_notice(None)

    def _key_prefix(self, byte: int):
        self._finish()
        char = chr(byte)
        if byte == PREFIX_KEY:
            self.client.send_to_device(bytes([PREFIX_KEY]))
        elif char in "123456789":
            self.client.switch_index(int(char) - 1)
        elif char == "w":
            self._open_picker()
        else:
            action = {
                "n": lambda: self.client.switch_relative(1),
                "p": lambda: self.client.switch_relative(-1),
                "a": self.client.toggle_autologin,
                "s": self.client.toggle_status,
                "r": self.client.redraw,
                "q": self.client.quit,
                "h": lambda: self.client.show_message(HELP_TEXT),
            }.get(char)
            if action is not None:
                action()

    def _open_picker(self, seed: bool = True, note: str = ""):
        self.passwords = load_passwords(self.store)
        current = self.client.current_password()
        if seed and not self.passwords and current and save_password(self.store, current):
            self.passwords = [current]
        self.passwords = self.passwords[:MAX_PICKER_PASSWORDS]
        self.mode = "picker"
        extra = "  n:new  d:delete  Esc:cancel" if self.passwords else "  n:new  Esc:cancel"
        prefix = f"{note} │ " if note else ""
        self.client.set_notice(prefix + " ".join(["password:", *self._choices()]) + extra)

    def _choices(self) -> list[str]:
        return [f"{i}:{pw}" for i, pw in enumerate(self.passwords, 1)]

    def _picked(self, char: str) -> Optional[str]:
        """Saved password for a digit key, if there is one."""
        if char.isdigit() and 1 <= int(char) <= len(self.passwords):
            return self.passwords[int(char) - 1]
        return None

    def _key_picker(self, byte: int):
        self._finish()
        char = chr(byte)
        picked = self._picked(char)
        if picked is not None:
            self.client.apply_password(picked)
        elif char == "n":
            self.typed.clear()
            self.mode = "input"
            self._show_input()
        elif char == "d" and self.passwords:
            self.mode = "delete"
            self.client.set_notice(" ".join(["delete:", *self._choices()]) + "  Esc:back")

    def _key_delete(self, byte: int):
        picked = self._picked(chr(byte))
        if picked is None:
            # Esc or any other key: back to the picker.
            self._open_picker(seed=False)
            return
        if remove_password(self.store, picked):
            note = f"deleted {picked}"
        else:
            note = f"could not update {self.store}"
        # Stay in the picker so more entries can be deleted or one picked.
        self._open_picker(seed=False, note=note)

    def _show_input(self):
        self.client.set_notice(f"new password: {'*' * len(self.typed)}  Enter:set Esc:cancel")

    def _key_input(self, byte: int):
        if byte in (ESC, 0x03, PREFIX_KEY):
            self.typed.clear()
            self._finish()
        elif byte in (0x0D, 0x0A):
            password = self.typed.decode("utf-8", errors="replace")
            self.typed.clear()
            self._finish()
            if password:
                if password not in load_passwords(self.store):
                    save_password(self.store, password)
                self.client.apply_password(password)
        elif byte in (0x7F, 0x08):
            del self.typed[-1:]
            self._show_input()
        elif byte >= 0x20:
            self.typed.append(byte)
            self._show_input()


class Client:
    """One interactive session: Telnet link, control link, screen, keys."""

    def __init__(self, args):
        self.host = args.host
        self.port = parse_target(args.target)
        self.control = ControlLink(args.control_socket, self.update_status, self.show_message)
        self.screen = StatusScreen(sys.stdout.fileno())
        self.keys = KeyHandler(self, password_store_path())
        self.writer = None
        self.notice: Optional[str] = None
        self.message: Optional[str] = None
        self.message_handle = None
        self.done = asyncio.Event()
        self.wakeup = asyncio.Event()

    # --- status ---------------------------------------------------------

    def update_status(self):
        """Redraw the status line from current state."""
        text = render_status(
            self.control.bridges,
            self.port,
            self.writer is not None,
            self.notice or self.message,
            max(self.screen.cols - 1, 0),
        )
        self.screen.set_line(text)

    def set_notice(self, text: Optional[str]):
        """Show a persistent prompt (None to clear)."""
        self.notice = text
        self.update_status()

    def show_message(self, text: str):
        """Show a short-lived message."""
        self.message = text
        if self.message_handle is not None:
            self.message_handle.cancel()
        self.message_handle = asyncio.get_running_loop().call_later(
            MESSAGE_SECONDS, self._clear_message
        )
        self.update_status()

    def _clear_message(self):
        self.message = None
        self.message_handle = None
        self.update_status()

    def set_user_var(self):
        """Tell WezTerm (OSC 1337) which device this pane shows; empty on exit."""
        bridge = find_bridge(self.control.bridges, self.port)
        value = "" if self.done.is_set() else (bridge["device"] if bridge else str(self.port))
        encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
        self.screen.write(f"\x1b]1337;SetUserVar=SER_TEL={encoded}\x07".encode())

    def current_password(self) -> Optional[str]:
        """Auto-login password of the current bridge, if known."""
        bridge = find_bridge(self.control.bridges, self.port)
        return bridge["autologin"]["password"] if bridge else None

    # --- actions (called by KeyHandler) ---------------------------------

    def send_to_device(self, data: bytes):
        """Forward keyboard bytes to the bridge."""
        if self.writer is not None:
            self.writer.write(data)

    def switch_index(self, index: int):
        """Switch to the Nth bridge shown in the status line."""
        bridges = self.control.bridges
        if bridges is None:
            self.show_message("control unavailable")
        elif index >= len(bridges):
            self.show_message(f"no tty #{index + 1}")
        else:
            self.switch_port(bridges[index]["port"])

    def switch_relative(self, step: int):
        """Switch to the next/previous bridge."""
        bridges = self.control.bridges
        if not bridges:
            self.show_message("control unavailable")
            return
        ports = [bridge["port"] for bridge in bridges]
        index = ports.index(self.port) if self.port in ports else -1
        self.switch_port(ports[(index + step) % len(ports)])

    def switch_port(self, port: int):
        """Reconnect this pane to another bridge."""
        if port == self.port:
            return
        self.port = port
        bridge = find_bridge(self.control.bridges, port)
        self.show_message(f"-> {short_name(bridge['device']) if bridge else port}")
        self._drop_session()

    def toggle_autologin(self):
        """Flip auto-login for the current bridge."""
        if not self.control.send({"cmd": "autologin", "port": self.port, "enabled": "toggle"}):
            self.show_message("control unavailable")

    def apply_password(self, password: str):
        """Set the auto-login password for the current bridge."""
        request = {"cmd": "credentials", "port": self.port, "password": password}
        if self.control.send(request):
            self.show_message("password set")
        else:
            self.show_message("control unavailable")

    def toggle_status(self):
        """Hide/show the status line."""
        self.screen.toggle()
        self.update_status()

    def redraw(self):
        """Re-apply scroll region and redraw."""
        self.screen.force()

    def quit(self):
        """End the session."""
        self.done.set()
        self._drop_session()

    def _drop_session(self):
        if self.writer is not None:
            self.writer.close()
        self.wakeup.set()

    # --- event loop -----------------------------------------------------

    def _on_stdin(self):
        try:
            data = os.read(sys.stdin.fileno(), 4096)
        except OSError:
            data = b""
        if not data:
            self.quit()
            return
        match = CPR_RE.search(data)
        if match and self.screen.cursor_reported(int(match.group(1))):
            data = data[: match.start()] + data[match.end() :]
        self.keys.feed(self.screen.shifter.shift_reports(data))

    def _on_resize(self):
        self.screen.resize()
        self.update_status()

    async def run(self):
        """Run until quit; the terminal must already be in raw mode."""
        loop = asyncio.get_running_loop()
        loop.add_reader(sys.stdin.fileno(), self._on_stdin)
        loop.add_signal_handler(signal.SIGWINCH, self._on_resize)
        for sig in (signal.SIGTERM, signal.SIGHUP):
            loop.add_signal_handler(sig, self.quit)
        control_task = asyncio.create_task(self.control.run(self.done))
        try:
            self.update_status()
            await self.screen.settle()
            # Give the control link a moment so the first screen shows tty names.
            for _ in range(30):
                if self.control.bridges is not None:
                    break
                await asyncio.sleep(0.01)
            await self._session_loop()
        finally:
            control_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await control_task
            loop.remove_reader(sys.stdin.fileno())
            for sig in (signal.SIGWINCH, signal.SIGTERM, signal.SIGHUP):
                loop.remove_signal_handler(sig)
            if self.message_handle is not None:
                self.message_handle.cancel()
            self.done.set()
            self.screen.restore()
            self.set_user_var()

    async def _session_loop(self):
        while not self.done.is_set():
            port = self.port
            self.wakeup.clear()
            try:
                reader, writer = await asyncio.wait_for(
                    telnetlib3.open_connection(
                        self.host,
                        port,
                        encoding=False,
                        term=os.environ.get("TERM", "xterm"),
                        cols=self.screen.cols or 80,
                        rows=max(self.screen.rows - 1, 1),
                        connect_maxwait=0.5,
                    ),
                    timeout=5.0,
                )
            except (OSError, asyncio.TimeoutError):
                self.update_status()
                await wait_or_timeout(self.wakeup, RECONNECT_DELAY)
                continue

            self.writer = writer
            self.set_user_var()
            bridge = find_bridge(self.control.bridges, port)
            name = short_name(bridge["device"]) if bridge else "port"
            self.screen.output(f"\r\n{DIM}[{name} :{port}]{RESET}\r\n".encode())
            self.update_status()
            try:
                while not self.done.is_set() and port == self.port:
                    data = await reader.read(65536)
                    if not data:
                        break
                    self.screen.output(data)
            except (OSError, ConnectionError):
                pass
            finally:
                self.writer = None
                writer.close()
                self.update_status()
            if port == self.port and not self.done.is_set():
                await wait_or_timeout(self.wakeup, RECONNECT_DELAY)


def parse_args(argv=None):
    """Parse command-line arguments."""
    parser = argparse.ArgumentParser(
        description=(
            "Connect to a ser-tel bridge. Ctrl-] then: 1-9 switch tty, n/p next/prev, "
            "a toggle auto-login, w auto-login password, s status line, r redraw, "
            "q quit, Ctrl-] send Ctrl-]."
        )
    )
    parser.add_argument("target", help="tN (port 2000+N), ttN (port 3000+N) or a TCP port")
    parser.add_argument("--host", default="127.0.0.1", help="ser-tel host (default: 127.0.0.1)")
    add_control_socket_argument(parser, "ser-tel control socket")
    parser.add_argument("--log-file", help="write debug log here (default: no logging)")
    args = parser.parse_args(argv)
    try:
        parse_target(args.target)
    except ValueError as exc:
        parser.error(str(exc))
    return args


def main(argv=None):
    """Program entrypoint."""
    args = parse_args(argv)
    if args.log_file:
        logging.basicConfig(filename=args.log_file, level=logging.DEBUG)
    else:
        logging.getLogger().addHandler(logging.NullHandler())

    stdin_fd = sys.stdin.fileno()
    if not os.isatty(stdin_fd) or not os.isatty(sys.stdout.fileno()):
        sys.exit("ser-tel-connect: stdin and stdout must be a terminal")

    saved = termios.tcgetattr(stdin_fd)
    tty.setraw(stdin_fd)
    try:
        asyncio.run(Client(args).run())
    except KeyboardInterrupt:
        pass
    finally:
        termios.tcsetattr(stdin_fd, termios.TCSADRAIN, saved)
        sys.stdout.write("\r\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
