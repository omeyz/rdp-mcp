"""rdp-mcp: lets Claude Code see and drive a Remote Desktop (RDP) session on Linux.

Each session is a real FreeRDP client running inside a Xephyr window on the
desktop. The person at the keyboard watches Claude work in that window, sees
the pointer move, and can use the mouse and keyboard in it at any time.

Sessions live outside this process (a window plus a state file), so every
Claude Code instance on the machine can drive the same session, and a session
stays open after Claude exits.

Hosts are named profiles in ~/.config/rdp-mcp/hosts.toml (see hosts.example.toml).
Passwords never pass through tool arguments or the process list: a profile names
an env var, and the value is read from the environment or the profile's env_file.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import shutil
import signal
import subprocess
import sys
import time
import tomllib
from pathlib import Path

from mcp.server.mcpserver import Image, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from PIL import Image as PILImage
from Xlib import X, display
from Xlib.ext import xtest

HOSTS_FILE = Path(os.environ.get("RDP_MCP_HOSTS", "~/.config/rdp-mcp/hosts.toml")).expanduser()
STATE_DIR = Path(os.environ.get("RDP_MCP_STATE", "~/.local/state/rdp-mcp")).expanduser()
SESSIONS_FILE = STATE_DIR / "sessions.json"
XAUTH_FILE = STATE_DIR / "Xauthority"
FREERDP = shutil.which("xfreerdp3") or shutil.which("xfreerdp") or "xfreerdp"

mcp = MCPServer("rdp")

# ---------------------------------------------------------------- keyboard

KEYSYMS: dict[str, int] = {
    "enter": 0xFF0D, "return": 0xFF0D, "esc": 0xFF1B, "escape": 0xFF1B,
    "tab": 0xFF09, "backspace": 0xFF08, "space": 0x20,
    "delete": 0xFFFF, "del": 0xFFFF, "insert": 0xFF63,
    "home": 0xFF50, "end": 0xFF57,
    "pageup": 0xFF55, "pgup": 0xFF55, "pagedown": 0xFF56, "pgdn": 0xFF56,
    "left": 0xFF51, "up": 0xFF52, "right": 0xFF53, "down": 0xFF54,
    "ctrl": 0xFFE3, "control": 0xFFE3, "rctrl": 0xFFE4,
    "shift": 0xFFE1, "rshift": 0xFFE2,
    "alt": 0xFFE9, "ralt": 0xFFEA, "altgr": 0xFFEA,
    "win": 0xFFEB, "super": 0xFFEB, "cmd": 0xFFEB, "menu": 0xFF67,
    "printscreen": 0xFF61, "prtsc": 0xFF61, "capslock": 0xFFE5,
    "pause": 0xFF13, "scrolllock": 0xFF14, "numlock": 0xFF7F,
}
KEYSYMS.update({f"f{i}": 0xFFBD + i for i in range(1, 13)})
SHIFT = 0xFFE1
BUTTONS = {"left": 1, "middle": 2, "right": 3}

# ---------------------------------------------------------------- profiles


def _load_hosts() -> dict[str, dict]:
    if not HOSTS_FILE.exists():
        return {}
    with HOSTS_FILE.open("rb") as f:
        return tomllib.load(f)


def _read_env_file(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in path.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.removeprefix("export ").partition("=")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        out[key.strip()] = value
    return out


def _password_for(profile: dict) -> str | None:
    name = profile.get("password_env")
    if not name:
        return None
    if name in os.environ:
        return os.environ[name]
    env_file = profile.get("env_file")
    if env_file:
        path = Path(env_file).expanduser()
        if path.exists():
            value = _read_env_file(path).get(name)
            if value is not None:
                return value
    raise ToolError(f"password variable {name} is not set in the environment or the profile's env_file")


def _match_profile(wanted: str, hosts: dict[str, dict]) -> str:
    """Exact name, else case-insensitive, else the one profile whose name contains the text."""
    if wanted in hosts:
        return wanted
    low = wanted.lower()
    exact = [n for n in hosts if n.lower() == low]
    partial = exact or [n for n in hosts if low in n.lower()]
    if len(partial) == 1:
        return partial[0]
    if partial:
        raise ToolError(f"{wanted!r} matches several profiles: {', '.join(partial)}")
    raise ToolError(f"no profile {wanted!r} in {HOSTS_FILE}; known: {', '.join(hosts) or 'none'}")


async def _ask_user(name: str, profile: dict, user: str | None) -> tuple[str | None, str]:
    """Ask the person at the desktop for the password (and the user name if the profile has none).

    What they type goes straight to FreeRDP. It is not stored and is never returned to Claude.
    """
    zenity = shutil.which("zenity")
    if zenity is None:
        raise ToolError(f"profile {name} has no password_env and zenity is not installed to ask for the password")
    who = "\\".join(x for x in (profile.get("domain"), user) if x)
    cmd = [zenity, "--password", "--title", f"RDP sign-in: {name}" + (f" as {who}" if who else "")]
    if not user:
        cmd.append("--username")
    proc = await asyncio.create_subprocess_exec(*cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=180)
    except asyncio.TimeoutError:
        proc.kill()
        raise ToolError("nobody answered the password prompt on the desktop within 3 minutes")
    if proc.returncode != 0:
        raise ToolError("the user cancelled the password prompt")
    answer = out.decode().rstrip("\n")
    if not user:
        user, _, answer = answer.partition("|")
    if not answer:
        raise ToolError("no password was entered")
    return user, answer


# ---------------------------------------------------------------- session state


def _load_sessions() -> dict[str, dict]:
    try:
        return json.loads(SESSIONS_FILE.read_text())
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def _save_sessions(sessions: dict[str, dict]) -> None:
    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    tmp = SESSIONS_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(sessions, indent=2))
    tmp.replace(SESSIONS_FILE)


def _running(pid: int | None) -> bool:
    if not pid:
        return False
    try:
        stat = Path(f"/proc/{pid}/stat").read_text()
    except OSError:
        return False
    return stat.rsplit(")", 1)[1].split()[0] != "Z"


def _stop(pid: int | None) -> None:
    if _running(pid):
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass


def _log_tail(name: str, lines: int = 6) -> str:
    try:
        text = (STATE_DIR / f"{name}.freerdp.log").read_text(errors="replace")
    except OSError:
        return ""
    keep = [ln for ln in text.splitlines() if "ERROR" in ln or "FATAL" in ln] or text.splitlines()
    return "\n".join(ln[-220:] for ln in keep[-lines:])


_DISPLAYS: dict[str, display.Display] = {}
_LAST_POINTER: dict[str, tuple[int, int]] = {}


def _forget(name: str) -> None:
    d = _DISPLAYS.pop(name, None)
    if d is not None:
        try:
            d.close()
        except Exception:
            pass
    _LAST_POINTER.pop(name, None)


def _close_session(name: str) -> None:
    sessions = _load_sessions()
    info = sessions.pop(name, None)
    _forget(name)
    if info:
        _stop(info.get("follow_pid"))
        _stop(info.get("freerdp_pid"))
        _stop(info.get("xephyr_pid"))
        _save_sessions(sessions)


def _open_display(number: int) -> display.Display:
    saved = os.environ.get("XAUTHORITY")
    os.environ["XAUTHORITY"] = str(XAUTH_FILE)
    try:
        return display.Display(f":{number}")
    finally:
        if saved is None:
            os.environ.pop("XAUTHORITY", None)
        else:
            os.environ["XAUTHORITY"] = saved


class Session:
    def __init__(self, name: str, info: dict, d: display.Display):
        self.name = name
        self.info = info
        self.d = d
        self.root = d.screen().root
        # The window holds dev_w x dev_h real pixels. Claude works in width x height,
        # which is that divided by the desktop's HiDPI scale; dev() converts back.
        geo = self.root.get_geometry()
        self.scale = float(info.get("scale", 1)) or 1.0
        self.dev_w, self.dev_h = geo.width, geo.height
        self.width, self.height = int(geo.width / self.scale), int(geo.height / self.scale)

    def dev(self, x: int, y: int) -> tuple[int, int]:
        return min(self.dev_w - 1, round(x * self.scale)), min(self.dev_h - 1, round(y * self.scale))

    def pointer(self) -> tuple[int, int]:
        p = self.root.query_pointer()
        return int(p.root_x / self.scale), int(p.root_y / self.scale)

    def raw(self) -> bytes:
        return self.root.get_image(0, 0, self.dev_w, self.dev_h, X.ZPixmap, 0xFFFFFFFF).data

    def shot(self) -> Image:
        img = PILImage.frombytes("RGB", (self.dev_w, self.dev_h), self.raw(), "raw", "BGRX")
        if (self.width, self.height) != (self.dev_w, self.dev_h):
            img = img.resize((self.width, self.height), PILImage.LANCZOS)
        out = io.BytesIO()
        img.save(out, format="PNG", optimize=True)
        return Image(data=out.getvalue(), format="png")


def _get(session: str | None) -> Session:
    sessions = _load_sessions()
    if session is None:
        if len(sessions) == 1:
            session = next(iter(sessions))
        elif not sessions:
            raise ToolError("no RDP session is open; call rdp_connect first")
        else:
            raise ToolError(f"several sessions are open, name one: {', '.join(sessions)}")
    if session not in sessions:
        close = [n for n in sessions if session.lower() in n.lower()]
        if len(close) != 1:
            raise ToolError(f"no open session named {session!r}; open ones: {', '.join(sessions) or 'none'}")
        session = close[0]
    info = sessions[session]
    if not _running(info.get("xephyr_pid")):
        _close_session(session)
        raise ToolError(f"the window for {session!r} was closed; call rdp_connect to open it again")
    if not _running(info.get("freerdp_pid")):
        tail = _log_tail(session)
        _close_session(session)
        raise ToolError(f"the RDP connection for {session!r} ended (logoff, disconnect or network).\n{tail}")
    d = _DISPLAYS.get(session)
    if d is None:
        d = _DISPLAYS[session] = _open_display(info["display"])
    try:
        return Session(session, info, d)
    except Exception:
        _forget(session)
        d = _DISPLAYS[session] = _open_display(info["display"])
        return Session(session, info, d)


async def _settle(sess: Session, timeout: float = 2.5, first: float = 0.15) -> None:
    """Wait until two looks at the screen 120 ms apart are identical, or the timeout passes."""
    await asyncio.sleep(first)
    end = time.monotonic() + timeout
    prev = sess.raw()
    while time.monotonic() < end:
        await asyncio.sleep(0.12)
        cur = sess.raw()
        if cur == prev:
            return
        prev = cur


async def _after(sess: Session, text: str, note: str = "") -> list:
    await _settle(sess)
    _LAST_POINTER[sess.name] = sess.pointer()
    return [text + note, sess.shot()]


def _takeover_note(sess: Session) -> str:
    """Say so when the pointer is not where this process left it: the person may be driving."""
    last = _LAST_POINTER.get(sess.name)
    now = sess.pointer()
    if last is not None and last != now:
        return f" (the pointer had been moved to {now} since my last action: the user may be using the session)"
    return ""


def _check_xy(sess: Session, x: int, y: int) -> None:
    if not (0 <= x < sess.width and 0 <= y < sess.height):
        raise ToolError(f"({x}, {y}) is outside the {sess.width}x{sess.height} screen")


async def _glide(sess: Session, x: int, y: int) -> None:
    """Move the pointer in visible steps so the person watching can follow it."""
    p = sess.root.query_pointer()
    x0, y0 = p.root_x, p.root_y
    x, y = sess.dev(x, y)
    dist = max(abs(x - x0), abs(y - y0))
    steps = max(1, min(14, int(dist / sess.scale) // 40))
    for i in range(1, steps + 1):
        xtest.fake_input(sess.d, X.MotionNotify, x=x0 + (x - x0) * i // steps, y=y0 + (y - y0) * i // steps)
        sess.d.sync()
        if i < steps:
            await asyncio.sleep(0.012)
    await asyncio.sleep(0.03)


def _button(sess: Session, button: int, pressed: bool) -> None:
    xtest.fake_input(sess.d, X.ButtonPress if pressed else X.ButtonRelease, button)
    sess.d.sync()


def _keycode(sess: Session, keysym: int) -> tuple[int, bool]:
    """keysym -> (keycode, needs_shift) on the nested display's keyboard (US layout)."""
    # lowest keycode first: the main-block key, not the extra 102nd/multimedia keys FreeRDP cannot map
    for keycode, index in sorted(sess.d.keysym_to_keycodes(keysym)):
        if index in (0, 1):
            return keycode, index == 1
    raise ToolError(f"no key for keysym {keysym:#x}")


def _key(sess: Session, keycode: int, pressed: bool) -> None:
    xtest.fake_input(sess.d, X.KeyPress if pressed else X.KeyRelease, keycode)
    sess.d.sync()


def _desktop_scale() -> float:
    """HiDPI scale X programs are drawn at on this desktop (Xft.dpi / 96); 1.0 when unknown."""
    try:
        out = subprocess.run(["xrdb", "-query"], capture_output=True, text=True, timeout=5).stdout
        for line in out.splitlines():
            if line.startswith("Xft.dpi:"):
                return max(1.0, round(float(line.split(":")[1]) / 96 * 4) / 4)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return 1.0


def _clip_read(env: dict) -> str | None:
    try:
        r = subprocess.run(["xclip", "-o", "-selection", "clipboard", "-t", "UTF8_STRING"],
                           env=env, capture_output=True, timeout=1.5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0 or not r.stdout or len(r.stdout) > 1_000_000:
        return None
    return r.stdout.decode("utf-8", "replace")


def _clip_write(env: dict, text: str) -> None:
    try:
        subprocess.run(["xclip", "-i", "-selection", "clipboard"], env=env, input=text.encode(),
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass


def follow(number: int, clipboard: bool = True) -> None:
    """Run beside a session: keep the client window the size of the session window as the
    person resizes it, and copy clipboard text both ways between the desktop and the session."""
    d = _open_display(number)
    root = d.screen().root
    host_env = dict(os.environ)
    nested_env = {**os.environ, "DISPLAY": f":{number}", "XAUTHORITY": str(XAUTH_FILE)}
    clipboard = clipboard and shutil.which("xclip") is not None and bool(os.environ.get("DISPLAY"))
    last, tick = None, 0
    while True:
        geo = root.get_geometry()
        for win in root.query_tree().children:
            attrs = win.get_attributes()
            if attrs.override_redirect or attrs.map_state != X.IsViewable or win.get_wm_transient_for():
                continue  # menus, tooltips and dialogs keep their own size
            w = win.get_geometry()
            if (w.x, w.y, w.width, w.height) != (0, 0, geo.width, geo.height):
                win.configure(x=0, y=0, width=geo.width, height=geo.height)
        d.sync()
        tick += 1
        if clipboard and tick % 3 == 0:
            inside = _clip_read(nested_env)
            if inside is not None and inside != last:
                _clip_write(host_env, inside)
                last = inside
            else:
                outside = _clip_read(host_env)
                if outside is not None and outside != last:
                    _clip_write(nested_env, outside)
                    last = outside
        time.sleep(0.3)


def _free_display() -> int:
    for n in range(90, 140):
        if not Path(f"/tmp/.X11-unix/X{n}").exists() and not Path(f"/tmp/.X{n}-lock").exists():
            return n
    raise ToolError("no free X display number between :90 and :139")


# ---------------------------------------------------------------- tools


@mcp.tool()
def rdp_hosts() -> str:
    """List the saved RDP host profiles and which sessions are open. Never shows passwords."""
    hosts = _load_hosts()
    sessions = _load_sessions()
    lines = [f"profiles file: {HOSTS_FILE}"]
    for name, p in hosts.items():
        who = "\\".join(x for x in (p.get("domain"), p.get("user")) if x) or "(no user)"
        info = sessions.get(name)
        is_open = bool(info) and _running(info.get("xephyr_pid")) and _running(info.get("freerdp_pid"))
        lines.append(f"- {name}: {p.get('host')}:{p.get('port', 3389)} as {who} [{'OPEN' if is_open else 'closed'}]")
    if not hosts:
        lines.append("(no profiles yet)")
    return "\n".join(lines)


@mcp.tool()
async def rdp_connect(profile: str, width: int = 1280, height: int = 800) -> list:
    """Open an RDP session to a saved profile in a window on the user's desktop and return the first screenshot.

    If the session is already open (from this or another Claude), it is reused.
    Screenshot pixels are the coordinates every other tool uses, 1:1.
    The session name for later calls is the profile name.
    """
    hosts = _load_hosts()
    profile = _match_profile(profile, hosts)
    if profile in _load_sessions():
        try:
            sess = _get(profile)
            return await _after(sess, f"already connected to {profile} ({sess.width}x{sess.height})")
        except ToolError:
            pass  # stale entry was cleaned up; open a fresh one

    p = hosts[profile]
    scale = float(p.get("scale", 0)) or _desktop_scale()
    width, height = round(int(p.get("width", width)) * scale), round(int(p.get("height", height)) * scale)
    user, password = p.get("user"), _password_for(p)
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise ToolError("no desktop display found (DISPLAY is not set), so the session window cannot open")

    if password is None and p.get("prompt", True):
        user, password = await _ask_user(profile, p, user)

    STATE_DIR.mkdir(parents=True, exist_ok=True, mode=0o700)
    number = _free_display()
    cookie = subprocess.run(["mcookie"], capture_output=True, text=True, check=True).stdout.strip()
    subprocess.run(["xauth", "-q", "-f", str(XAUTH_FILE), "add", f":{number}", ".", cookie], check=True, capture_output=True)

    xephyr_log = (STATE_DIR / f"{profile}.xephyr.log").open("wb")
    xephyr = subprocess.Popen(
        ["Xephyr", f":{number}", "-screen", f"{width}x{height}", "-title", f"RDP: {profile} (Claude)",
         "-resizeable", "-no-host-grab", "-nolisten", "tcp", "-auth", str(XAUTH_FILE), "-br"],
        env={**os.environ, "DISPLAY": os.environ.get("DISPLAY", ":0")},
        stdin=subprocess.DEVNULL, stdout=xephyr_log, stderr=xephyr_log, start_new_session=True,
    )
    for _ in range(50):
        if Path(f"/tmp/.X11-unix/X{number}").exists() or xephyr.poll() is not None:
            break
        await asyncio.sleep(0.1)
    if xephyr.poll() is not None or not Path(f"/tmp/.X11-unix/X{number}").exists():
        _stop(xephyr.pid)
        raise ToolError(f"the session window (Xephyr) did not start; see {STATE_DIR / (profile + '.xephyr.log')}")

    protocol = str(p.get("protocol", "rdp")).lower()
    client_env = {**os.environ, "DISPLAY": f":{number}", "XAUTHORITY": str(XAUTH_FILE)}
    if protocol == "vnc":
        # remote-viewer scales the remote screen to the window and can sign in to macOS Screen Sharing
        viewer = shutil.which("remote-viewer")
        if viewer is None:
            _stop(xephyr.pid)
            raise ToolError("VNC profiles need remote-viewer (package virt-viewer)")
        lines = ["[virt-viewer]", "type=vnc", f"host={p['host']}", f"port={int(p.get('port', 5900))}"]
        if user:
            lines.append("username=" + user.replace("\\", "\\\\"))
        if password is not None:
            lines.append("password=" + password.replace("\\", "\\\\"))  # key files treat backslash as an escape
        command = [viewer, "--kiosk", "--kiosk-quit=on-disconnect", "-"]
        feed = "\n".join(lines) + "\n"
        client_env.pop("WAYLAND_DISPLAY", None)
        client_env["GDK_BACKEND"] = "x11"
        client_env["GDK_SCALE"] = "1"
    elif protocol == "rdp":
        args = [f"/v:{p['host']}:{int(p.get('port', 3389))}", f"/size:{width}x{height}", f"/cert:{p.get('cert', 'tofu')}",
                "-decorations", "-grab-keyboard", "/log-level:WARN", "/dynamic-resolution"]
        if scale > 1:
            args.append(f"/scale-desktop:{round(scale * 100)}")
        if user:
            args.append(f"/u:{user}")
        if p.get("domain"):
            args.append(f"/d:{p['domain']}")
        if password is not None:
            args.append(f"/p:{password}")
        args += [str(a) for a in p.get("extra_args", [])]
        command = [FREERDP, "/args-from:stdin"]
        feed = "\n".join(args) + "\n"
    else:
        _stop(xephyr.pid)
        raise ToolError(f"profile {profile}: protocol must be rdp or vnc, not {protocol!r}")

    log_path = STATE_DIR / f"{profile}.freerdp.log"
    freerdp_log = log_path.open("wb")
    freerdp = subprocess.Popen(
        command, env=client_env,
        stdin=subprocess.PIPE, stdout=freerdp_log, stderr=freerdp_log, start_new_session=True,
    )
    freerdp.stdin.write(feed.encode())
    freerdp.stdin.close()

    info = {"display": number, "xephyr_pid": xephyr.pid, "freerdp_pid": freerdp.pid,
            "width": width, "height": height, "scale": scale, "protocol": protocol, "started": time.strftime("%Y-%m-%dT%H:%M:%S")}
    d = _open_display(number)
    root = d.screen().root
    deadline = time.monotonic() + int(p.get("timeout", 30))
    connected = False
    while time.monotonic() < deadline:
        if freerdp.poll() is not None or xephyr.poll() is not None:
            break
        if root.query_tree().children:
            connected = True
            break
        await asyncio.sleep(0.2)
    if not connected:
        d.close()
        _stop(freerdp.pid)
        _stop(xephyr.pid)
        raise ToolError(f"could not connect to {profile}.\n{_log_tail(profile)}")

    follower = subprocess.Popen(
        [sys.executable, __file__, "--follow", str(number)] + ([] if p.get("clipboard", True) else ["--no-clipboard"]),
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True,
    )
    info["follow_pid"] = follower.pid
    sessions = _load_sessions()
    sessions[profile] = info
    _save_sessions(sessions)
    _DISPLAYS[profile] = d
    sess = Session(profile, info, d)
    await _settle(sess, timeout=8, first=1.0)
    _LAST_POINTER[profile] = sess.pointer()
    return [f"connected to {profile} ({sess.width}x{sess.height}); the session is in a window on the user's desktop", sess.shot()]


@mcp.tool()
async def rdp_screenshot(session: str | None = None, wait_seconds: float = 0) -> list:
    """Return the current screen. Set wait_seconds to pause first (for slow loads)."""
    sess = _get(session)
    note = _takeover_note(sess)
    if wait_seconds > 0:
        await asyncio.sleep(min(wait_seconds, 60))
    return await _after(sess, f"{sess.name} {sess.width}x{sess.height}, pointer at {sess.pointer()}", note)


@mcp.tool()
async def rdp_click(x: int, y: int, button: str = "left", count: int = 1, session: str | None = None) -> list:
    """Click at (x, y). button: left, right or middle. count=2 for a double click."""
    sess = _get(session)
    _check_xy(sess, x, y)
    if button not in BUTTONS:
        raise ToolError("button must be left, right or middle")
    note = _takeover_note(sess)
    await _glide(sess, x, y)
    for _ in range(max(1, min(count, 3))):
        _button(sess, BUTTONS[button], True)
        await asyncio.sleep(0.03)
        _button(sess, BUTTONS[button], False)
        await asyncio.sleep(0.07)
    return await _after(sess, f"{button} click x{count} at ({x}, {y})", note)


@mcp.tool()
async def rdp_move(x: int, y: int, session: str | None = None) -> list:
    """Move the pointer to (x, y) without clicking (hover)."""
    sess = _get(session)
    _check_xy(sess, x, y)
    note = _takeover_note(sess)
    await _glide(sess, x, y)
    return await _after(sess, f"moved to ({x}, {y})", note)


@mcp.tool()
async def rdp_drag(x1: int, y1: int, x2: int, y2: int, session: str | None = None) -> list:
    """Press the left button at (x1, y1), drag to (x2, y2), release."""
    sess = _get(session)
    _check_xy(sess, x1, y1)
    _check_xy(sess, x2, y2)
    note = _takeover_note(sess)
    await _glide(sess, x1, y1)
    _button(sess, 1, True)
    try:
        await asyncio.sleep(0.08)
        await _glide(sess, x2, y2)
        await asyncio.sleep(0.08)
    finally:
        _button(sess, 1, False)
    return await _after(sess, f"dragged ({x1}, {y1}) -> ({x2}, {y2})", note)


@mcp.tool()
async def rdp_scroll(x: int, y: int, direction: str = "down", clicks: int = 3, session: str | None = None) -> list:
    """Scroll the wheel at (x, y). direction: up or down. clicks: wheel notches."""
    sess = _get(session)
    _check_xy(sess, x, y)
    if direction not in ("up", "down"):
        raise ToolError("direction must be up or down")
    note = _takeover_note(sess)
    await _glide(sess, x, y)
    wheel = 4 if direction == "up" else 5
    for _ in range(max(1, min(clicks, 50))):
        _button(sess, wheel, True)
        _button(sess, wheel, False)
        await asyncio.sleep(0.02)
    return await _after(sess, f"scrolled {direction} {clicks} at ({x}, {y})", note)


@mcp.tool()
async def rdp_type(text: str, session: str | None = None) -> list:
    """Type text into whatever has focus in the session. Newline presses Enter, tab presses Tab.

    Types as a US keyboard, so only characters on a US keyboard are accepted.
    """
    sess = _get(session)
    note = _takeover_note(sess)
    text = text.replace("\r\n", "\n")
    plan: list[tuple[int, bool]] = []
    for ch in text:
        keysym = {"\n": 0xFF0D, "\t": 0xFF09}.get(ch, ord(ch))
        if ch not in "\n\t" and not 0x20 <= ord(ch) <= 0x7E:
            raise ToolError(f"{ch!r} is not on a US keyboard; nothing was typed")
        plan.append(_keycode(sess, keysym))
    shift = _keycode(sess, SHIFT)[0]
    for keycode, shifted in plan:
        if shifted:
            _key(sess, shift, True)
        _key(sess, keycode, True)
        _key(sess, keycode, False)
        if shifted:
            _key(sess, shift, False)
        await asyncio.sleep(0.012)
    return await _after(sess, f"typed {len(text)} characters", note)


@mcp.tool()
async def rdp_key(keys: str, session: str | None = None) -> list:
    """Press a key or a chord in the session. Examples: "enter", "ctrl+c", "alt+f4", "win+r",
    "ctrl+alt+delete", "ctrl+shift+esc". Several presses in a row: "tab tab enter".

    Names: enter esc tab space backspace delete insert home end pageup pagedown
    up down left right f1-f12 ctrl shift alt win menu printscreen capslock, plus
    any single US-keyboard character.
    """
    sess = _get(session)
    note = _takeover_note(sess)
    for chord in keys.split():
        if chord == "+":
            parts = ["+"]
        else:
            parts = [k for k in chord.split("+") if k]
            if chord.endswith("++"):
                parts.append("+")
        codes: list[int] = []
        for name in parts:
            low = name.lower()
            if low in KEYSYMS:
                codes.append(_keycode(sess, KEYSYMS[low])[0])
            elif len(name) == 1 and 0x20 <= ord(name) <= 0x7E:
                codes.append(_keycode(sess, ord(name))[0])
            else:
                raise ToolError(f"unknown key {name!r}")
        try:
            for code in codes:
                _key(sess, code, True)
                await asyncio.sleep(0.02)
        finally:
            for code in reversed(codes):
                _key(sess, code, False)
                await asyncio.sleep(0.02)
        await asyncio.sleep(0.05)
    return await _after(sess, f"pressed {keys}", note)


@mcp.tool()
def rdp_disconnect(session: str | None = None) -> str:
    """Close the RDP connection and its window. On Windows the user stays signed in (a disconnected session); it does not log off."""
    sessions = _load_sessions()
    if session is None:
        if len(sessions) != 1:
            raise ToolError(f"name the session to close; open ones: {', '.join(sessions) or 'none'}")
        session = next(iter(sessions))
    if session not in sessions:
        close = [n for n in sessions if session.lower() in n.lower()]
        if len(close) != 1:
            raise ToolError(f"no open session named {session!r}; open ones: {', '.join(sessions) or 'none'}")
        session = close[0]
    number = sessions[session].get("display")
    _close_session(session)
    subprocess.run(["xauth", "-q", "-f", str(XAUTH_FILE), "remove", f":{number}"], capture_output=True)
    return f"disconnected from {session}"


def main() -> None:
    if len(sys.argv) >= 3 and sys.argv[1] == "--follow":
        try:
            follow(int(sys.argv[2]), clipboard="--no-clipboard" not in sys.argv)
        except Exception:
            return  # the session window is gone
    else:
        mcp.run()


if __name__ == "__main__":
    main()
