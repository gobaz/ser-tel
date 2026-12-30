#!/usr/bin/env python3
"""Serial-to-multi-client Telnet bridge with auto-reconnect support."""

import argparse
import asyncio
import json
import logging
import os
import queue
import re
import signal
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Optional

import serial
import telnetlib3

SERIAL_LOST_NOTICE = b"\r\n[serial] lost\r\n"
SERIAL_RECONNECTED_NOTICE = b"\r\n[serial] reconnected\r\n"
TTYUSB_PORT_BASE = 2000
TTYACM_PORT_BASE = 3000
DEFAULT_TTY_DEVICES = ("/dev/ttyUSB0", "/dev/ttyUSB1", "/dev/ttyUSB2", "/dev/ttyACM0")
DEFAULT_LOGIN_USER = "root"
DEFAULT_LOGIN_PASSWORD = "admin01"
LOGIN_PROMPT_RE = re.compile(rb"login:\s*$", re.IGNORECASE)
PASSWORD_PROMPT_RE = re.compile(rb"password:\s*$", re.IGNORECASE)
ACTIVATE_PROMPT_RE = re.compile(
    rb"please press enter to activate this console\.?\s*$", re.IGNORECASE
)
AUTO_LOGIN_TAIL_SIZE = 256
AUTO_LOGIN_PASSWORD_WINDOW = 10.0
CONTROL_LINE_LIMIT = 64 * 1024
CONTROL_SUBSCRIBER_MAX_BUFFER = 1024 * 1024


def default_control_socket_path() -> str:
    """Return the per-user control socket path shared by server and client."""
    runtime_dir = os.environ.get("XDG_RUNTIME_DIR")
    if runtime_dir and os.path.isdir(runtime_dir):
        return os.path.join(runtime_dir, "ser-tel.sock")
    return f"/tmp/ser-tel-{os.getuid()}.sock"


def add_control_socket_argument(parser: argparse.ArgumentParser, help_text: str):
    """Add the -s/--control-socket option shared by server and client."""
    parser.add_argument(
        "-s",
        "--control-socket",
        default=default_control_socket_path(),
        metavar="PATH",
        help=help_text + " (default: %(default)s).",
    )


def default_autologin_state_path() -> str:
    """Where per-tty auto-login settings are remembered between runs."""
    state_home = os.environ.get("XDG_STATE_HOME") or os.path.join(
        os.path.expanduser("~"), ".local", "state"
    )
    return os.path.join(state_home, "ser-tel", "autologin.json")


class AutoLoginStore:
    """Per-tty auto-login settings in a JSON file (mode 0600), keyed by device.

    Each save re-reads the file and replaces only one device's entry, so
    several ser-tel instances serving different ttys can share the file.
    """

    FIELDS = (("enabled", bool), ("user", str), ("password", str))

    def __init__(self, path: str):
        self.path = Path(path)

    def load(self) -> dict:
        """Return {device: settings}; a missing or unreadable file gives {}."""
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            logging.warning("ignoring auto-login state %s: %s", self.path, exc)
            return {}
        if not isinstance(data, dict):
            logging.warning("ignoring auto-login state %s: not a JSON object", self.path)
            return {}
        return {
            device: entry
            for device, entry in data.items()
            if isinstance(entry, dict)
            and all(isinstance(entry.get(key), kind) for key, kind in self.FIELDS)
        }

    def save(self, device: str, settings: dict) -> bool:
        """Remember one device's settings; returns False (and warns) on failure."""
        data = self.load()
        data[device] = {key: settings[key] for key, _ in self.FIELDS}
        temp = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, indent=2, sort_keys=True)
                handle.write("\n")
            os.replace(temp, self.path)
        except OSError as exc:
            logging.warning("could not save auto-login state %s: %s", self.path, exc)
            return False
        return True


async def read_lines(reader: asyncio.StreamReader):
    """Yield lines from a stream until EOF."""
    while True:
        line = await reader.readline()
        if not line:
            return
        yield line


@dataclass(frozen=True)
class BridgeConfig:
    """Configuration for one independent serial-to-Telnet bridge."""

    device: str
    baud: int
    port: int


@dataclass
class SerialConnectionState:
    """Mutable state shared by the serial worker threads."""

    serial_lock: threading.Lock
    ser: Optional[serial.Serial] = None
    # True once this outage was reported; repeats are logged at DEBUG only.
    outage_logged: bool = False
    serial_was_lost: bool = False
    read_thread: Optional[threading.Thread] = None
    write_thread: Optional[threading.Thread] = None


class AutoLogin:
    """Detect login/password prompts in serial RX and produce credential replies.

    Fed from the serial read thread and reconfigured from the event loop
    (control socket), so all state is guarded by `lock`.
    """

    def __init__(self, user: str, password: str, retry_delay: float, enabled: bool = True):
        self.lock = threading.Lock()
        self.enabled = enabled
        self.user = user.encode("utf-8")
        self.password = password.encode("utf-8")
        self.retry_delay = retry_delay
        self.tail = b""
        self.sent_user_at: Optional[float] = None
        self.last_attempt_at: Optional[float] = None
        self.last_activate_at: Optional[float] = None

    @property
    def user_name(self) -> str:
        """Current auto-login user name as text."""
        with self.lock:
            return self.user.decode("utf-8", errors="replace")

    def snapshot(self) -> dict:
        """Return the current settings for status reporting."""
        with self.lock:
            return {
                "enabled": self.enabled,
                "user": self.user.decode("utf-8", errors="replace"),
                "password": self.password.decode("utf-8", errors="replace"),
            }

    def set_enabled(self, enabled: bool):
        """Turn prompt answering on or off; the RX tail is kept for re-evaluation."""
        with self.lock:
            self.enabled = enabled
            self._forget_attempts()

    def set_credentials(self, user: Optional[str] = None, password: Optional[str] = None):
        """Replace the user and/or password; allows an immediate new attempt."""
        with self.lock:
            if user is not None:
                self.user = user.encode("utf-8")
            if password is not None:
                self.password = password.encode("utf-8")
            self._forget_attempts()

    def _forget_attempts(self):
        """Drop retry timers and any half-finished login exchange (lock held)."""
        self.sent_user_at = None
        self.last_attempt_at = None
        self.last_activate_at = None

    def reset(self):
        """Forget buffered output and any in-progress login exchange."""
        with self.lock:
            self.tail = b""
            self.sent_user_at = None

    def feed(self, data: bytes) -> tuple[Optional[str], Optional[bytes]]:
        """Consume serial RX; return (step, reply) when a prompt must be answered.

        Feeding b"" re-checks the buffered output, e.g. after a settings change.
        """
        with self.lock:
            self.tail = (self.tail + data)[-AUTO_LOGIN_TAIL_SIZE:]
            if not self.enabled:
                return None, None
            return self._match_prompt(time.monotonic())

    def _match_prompt(self, now: float) -> tuple[Optional[str], Optional[bytes]]:
        """Answer the prompt at the end of the tail, if any (lock held)."""
        if (
            self.sent_user_at is not None
            and now - self.sent_user_at <= AUTO_LOGIN_PASSWORD_WINDOW
            and PASSWORD_PROMPT_RE.search(self.tail)
        ):
            self.tail = b""
            self.sent_user_at = None
            return "password", self.password + b"\r"

        if ACTIVATE_PROMPT_RE.search(self.tail):
            if (
                self.last_activate_at is not None
                and now - self.last_activate_at < self.retry_delay
            ):
                return None, None
            self.tail = b""
            self.last_activate_at = now
            return "activate", b"\r"

        if LOGIN_PROMPT_RE.search(self.tail):
            if (
                self.last_attempt_at is not None
                and now - self.last_attempt_at < self.retry_delay
            ):
                return None, None
            self.tail = b""
            self.sent_user_at = now
            self.last_attempt_at = now
            return "user", self.user + b"\r"

        return None, None


def port_for_device(device: str) -> int:
    """Map ttyUSBN to 2000 + N and ttyACMN to 3000 + N."""
    device_name = Path(device).name
    match = re.fullmatch(r"tty(USB|ACM)(\d+)", device_name)
    if match is None:
        raise ValueError(
            "device name must end in ttyUSBN or ttyACMN "
            "(for example /dev/ttyUSB0 or /dev/ttyACM0)"
        )

    port_base = TTYUSB_PORT_BASE if match.group(1) == "USB" else TTYACM_PORT_BASE
    port = port_base + int(match.group(2))
    if port > 65535:
        raise ValueError(f"derived TCP port {port} is outside the valid range")
    return port


def parse_args():
    """Parse and validate CLI arguments."""
    parser = argparse.ArgumentParser(
        description="Share one or more serial ports with multiple Telnet clients.",
        add_help=False,
    )
    parser.add_argument("-?", "--help", action="help", help="Show this help message and exit.")
    parser.add_argument(
        "-t",
        "--tty",
        action="append",
        default=None,
        metavar="DEVICE",
        help=(
            "TTY device path; repeat for multiple bridges. TCP port is "
            "derived from the device name (ttyUSB0 -> 2000; ttyACM0 -> 3000). "
            "Default: /dev/ttyUSB0, /dev/ttyUSB1, /dev/ttyUSB2, and /dev/ttyACM0."
        ),
    )
    parser.add_argument(
        "-B",
        "--baud",
        type=int,
        default=115200,
        help="Serial baud rate (default: 115200).",
    )
    parser.add_argument(
        "-h",
        "--host",
        default="127.0.0.1",
        help="Bind host/IP address (default: 127.0.0.1).",
    )
    parser.add_argument(
        "-c",
        "--chunk-size",
        type=int,
        default=1024,
        help="Read/write chunk size in bytes (default: 1024).",
    )
    parser.add_argument(
        "-q",
        "--serial-write-queue-size",
        type=int,
        default=1024,
        help="Queue depth for client->serial data (default: 1024).",
    )
    parser.add_argument(
        "-d",
        "--serial-reconnect-delay",
        type=float,
        default=1.0,
        help=(
            "Seconds between serial reconnect attempts after disconnect/open "
            "failure (default: 1.0)."
        ),
    )
    unbuffered_group = parser.add_mutually_exclusive_group()
    unbuffered_group.add_argument(
        "-u",
        "--unbuffered-serial",
        dest="unbuffered_serial",
        action="store_true",
        help="Minimize serial buffering/latency (default mode).",
    )
    unbuffered_group.add_argument(
        "-b",
        "--buffered",
        dest="unbuffered_serial",
        action="store_false",
        help="Use buffered serial mode (default: disabled).",
    )
    parser.set_defaults(unbuffered_serial=True)
    parser.add_argument(
        "-n",
        "--no-auto-login",
        dest="auto_login",
        action="store_false",
        help="Disable automatic answering of login/password prompts.",
    )
    parser.add_argument(
        "-U",
        "--login-user",
        default=DEFAULT_LOGIN_USER,
        help=f"Auto-login user name (default: {DEFAULT_LOGIN_USER}).",
    )
    parser.add_argument(
        "-P",
        "--login-password",
        default=DEFAULT_LOGIN_PASSWORD,
        help=f"Auto-login password (default: {DEFAULT_LOGIN_PASSWORD}).",
    )
    parser.add_argument(
        "--login-retry-delay",
        type=float,
        default=2.0,
        help="Minimum seconds between auto-login attempts (default: 2.0).",
    )
    parser.add_argument(
        "--autologin-state",
        default=default_autologin_state_path(),
        metavar="PATH",
        help=(
            "File remembering each tty's auto-login on/off, user and password "
            "between runs; saved settings override -n/-U/-P for that tty. "
            "Empty string disables it (default: %(default)s)."
        ),
    )
    add_control_socket_argument(
        parser,
        "Unix socket for runtime status/control (used by ser-tel-connect); "
        "empty string disables it",
    )
    parser.add_argument(
        "-l",
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR"],
        default="INFO",
        help="Log verbosity (default: INFO).",
    )
    args = parser.parse_args()

    if args.chunk_size <= 0:
        parser.error("--chunk-size must be > 0")
    if args.baud <= 0:
        parser.error("--baud must be > 0")
    if args.serial_write_queue_size <= 0:
        parser.error("--serial-write-queue-size must be > 0")
    if args.serial_reconnect_delay <= 0:
        parser.error("--serial-reconnect-delay must be > 0")
    if args.login_retry_delay <= 0:
        parser.error("--login-retry-delay must be > 0")

    devices = args.tty or DEFAULT_TTY_DEVICES
    try:
        args.bridges = tuple(
            BridgeConfig(device=device, baud=args.baud, port=port_for_device(device))
            for device in devices
        )
    except ValueError as exc:
        parser.error(str(exc))

    if len({bridge.device for bridge in args.bridges}) != len(args.bridges):
        parser.error("each --tty device must be specified only once")
    if len({bridge.port for bridge in args.bridges}) != len(args.bridges):
        parser.error("each --tty device must map to a unique TCP port")

    return args


def format_peer(peername):
    """Format a peer address tuple as `host:port` when possible."""
    if isinstance(peername, tuple) and len(peername) >= 2:
        return f"{peername[0]}:{peername[1]}"
    return str(peername)


class SerialTelnetRepeater:
    """Bridge one serial port to many concurrent Telnet clients."""

    def __init__(self, args, bridge: BridgeConfig, store: Optional[AutoLoginStore] = None,
                 saved: Optional[dict] = None):
        self.args = args
        self.bridge = bridge
        self.stop_event = threading.Event()
        self.serial_write_queue = queue.Queue(maxsize=args.serial_write_queue_size)
        self.clients = set()

        self.loop: Optional[asyncio.AbstractEventLoop] = None
        self.server = None
        self.serial_state = SerialConnectionState(serial_lock=threading.Lock())
        # Remembered settings for this tty win over the command-line defaults.
        saved = saved or {}
        self.auto_login = AutoLogin(
            saved.get("user", args.login_user),
            saved.get("password", args.login_password),
            args.login_retry_delay,
            enabled=saved.get("enabled", args.auto_login),
        )
        if saved:
            logging.info(
                "%s: auto-login restored (%s, user %s)",
                bridge.device,
                "on" if saved["enabled"] else "off",
                saved["user"],
            )
        self.store = store
        # Called on the event loop whenever status() may have changed.
        self.on_status_change: Optional[Callable[[], None]] = None

    def status(self) -> dict:
        """Return a JSON-serialisable snapshot of this bridge (event loop only)."""
        with self.serial_state.serial_lock:
            ser = self.serial_state.ser
            serial_up = ser is not None and ser.is_open
        return {
            "device": self.bridge.device,
            "port": self.bridge.port,
            "serial_up": serial_up,
            "clients": len(self.clients),
            "autologin": self.auto_login.snapshot(),
        }

    def _status_changed(self):
        """Schedule the status-change callback on the event loop (any thread)."""
        if self.loop is None or self.on_status_change is None:
            return
        try:
            self.loop.call_soon_threadsafe(self.on_status_change)
        except RuntimeError:
            # Event loop may already be shutting down.
            pass

    def set_auto_login_enabled(self, enabled: bool):
        """Enable/disable auto-login; answers a prompt already on screen."""
        self.auto_login.set_enabled(enabled)
        logging.info(
            "%s: auto-login %s", self.bridge.device, "enabled" if enabled else "disabled"
        )
        self._remember_auto_login()
        self._status_changed()
        self._handle_auto_login(b"")

    def set_auto_login_credentials(self, user: Optional[str], password: Optional[str]):
        """Change auto-login credentials; answers a prompt already on screen."""
        self.auto_login.set_credentials(user, password)
        logging.info(
            "%s: auto-login credentials changed (user %s)",
            self.bridge.device,
            self.auto_login.user_name,
        )
        self._remember_auto_login()
        self._status_changed()
        self._handle_auto_login(b"")

    def _remember_auto_login(self):
        """Save this tty's auto-login settings for the next run."""
        if self.store is not None:
            self.store.save(self.bridge.device, self.auto_login.snapshot())

    async def run(self):
        """Start workers and serve Telnet clients until stop is requested."""
        self.loop = asyncio.get_running_loop()
        self.start_serial_workers()
        try:
            self.server = await telnetlib3.create_server(
                host=self.args.host,
                port=self.bridge.port,
                shell=self.shell,
                encoding=False,
                line_mode=False,
                timeout=False,
            )
            logging.info(
                "%s: listening on %s:%d",
                self.bridge.device,
                self.args.host,
                self.bridge.port,
            )
            while not self.stop_event.is_set():
                await asyncio.sleep(0.2)
        finally:
            await self.shutdown()

    async def shutdown(self):
        """Stop server, disconnect clients, and terminate serial workers."""
        self.stop_event.set()

        if self.server is not None:
            self.server.close()
            await self.server.wait_closed()

        for writer in list(self.clients):
            self._safe_writer_close(writer)
        self.clients.clear()

        self.stop_serial_workers()

    def request_stop(self):
        """Signal all loops/workers to stop and close the listening server."""
        self.stop_event.set()
        if self.loop is not None:
            self.loop.call_soon_threadsafe(self._close_server)

    def _close_server(self):
        """Close the telnet server socket if it exists."""
        if self.server is not None:
            self.server.close()

    def _open_serial(self):
        """Open and return a configured serial handle."""
        return serial.Serial(
            self.bridge.device,
            self.bridge.baud,
            timeout=0.0 if self.args.unbuffered_serial else 1.0,
            write_timeout=1.0,
        )

    def _close_serial_handle(self, ser):
        """Best-effort close for a serial handle."""
        try:
            ser.cancel_read()
        except (AttributeError, OSError, serial.SerialException):
            pass
        try:
            ser.cancel_write()
        except (AttributeError, OSError, serial.SerialException):
            pass
        try:
            ser.close()
        except (OSError, serial.SerialException):
            pass

    def _disconnect_serial(self, reason=None):
        """Detach current serial handle and optionally notify on loss."""
        with self.serial_state.serial_lock:
            ser = self.serial_state.ser
            self.serial_state.ser = None

        if ser is None:
            return

        if reason:
            self.serial_state.serial_was_lost = True
            self.serial_state.outage_logged = True
            logging.warning(
                "%s: serial disconnected (%s). Reconnecting every %.1fs...",
                self.bridge.device,
                reason,
                self.args.serial_reconnect_delay,
            )
            self._notify_clients(SERIAL_LOST_NOTICE)

        self._close_serial_handle(ser)
        self._status_changed()

    def _get_or_reconnect_serial(self):
        """Return an open serial handle, reconnecting until available/stop."""
        while not self.stop_event.is_set():
            with self.serial_state.serial_lock:
                current = self.serial_state.ser
                if current is not None and current.is_open:
                    return current

            try:
                opened = self._open_serial()
            except (serial.SerialException, OSError, ValueError) as exc:
                if self.serial_state.outage_logged:
                    logging.debug("%s: serial still unavailable (%s)", self.bridge.device, exc)
                else:
                    self.serial_state.outage_logged = True
                    logging.warning(
                        "%s: serial unavailable (%s). Retrying every %.1fs; "
                        "repeats are logged at DEBUG level.",
                        self.bridge.device,
                        exc,
                        self.args.serial_reconnect_delay,
                    )
                time.sleep(self.args.serial_reconnect_delay)
                continue

            with self.serial_state.serial_lock:
                if self.serial_state.ser is None:
                    self.serial_state.ser = opened
                    self.serial_state.outage_logged = False
                    logging.info(
                        "Serial connected: %s @ %d (%s mode)",
                        self.bridge.device,
                        self.bridge.baud,
                        "unbuffered" if self.args.unbuffered_serial else "buffered",
                    )
                    self.auto_login.reset()
                    if self.serial_state.serial_was_lost:
                        self.serial_state.serial_was_lost = False
                        self._notify_clients(SERIAL_RECONNECTED_NOTICE)
                    self._status_changed()
                    return opened

            self._close_serial_handle(opened)

        return None

    def start_serial_workers(self):
        """Start serial RX and TX worker threads."""
        self.serial_state.read_thread = threading.Thread(
            target=self.serial_read_worker, daemon=True
        )
        self.serial_state.write_thread = threading.Thread(
            target=self.serial_write_worker, daemon=True
        )
        self.serial_state.read_thread.start()
        self.serial_state.write_thread.start()

    def stop_serial_workers(self):
        """Stop serial workers and wait briefly for thread exit."""
        self.stop_event.set()

        try:
            self.serial_write_queue.put_nowait(None)
        except queue.Full:
            pass

        self._disconnect_serial()

        if self.serial_state.read_thread is not None:
            self.serial_state.read_thread.join(timeout=2.0)
        if self.serial_state.write_thread is not None:
            self.serial_state.write_thread.join(timeout=2.0)

    def serial_read_worker(self):
        """Read from serial and broadcast payload to all connected clients."""
        while not self.stop_event.is_set():
            ser = self._get_or_reconnect_serial()
            if ser is None:
                return

            try:
                if self.args.unbuffered_serial:
                    first = ser.read(1)
                    if not first:
                        time.sleep(0.001)
                        continue
                    waiting = ser.in_waiting
                    data = first + (ser.read(waiting) if waiting else b"")
                else:
                    data = ser.read(self.args.chunk_size)
            except (serial.SerialException, OSError) as exc:
                self._disconnect_serial(reason=f"read error: {exc}")
                time.sleep(self.args.serial_reconnect_delay)
                continue

            if data and self.loop is not None:
                self.loop.call_soon_threadsafe(self.broadcast_to_clients, data)

            if data:
                self._handle_auto_login(data)

    def _handle_auto_login(self, data):
        """Answer login/password prompts seen in serial RX (any thread)."""
        step, reply = self.auto_login.feed(data)
        if reply is None:
            return
        try:
            self.serial_write_queue.put_nowait(reply)
        except queue.Full:
            logging.warning("%s: auto-login: write queue full", self.bridge.device)
            return
        if step == "activate":
            logging.info("%s: auto-login: sent Enter to activate console", self.bridge.device)
        elif step == "user":
            logging.info(
                "%s: auto-login: sent user %s",
                self.bridge.device,
                self.auto_login.user_name,
            )
        else:
            logging.info("%s: auto-login: sent password", self.bridge.device)

    def serial_write_worker(self):
        """Write client payloads to serial, reconnecting on serial failures."""
        while not self.stop_event.is_set():
            try:
                data = self.serial_write_queue.get(timeout=0.25)
            except queue.Empty:
                continue

            if data is None:
                return

            while not self.stop_event.is_set():
                ser = self._get_or_reconnect_serial()
                if ser is None:
                    return

                try:
                    ser.write(data)
                    if self.args.unbuffered_serial:
                        ser.flush()
                    break
                except serial.SerialTimeoutException:
                    logging.warning("Serial write timeout; dropping payload")
                    break
                except (serial.SerialException, OSError) as exc:
                    self._disconnect_serial(reason=f"write error: {exc}")
                    time.sleep(self.args.serial_reconnect_delay)

    def broadcast_to_clients(self, data):
        """Send bytes to every connected client and drop dead connections."""
        dead_clients = []
        for writer in list(self.clients):
            if writer.is_closing():
                dead_clients.append(writer)
                continue
            try:
                writer.write(data)
            except (ConnectionError, OSError, RuntimeError):
                dead_clients.append(writer)

        for writer in dead_clients:
            self.clients.discard(writer)
            self._safe_writer_close(writer)

    def _notify_clients(self, message):
        """Schedule a lightweight in-band status message to all clients."""
        if self.loop is None:
            return
        try:
            self.loop.call_soon_threadsafe(self.broadcast_to_clients, message)
        except RuntimeError:
            # Event loop may already be shutting down.
            pass

    def _safe_writer_close(self, writer):
        """Best-effort close for a Telnet writer."""
        try:
            writer.close()
        except (ConnectionError, OSError, RuntimeError):
            pass

    async def _safe_writer_close_wait(self, writer):
        """Best-effort close + wait-closed for a Telnet writer."""
        try:
            writer.close()
            await writer.wait_closed()
        except (ConnectionError, OSError, RuntimeError):
            pass

    async def shell(self, reader, writer):
        """Handle one Telnet client session."""
        peer = writer.get_extra_info("peername")
        self.clients.add(writer)
        logging.info("%s: client connected: %s", self.bridge.device, format_peer(peer))
        self._status_changed()

        with self.serial_state.serial_lock:
            serial_up = (
                self.serial_state.ser is not None and self.serial_state.ser.is_open
            )
        if not serial_up:
            writer.write(SERIAL_LOST_NOTICE)
            try:
                await writer.drain()
            except (ConnectionError, OSError, RuntimeError):
                pass

        try:
            while not self.stop_event.is_set() and not writer.is_closing():
                data = await reader.read(self.args.chunk_size)
                if not data:
                    break
                if isinstance(data, str):
                    data = data.encode("utf-8", errors="replace")

                try:
                    self.serial_write_queue.put_nowait(data)
                except queue.Full:
                    logging.warning(
                        "%s: serial write queue full; disconnecting %s",
                        self.bridge.device,
                        format_peer(peer),
                    )
                    break
        finally:
            self.clients.discard(writer)
            await self._safe_writer_close_wait(writer)
            logging.info("%s: client disconnected: %s", self.bridge.device, format_peer(peer))
            self._status_changed()


class ControlServer:
    """JSON-lines control interface for all bridges on a Unix socket.

    Requests (one JSON object per line):
      {"cmd": "status"}
      {"cmd": "subscribe"}       -> status now and after every change
      {"cmd": "autologin", "port": 2000, "enabled": true | false | "toggle"}
      {"cmd": "credentials", "port": 2000, "user": "...", "password": "..."}
    Replies are {"bridges": [...]} or {"error": "..."}.
    """

    def __init__(self, path: str, repeaters):
        self.path = Path(path)
        self.repeaters = {repeater.bridge.port: repeater for repeater in repeaters}
        self.server = None
        self.connections = set()
        self.subscribers = set()
        self.broadcast_pending = False
        for repeater in repeaters:
            repeater.on_status_change = self.status_changed

    def status(self) -> dict:
        """Status of every bridge, in configuration order."""
        return {"bridges": [repeater.status() for repeater in self.repeaters.values()]}

    async def start(self):
        """Bind the socket; raises OSError if it is unusable or in use."""
        if self.path.exists() or self.path.is_symlink():
            if not self.path.is_socket():
                raise OSError(f"{self.path} exists and is not a socket")
            if await self._socket_in_use():
                raise OSError(f"{self.path} is in use by another ser-tel")
            self.path.unlink()

        old_umask = os.umask(0o177)
        try:
            self.server = await asyncio.start_unix_server(
                self._handle_connection, path=str(self.path), limit=CONTROL_LINE_LIMIT
            )
        finally:
            os.umask(old_umask)
        os.chmod(self.path, 0o600)
        logging.info("control socket: %s", self.path)

    async def _socket_in_use(self) -> bool:
        """Return True if something accepts connections on the socket path."""
        try:
            _, writer = await asyncio.open_unix_connection(str(self.path))
        except OSError:
            return False
        writer.close()
        return True

    async def close(self):
        """Stop accepting, drop all control clients, and remove the socket."""
        if self.server is None:
            return
        self.server.close()
        for writer in list(self.connections):
            writer.close()
        await self.server.wait_closed()
        self.server = None
        try:
            self.path.unlink()
        except OSError:
            pass

    def status_changed(self):
        """Coalesce change notifications into one broadcast per loop turn."""
        if self.broadcast_pending or not self.subscribers:
            return
        self.broadcast_pending = True
        asyncio.get_running_loop().call_soon(self._broadcast_status)

    def _broadcast_status(self):
        """Send the current status to every subscriber; drop stuck ones."""
        self.broadcast_pending = False
        line = self._encode(self.status())
        for writer in list(self.subscribers):
            transport = writer.transport
            if writer.is_closing() or (
                transport.get_write_buffer_size() > CONTROL_SUBSCRIBER_MAX_BUFFER
            ):
                self.subscribers.discard(writer)
                writer.close()
                continue
            writer.write(line)

    @staticmethod
    def _encode(message: dict) -> bytes:
        """Encode one reply line."""
        return json.dumps(message).encode("utf-8") + b"\n"

    async def _handle_connection(self, reader, writer):
        """Serve one control client until it disconnects."""
        self.connections.add(writer)
        try:
            async for line in read_lines(reader):
                reply = self.handle_request(line, writer)
                writer.write(self._encode(reply))
                await writer.drain()
        except (ConnectionError, OSError, ValueError):
            # ValueError: line longer than CONTROL_LINE_LIMIT.
            pass
        finally:
            self.connections.discard(writer)
            self.subscribers.discard(writer)
            writer.close()

    def handle_request(self, line: bytes, writer=None) -> dict:
        """Parse and execute one request line; return the reply."""
        try:
            request = json.loads(line)
        except ValueError:
            return {"error": "invalid JSON"}
        if not isinstance(request, dict):
            return {"error": "request must be a JSON object"}
        return self._dispatch(request, writer)

    def _dispatch(self, request: dict, writer) -> dict:
        """Execute one parsed request; return the reply."""
        cmd = request.get("cmd")
        if cmd == "status":
            return self.status()
        if cmd == "subscribe":
            if writer is not None:
                self.subscribers.add(writer)
            return self.status()
        if cmd not in ("autologin", "credentials"):
            return {"error": f"unknown command: {cmd!r}"}

        repeater = self.repeaters.get(request.get("port"))
        if repeater is None:
            return {"error": f"unknown port: {request.get('port')!r}"}
        if cmd == "autologin":
            error = self._set_autologin(repeater, request.get("enabled"))
        else:
            error = self._set_credentials(repeater, request)
        return {"error": error} if error else self.status()

    @staticmethod
    def _set_autologin(repeater, enabled) -> Optional[str]:
        """Apply an "autologin" request; return an error message or None."""
        if enabled == "toggle":
            enabled = not repeater.auto_login.snapshot()["enabled"]
        if not isinstance(enabled, bool):
            return 'enabled must be true, false or "toggle"'
        repeater.set_auto_login_enabled(enabled)
        return None

    @staticmethod
    def _set_credentials(repeater, request: dict) -> Optional[str]:
        """Apply a "credentials" request; return an error message or None."""
        user = request.get("user")
        password = request.get("password")
        if user is None and password is None:
            return "give user and/or password"
        if user is not None and (not isinstance(user, str) or not user):
            return "user must be a non-empty string"
        if password is not None and not isinstance(password, str):
            return "password must be a string"
        repeater.set_auto_login_credentials(user, password)
        return None


async def run_bridges(repeaters, control_socket: str = ""):
    """Run all configured bridges until one stops or startup fails."""
    control = None
    if control_socket:
        control = ControlServer(control_socket, repeaters)
        try:
            await control.start()
        except OSError as exc:
            logging.warning("control socket disabled: %s", exc)
            control = None
    try:
        await asyncio.gather(*(repeater.run() for repeater in repeaters))
    finally:
        if control is not None:
            await control.close()


def main():
    """Program entrypoint."""
    args = parse_args()
    logging.basicConfig(
        level=getattr(logging, args.log_level),
        format="%(asctime)s %(levelname)s %(message)s",
    )

    store = AutoLoginStore(args.autologin_state) if args.autologin_state else None
    saved = store.load() if store is not None else {}
    repeaters = [
        SerialTelnetRepeater(args, bridge, store, saved.get(bridge.device))
        for bridge in args.bridges
    ]

    def handle_signal(_signum, _frame):
        """Signal callback: request a clean asynchronous shutdown."""
        for repeater in repeaters:
            repeater.request_stop()

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)

    try:
        asyncio.run(run_bridges(repeaters, args.control_socket))
    except KeyboardInterrupt:
        pass
    except serial.SerialException as exc:
        logging.error("Failed to open/configure serial port: %s", exc)
    except OSError as exc:
        logging.error("Socket error: %s", exc)


if __name__ == "__main__":
    main()
