# ser-tel

Lightweight serial-to-multi-client Telnet bridge in Python, with an
interactive client for daily console work. The Python package is named
`ser-split`.

- **`ser-tel`** (server) opens one or more serial ports and shares each one with
  any number of Telnet clients: client input goes to serial TX, serial RX is
  broadcast to every client.
- **`ser-tel-connect`** (client) replaces `telnet`. It connects to one bridge,
  shows a status line with every tty, and switches tty or changes auto-login
  with `Ctrl-]` hotkeys.

It uses `pyserial` for serial I/O and `telnetlib3` for the Telnet protocol.

## Features

Server:

- Multi-serial: repeat `--tty` to run an independent bridge per device
- Predictable TCP ports: `ttyUSBN` uses `2000 + N`, `ttyACMN` uses `3000 + N`
- Multiple clients can watch and type into the same serial session at once
- Low-latency serial mode by default; bounded queue for client -> serial backpressure
- Automatic serial reconnect when a device disappears and comes back. A missing device is reported once per outage; retries are logged only with `--log-level DEBUG`
- In-band notices for Telnet clients: `[serial] lost` and `[serial] reconnected`
- Auto-login: presses Enter on "Please press Enter to activate this console.", then answers `login:` / `Password:` (default `root` / `admin01`)
- Control socket: query status and turn auto-login on/off or change its credentials per tty while running
- Each tty's auto-login on/off, user and password are remembered between runs
- Safe default bind (`127.0.0.1`); graceful shutdown on `Ctrl+C` / `SIGTERM`

Client:

- Status line with every tty, its serial state, and the current tty's auto-login settings
- Switch tty in place, toggle auto-login, and pick, type or delete saved passwords with `Ctrl-]` hotkeys
- Reconnects by itself when `ser-tel` restarts; works as a plain Telnet client without the control socket

## Why It's Useful

- Team debugging: one person types commands while others watch live output.
- Fast automation: scripts, Python or test harnesses use a stable TCP port instead of the serial device.
- Tool interoperability: works with standard clients (`telnet`, terminal apps, custom TCP clients).

## Requirements

- Python `>= 3.12`
- `pyserial>=3.5`, `telnetlib3>=4.0.2`
- Linux (or another POSIX system) for the client and the control socket

## Quick Start (uv)

This project is managed with `uv`:

```bash
uv sync
uv run ser-tel --tty /dev/ttyUSB0      # terminal 1: start the bridge
uv run ser-tel-connect t0              # terminal 2: connect (ttyUSB0 -> port 2000)
```

Without `--tty`, `ser-tel` starts bridges for `/dev/ttyUSB0`, `/dev/ttyUSB1`,
`/dev/ttyUSB2` and `/dev/ttyACM0` on `127.0.0.1:2000`, `2001`, `2002` and
`3000`. Missing devices stay in the reconnect loop until they appear.

Any Telnet client works too:

```bash
telnet 127.0.0.1 2000
```

## Install

### As global commands (uv)

```bash
uv tool install -e .
uv tool update-shell
ser-tel --help
ser-tel-connect --help
```

Maintenance:

```bash
uv tool upgrade ser-split
uv tool uninstall ser-split
uv tool install -e . --force   # re-run after moving the checkout or when new commands are added
```

### Without uv

`requirements.txt` holds the runtime dependencies:

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m pip install -e .
ser-tel --tty /dev/ttyUSB0
```

The client also runs straight from a checkout, without installing:

```bash
.venv/bin/python ser_tel_client.py t0
```

## Server (`ser-tel`)

### Multiple serial devices

Repeat `--tty` for every device. Each one is served independently on a port
derived from its device number:

```bash
uv run ser-tel --tty /dev/ttyUSB0 --tty /dev/ttyACM0
```

This serves `/dev/ttyUSB0` on `127.0.0.1:2000` and `/dev/ttyACM0` on
`127.0.0.1:3000`. Only `ttyUSBN` and `ttyACMN` names are accepted, because the
number sets the port: `/dev/ttyUSB42` uses `2042`, `/dev/ttyACM42` uses `3042`.
The baud rate (default `115200`) applies to every device; change it with
`--baud`.

### Common usage

```bash
uv run ser-tel --tty /dev/ttyUSB0 --buffered        # buffered serial mode
uv run ser-tel --tty /dev/ttyUSB0 --host 0.0.0.0    # all interfaces (trusted networks only)
uv run ser-tel --log-level DEBUG                    # include reconnect attempts in the log
```

### CLI options

| Option | Default | Description |
|---|---|---|
| `-t`, `--tty DEVICE` | `ttyUSB0`, `ttyUSB1`, `ttyUSB2`, `ttyACM0` | Serial device; repeat for multiple bridges |
| `-B`, `--baud BAUD` | `115200` | Baud rate, shared by all devices |
| `-h`, `--host HOST` | `127.0.0.1` | Bind address |
| `-c`, `--chunk-size N` | `1024` | Read/write chunk size in bytes |
| `-q`, `--serial-write-queue-size N` | `1024` | Queue depth for client -> serial data |
| `-d`, `--serial-reconnect-delay SECONDS` | `1.0` | Delay between serial reconnect attempts |
| `-u`, `--unbuffered-serial` | on | Low-latency serial mode |
| `-b`, `--buffered` | off | Buffered serial mode (excludes `-u`) |
| `-n`, `--no-auto-login` | auto-login on | Auto-login off, including console activation, for ttys with no saved settings |
| `-U`, `--login-user USER` | `root` | Auto-login user name for ttys with no saved settings |
| `-P`, `--login-password PASSWORD` | `admin01` | Auto-login password for ttys with no saved settings |
| `--login-retry-delay SECONDS` | `2.0` | Minimum time between auto-login attempts |
| `--autologin-state PATH` | `~/.local/state/ser-tel/autologin.json` | Remembered per-tty auto-login settings; `''` disables saving |
| `-s`, `--control-socket PATH` | `$XDG_RUNTIME_DIR/ser-tel.sock` | Control socket; `''` disables it |
| `-l`, `--log-level LEVEL` | `INFO` | `DEBUG`, `INFO`, `WARNING`, or `ERROR` |
| `-?`, `--help` | | Show help and exit |

Note that `-h` sets the host; use `--help` (or `-?`, quoted as `'-?'` in zsh) for help.

### Auto-login

Auto-login is on by default for every bridge and runs even when no client is
connected. It watches the end of the serial output and replies to:

| Serial output ends with | Bridge sends |
|---|---|
| `Please press Enter to activate this console.` | Enter |
| `login:` (for example `device login:`) | User name (default `root`) |
| `Password:` within 10 seconds of sending the user name | Password (default `admin01`) |

Matching is case-insensitive.

```bash
ser-tel --login-user admin --login-password secret   # custom credentials
ser-tel --no-auto-login                              # start with auto-login off
```

Login attempts are spaced at least `--login-retry-delay` seconds apart
(default 2). A `login:` prompt that arrives sooner is left unanswered until the
device sends more output. There is no limit on attempts, so wrong credentials
are retried each time the prompt returns. Console activation uses the same
delay but is timed separately.

Each bridge's auto-login can be turned on/off and given new credentials while
running, from `ser-tel-connect` or the control socket. Turning it on or
changing credentials answers a login prompt that is already on screen right
away.

### Remembered settings

Every change is saved per tty (keyed by device path, for example
`/dev/ttyUSB0`) to `~/.local/state/ser-tel/autologin.json` (`$XDG_STATE_HOME`
is respected; mode `0600`). The next `ser-tel` start restores them and logs
`auto-login restored (on|off, user ...)` for each tty.

- Saved settings win over `-n`, `-U` and `-P`. Those options only apply to ttys that have nothing saved yet.
- To go back to the command-line defaults for a tty, delete its entry from the file (or the whole file) while `ser-tel` is stopped.
- `--autologin-state ''` turns saving and restoring off.
- Several `ser-tel` instances serving different ttys can share the file: each save rewrites only its own tty's entry.

The password is never written to the log. A password passed on the command line
is visible to other local users via the process list.

## Client (`ser-tel-connect`)

```bash
ser-tel-connect t0     # ttyUSB0 -> port 2000
ser-tel-connect tt0    # ttyACM0 -> port 3000
ser-tel-connect 2001   # any port
```

| Option | Default | Description |
|---|---|---|
| `target` | | `tN` (port `2000+N`), `ttN` (port `3000+N`) or a TCP port |
| `--host HOST` | `127.0.0.1` | `ser-tel` host |
| `-s`, `--control-socket PATH` | `$XDG_RUNTIME_DIR/ser-tel.sock` | Control socket of the server |
| `--log-file FILE` | none | Write a debug log (nothing is logged otherwise) |

### Status line

The bottom row shows the status line, with a blank row above it:

```
1:USB0● 2:USB1○ 3:USB2○ 4:ACM0● │ AL:on root/admin01 │ ^] h help
```

- The current tty is shown in reverse video.
- `●` means its serial device is connected and `○` means it is missing.
- `AL` is the auto-login state of the current tty, with its user and password.
- The right part shows help, prompts and short messages.

Device output scrolls above the two reserved rows. It goes to the terminal's
scrollback as usual, and copied text never contains the status line. While the
status line is shown, the client leaves out its `[USB0 :2000]` connect marker
and the server's `[serial] lost` / `[serial] reconnected` notices, because the
status line already shows them. With the status line hidden, both appear as
usual.

### Keys

All commands start with `Ctrl-]`, the same escape key as `telnet`:

| Keys | Action |
|---|---|
| `Ctrl-]` `1`-`9` | Switch this terminal to the Nth tty in the status line |
| `Ctrl-]` `n` / `p` | Next / previous tty |
| `Ctrl-]` `a` | Turn auto-login on/off for the current tty |
| `Ctrl-]` `w` | Auto-login password picker (below) |
| `Ctrl-]` `s` | Hide/show the status line (gives the device the full screen) |
| `Ctrl-]` `r` | Redraw the status line |
| `Ctrl-]` `h` | Show the key help |
| `Ctrl-]` `q` | Quit |
| `Ctrl-]` `Ctrl-]` | Send a literal `Ctrl-]` |

Esc or any other key after `Ctrl-]` cancels.

### Auto-login passwords

`Ctrl-]` `w` opens the picker for the current tty:

```
password: 1:admin01 2:Hunter2  n:new  d:delete  Esc:cancel
```

- A digit sets that password.
- `n` types a new one (masked; Enter sets it, Esc cancels). The new password is also saved.
- `d` then a digit deletes a saved password. The picker stays open.

Saved passwords live in `~/.config/ser-tel/passwords` (`$XDG_CONFIG_HOME` is
respected), one per line, mode `0600`. The list holds up to 9 entries in the
picker and starts with the server's current password. You can also edit the
file; the picker re-reads it each time it opens.

### Notes

- Without the control socket (older server, `-s ''`, or a different socket path), the client works as a plain Telnet client and the status line shows `control n/a`.
- Full-screen programs on the device (`vi`, `top`) may draw over the bottom rows; `Ctrl-]` `r` redraws and `Ctrl-]` `s` hides the status line.
- The status line shows the active password; the server still never logs it.
- The client sets the `SER_TEL` user variable (OSC 1337) to the current device, for WezTerm tab titles and hotkeys. Other terminals ignore it.

### WezTerm hotkeys (optional)

These WezTerm bindings send the `Ctrl-]` sequences, but only in panes running
`ser-tel-connect`. In other panes the key passes through unchanged. Add them to
`~/.wezterm.lua` after `config.keys` is set:

```lua
local function ser_tel_key(key, sequence)
	return {
		key = key,
		mods = "CTRL|ALT",
		action = wezterm.action_callback(function(window, pane)
			local device = pane:get_user_vars().SER_TEL
			if device and #device > 0 then
				window:perform_action(wezterm.action.SendString(sequence), pane)
			else
				window:perform_action(wezterm.action.SendKey({ key = key, mods = "CTRL|ALT" }), pane)
			end
		end),
	}
end

for i = 1, 9 do
	table.insert(config.keys, ser_tel_key(tostring(i), "\x1d" .. i)) -- switch tty
end
table.insert(config.keys, ser_tel_key("a", "\x1da")) -- auto-login on/off
table.insert(config.keys, ser_tel_key("w", "\x1dw")) -- password picker
```

## Control Socket

`ser-tel` listens on a Unix socket for JSON-line requests. It's what
`ser-tel-connect` uses, and it's easy to script. The default path is
`$XDG_RUNTIME_DIR/ser-tel.sock`, or `/tmp/ser-tel-<uid>.sock` without
`XDG_RUNTIME_DIR`. The socket has mode `0600`.

```bash
sock=$XDG_RUNTIME_DIR/ser-tel.sock
echo '{"cmd":"status"}' | socat - UNIX-CONNECT:$sock
echo '{"cmd":"autologin","port":2000,"enabled":"toggle"}' | socat - UNIX-CONNECT:$sock
echo '{"cmd":"credentials","port":2000,"user":"root","password":"secret"}' | socat - UNIX-CONNECT:$sock
```

| Request | Effect |
|---|---|
| `{"cmd":"status"}` | Reply with every bridge: device, port, `serial_up`, client count, auto-login settings |
| `{"cmd":"subscribe"}` | Reply with status now and again after every change |
| `{"cmd":"autologin","port":P,"enabled":true\|false\|"toggle"}` | Turn auto-login on/off for one bridge |
| `{"cmd":"credentials","port":P,"user":U,"password":W}` | Change user and/or password for one bridge |

Replies are `{"bridges":[...]}` or `{"error":"..."}`. Bridges are addressed by
TCP port.

A stale socket file left by a crashed server is replaced at startup. If another
running `ser-tel` already owns the socket, the second one logs a warning and
runs without a control socket. Give it its own path with `-s`.

## Development

```bash
uv sync                                                # includes pytest
uv run pytest -q                                       # all tests
uv run pytest tests/test_client.py::test_scan_output   # one test
uv run --with pylint pylint $(git ls-files '*.py')     # lint, as in CI
```

CI (`.github/workflows/pylint.yml`) runs pylint and pytest on Python 3.12 and 3.13.

To try things without hardware, use a pty pair as a fake device:

```bash
socat -d -d pty,raw,echo=0,link=/tmp/ttyUSB9 pty,raw,echo=0,link=/tmp/devUSB9 &
uv run ser-tel -t /tmp/ttyUSB9 -l DEBUG &
uv run ser-tel-connect t9              # port 2009
printf 'box login: ' > /tmp/devUSB9    # play the device side
```

## Security Notes

- Telnet is unencrypted.
- The default bind is loopback for safety.
- Telnet clients are not authenticated. With auto-login on, anyone who can connect may get a logged-in console; use `--no-auto-login` to stop the bridge from logging in.
- The control socket is accessible only to your user (mode `0600`), but it reveals and changes auto-login passwords.
- Remembered auto-login passwords are stored in plain text in `~/.local/state/ser-tel/autologin.json` (mode `0600`), like the client's saved password list.
- If you bind to a non-loopback host (for example `0.0.0.0`), restrict access with a firewall, VPN or isolated network.

## Troubleshooting

- `Permission denied` on the serial device:
  - Check the device path (`/dev/ttyUSB0`, `/dev/ttyACM0`, etc.)
  - Make sure your user has serial access (often the `dialout` group on Linux)
- No data received:
  - Verify the baud rate and serial settings of the target device
  - If the USB serial adapter was unplugged, plug it back in and wait for the reconnect
  - Test the raw serial line with `picocom`, `screen`, etc.
- `ser-tel-connect` shows `control n/a`:
  - The server is older than the control socket, was started with `-s ''`, or uses a different socket path; pass the same path with `-s`
  - Another `ser-tel` owns the socket (see the server log)
- The status line is overwritten or missing after a full-screen program: press `Ctrl-]` `r`, or hide it with `Ctrl-]` `s` while that program runs
- A tty ignores `-U`/`-P`/`-n`: it has remembered settings; delete its entry in `~/.local/state/ser-tel/autologin.json` while `ser-tel` is stopped
- The installed `ser-tel` fails with `ModuleNotFoundError: No module named 'ser_tel'`: the tool still points at an old checkout path; run `uv tool install -e . --force` in the current checkout
- Telnet connects but the shell is weird:
  - Confirm the serial endpoint is actually a shell/console
  - Try resetting the terminal on the remote side (`stty sane`, `TERM` settings)
