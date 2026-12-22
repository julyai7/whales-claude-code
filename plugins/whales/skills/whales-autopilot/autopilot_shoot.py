#!/usr/bin/env python3
"""Screenshot, measure and upload a Whales Autopilot version.

Usage (see the whales-autopilot skill):

    python3 autopilot_shoot.py --url http://localhost:3000 \
        --frames '[{"name": "inbox", "url_or_path": "/inbox"}, {"name": "detail", "url_or_path": "/inbox/1"}]' \
        --viewport 390x844 --lint-js lint.js --conv-js conv.js --walk --out .whales/autopilot/run/v3

    python3 autopilot_shoot.py --url file:///abs/path/w2.html   # a wireframe board: shoots #window

    python3 autopilot_shoot.py --url http://localhost:3000/inbox --press "Archive"   # one panel step

    python3 autopilot_shoot.py --sign-in https://app.example.com/settings   # the designer signs in, once

Prints one JSON object on stdout:

    {"source_ids": [...], "frames": [{"name", "png", "signin_wall"?, "signin_reason"?}],
     "measurements": {"lint", "conv", "walk": {"pressed": [...], "dead": [...]}},
     "panel": {"pressed", "changed", "error"?},          # panel only with --press
     "signin_wall"?: true, "sign_in"?: "<the command that lets the designer sign in>"}

A frame that came back as a sign-in page instead of the screen is marked
``signin_wall`` and is not uploaded (exit 3). ``--sign-in <url>`` opens whales'
own browser profile (``~/.whales/browser-profile``) in a window the designer
can see, waits until they have signed in (or closed the window, or 5 minutes),
and prints ``{"status": "signed_in" | "window_closed" | "timed_out", ...}``.
Later shots of that site use the same profile, so they are signed in. The
profile's cookies stay on this machine: never uploaded, never printed. Delete
that folder to sign whales out of everything.

The measuring mirrors the rethink engine (v9 shoot_v and press.py): the board
is ``#window`` when the page has one, else the whole page; a dead button is
one whose press leaves ``#window`` (or ``body``) unchanged.

Uploads go through the universal-critique skill's ``critique_source.py``
(same ``~/.whales/token`` credential and gateway).

It runs in whales' own environment (``~/.whales/shoot-env``, set up in the
background at install and on update, JUL-1284) and drives the designer's
Chrome, or Playwright's Chromium on a machine without Chrome. When that
environment isn't ready yet, it sets it up first and then shoots; it never
installs anything into the project.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from urllib.parse import urljoin, urlparse
from urllib.request import pathname2url

SHOOT_ENV = os.path.join(os.path.expanduser("~"), ".whales", "shoot-env")
SHOOT_PY = os.path.join(SHOOT_ENV, "Scripts", "python.exe") if os.name == "nt" else os.path.join(SHOOT_ENV, "bin", "python")
UPDATER = os.path.join(os.path.expanduser("~"), ".whales", "scripts", "whales_update.py")
SETUP = "python3 ~/.whales/scripts/whales_update.py --setup-shooter"
REEXEC = "WHALES_SHOOT_IN_ENV"
DEFAULT_VIEWPORT = (1800, 1000)
MAX_WALK = 5
UPLOAD_SECONDS = 120

# Dec 22 (JUL-1310): a page behind sign-in came back as its sign-in wall, because every shot started a browser that
# had never signed in to anything. whales now keeps its own browser profile for that: never the designer's Chrome
# profile, only a folder whales made, readable by this user alone. A shot uses it only for a site the designer signed
# in to through --sign-in, so every other shot still starts from a fresh browser, as before.
PROFILE_DIR = os.path.join(os.path.expanduser("~"), ".whales", "browser-profile")
SIGNED_IN_FILE = "whales_signed_in.json"
# Chrome forgets a cookie set without an expiry ("session" cookie) when it closes, and many sites keep the sign-in in
# one; whales keeps those beside the profile (this user only) and hands them back to the next shot.
SESSION_COOKIES_FILE = "whales_session_cookies.json"
SIGN_IN_SECONDS = 300
SIGN_IN_POLL_MS = 1000
LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1", "0.0.0.0")

# v9 unclip(): a board of frames in one no-wrap row can run past the viewport,
# and an element screenshot then cuts every frame after the first few.
UNCLIP_JS = """() => { let n = 0; for (const e of document.querySelectorAll('#window, #window *')) {
    const cs = getComputedStyle(e); if (cs.display.includes('flex') && cs.flexWrap === 'nowrap' && e.children.length > 1
        && (e.scrollWidth > e.clientWidth + 4 || e.getBoundingClientRect().width > innerWidth + 4)) {
        e.style.width = 'auto'; e.style.maxWidth = '100%'; e.style.flexWrap = 'wrap'; e.style.rowGap = e.style.rowGap || '32px'; n++; } }
    return n; }"""

# v9's walk: the first five distinct visible button labels.
LABELS_JS = """() => { const w = document.querySelector('#window') || document.body; const out = [], seen = new Set();
    for (const el of w.querySelectorAll('button, [role=button]')) { const t = (el.innerText || '').trim().split('\\n')[0];
      if (!t || seen.has(t)) continue; seen.add(t); out.push(t); if (out.length >= %d) break; } return out; }""" % MAX_WALK

SNAPSHOT_JS = "(document.querySelector('#window')||document.body).innerHTML"

# What the sign-in check needs from the page: where it ended up, the text a person sees, and visible password boxes.
SIGNIN_JS = """() => { const seen = e => { const r = e.getBoundingClientRect(), cs = getComputedStyle(e);
      return r.width > 0 && r.height > 0 && cs.visibility !== 'hidden' && cs.display !== 'none'; };
    return {url: location.href, ready: document.readyState,
            text: ((document.body && document.body.innerText) || '').slice(0, 5000),
            passwords: [...document.querySelectorAll('input[type=password]')].filter(seen).length}; }"""

# Dec 22 (JUL-1310): how a sign-in wall is told apart from the screen. Kept conservative: a false "wall" stops a real
# screen from reaching whales, so each rule needs a clear sign-in signal, and a page asked for by a sign-in address
# (the designer's own login screen) is never a wall.
_AUTH_SEGMENTS = r"log-?in|sign-?in|sign_in|auth|authenticate|authorize|oauth2?|sso|saml|session/new|sessions/new"
_AUTH_PATH = re.compile(rf"(?:^|/)(?:{_AUTH_SEGMENTS})(?:/|$|\.)", re.I)
_AUTH_PAGE_PATH = re.compile(rf"(?:^|/)(?:{_AUTH_SEGMENTS}|sign-?up|register|join|forgot[\w-]*|reset[\w-]*)(?:/|$|\.)", re.I)
_AUTH_HOST = re.compile(r"^(?:login|signin|auth|accounts|sso|id|identity)\.", re.I)
# A sentence that asks the visitor to sign in, not a nav link that merely says "Log in".
_ASKS_TO_SIGN_IN = re.compile(
    r"\b(?:please|you (?:must|need to|have to)(?: be)?|need to|must)\s+(?:sign(?:ed)?|log(?:ged)?)[\s-]*in\b"
    r"|\b(?:sign|log)[\s-]*in\s+(?:to|with|required|first)\b"
    r"|\b(?:not|no longer) (?:signed|logged) in\b|\bsession (?:has )?expired\b|\b(?:login|sign[\s-]?in) required\b", re.I)
_SIGN_IN_WORD = re.compile(r"\b(?:sign|log)[\s-]*in\b|\blogin\b|\bsignin\b|\bcontinue with\b", re.I)
SHORT_WALL_CHARS = 600   # a page that is little more than "please sign in"
FORM_WALL_CHARS = 1500   # a sign-in form with a side panel of marketing around it


def fail(message: str, code: int = 1):
    print(json.dumps({"status": "error", "detail": message}))
    sys.exit(code)


def parse_viewport(text: str | None) -> tuple[int, int]:
    if not text:
        return DEFAULT_VIEWPORT
    m = re.fullmatch(r"\s*(\d+)\s*[xX,]\s*(\d+)\s*", text)
    if not m:
        raise ValueError(f"--viewport must be WxH, like 390x844 (got {text!r})")
    return int(m.group(1)), int(m.group(2))


def to_url(target: str, base: str = "") -> str:
    """An http(s)/file URL as is; an existing path as file://; anything else
    joined onto ``base`` (a route like ``/inbox`` on the app URL)."""
    if urlparse(target).scheme in ("http", "https", "file"):
        return target
    path = os.path.expanduser(target)
    if os.path.exists(path):
        return "file://" + pathname2url(os.path.abspath(path))
    if base and urlparse(base).scheme in ("http", "https"):
        return urljoin(base, target)
    return "file://" + pathname2url(os.path.abspath(path))


def parse_frames(raw: str | None, url: str) -> list[dict]:
    """``--frames`` as JSON (or a path to a JSON file): a list of names or of
    ``{name, url_or_path?, selector?}``. Absent: one frame, the board at --url."""
    if not raw:
        return [{"name": "board", "url": to_url(url), "selector": None}]
    if not raw.lstrip().startswith(("[", "{")) and os.path.isfile(os.path.expanduser(raw)):
        with open(os.path.expanduser(raw)) as fh:
            raw = fh.read()
    value = json.loads(raw)
    if isinstance(value, dict):
        value = [value]
    if not isinstance(value, list) or not value:
        raise ValueError("--frames must be a non-empty JSON list")
    frames = []
    for i, item in enumerate(value):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict):
            raise ValueError(f"--frames item {i} must be a name or an object")
        target = item.get("url_or_path") or item.get("url") or item.get("path") or url
        frames.append({"name": str(item.get("name") or f"frame{i + 1}"),
                       "url": to_url(target, to_url(url)), "selector": item.get("selector") or None})
    return frames


def is_auth_url(url: str, pages: bool = False) -> bool:
    """A sign-in address: a login/auth host, or a sign-in path. ``pages`` also counts sign-up and password reset."""
    u = urlparse(url or "")
    if u.scheme not in ("http", "https"):
        return False
    path = (u.path or "/").rstrip("/") or "/"
    return bool(_AUTH_HOST.match(u.hostname or "") or (_AUTH_PAGE_PATH if pages else _AUTH_PATH).search(path))


def signin_wall(requested: str, final: str, text: str, passwords: int) -> str:
    """Why the page at ``final`` (asked for as ``requested``) is a sign-in wall rather than the screen, or "".

    Only web pages count (never a file or a wireframe board), and never a page asked for by a sign-in address."""
    if urlparse(requested or "").scheme not in ("http", "https") or is_auth_url(requested, pages=True):
        return ""
    if is_auth_url(final or requested):
        return "redirected to a sign-in page"
    words = " ".join((text or "").split())
    if passwords and len(words) <= FORM_WALL_CHARS and _SIGN_IN_WORD.search(words):
        return "a sign-in form"
    if len(words) <= SHORT_WALL_CHARS and _ASKS_TO_SIGN_IN.search(words):
        return "a sign-in message and little else"
    return ""


def page_signin_wall(page, requested: str) -> str:
    """``signin_wall`` for the page as it stands; "" when the page can't be read."""
    try:
        seen = page.evaluate(SIGNIN_JS)
    except Exception:  # noqa: BLE001 — a page mid-navigation: no verdict
        return ""
    return signin_wall(requested, seen.get("url") or "", seen.get("text") or "", int(seen.get("passwords") or 0))


def origin(url: str) -> str:
    u = urlparse(url or "")
    return f"{u.scheme}://{u.netloc}".lower() if u.scheme in ("http", "https") and u.netloc else ""


def is_local(url: str) -> bool:
    u = urlparse(url or "")
    return u.scheme == "file" or (u.hostname or "") in LOCAL_HOSTS or (u.hostname or "").endswith(".localhost")


def profile_dir() -> str:
    """whales' own browser profile folder, created when missing: this user's alone (0700), never a link."""
    path = PROFILE_DIR
    if os.path.islink(path):
        raise OSError(f"{path} is a link; whales only uses a browser profile folder it made itself")
    os.makedirs(path, mode=0o700, exist_ok=True)
    if hasattr(os, "getuid") and os.stat(path).st_uid != os.getuid():
        raise OSError(f"{path} belongs to another user")
    os.chmod(path, 0o700)
    return path


def signed_in_origins() -> set[str]:
    """The sites the designer signed in to through --sign-in. Reads only; never creates the profile."""
    try:
        with open(os.path.join(PROFILE_DIR, SIGNED_IN_FILE)) as fh:
            value = json.load(fh)
    except (OSError, ValueError):
        return set()
    return {o for o in value if isinstance(o, str)} if isinstance(value, list) else set()


def remember_sign_in(*urls: str) -> None:
    """Notes the sites (origins only, never a path, query or cookie) so later shots of them use the profile."""
    known = signed_in_origins() | {o for o in map(origin, urls) if o}
    path = os.path.join(profile_dir(), SIGNED_IN_FILE)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(sorted(known), fh)


def sign_in_command(url: str) -> str:
    return f"python3 {json.dumps(os.path.abspath(__file__))} --sign-in {json.dumps(url)}"


def safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9_.-]+", "_", name).strip("_") or "frame"


def read_script(path: str | None) -> str | None:
    """A measuring script: a file, or (Dec 1) the link the instruction gives, scripts.lint_js_url / conv_js_url,
    fetched from whales. Links over https only (plain http just for a local backend)."""
    if not path:
        return None
    if re.match(r"^https?://", path):
        u = urlparse(path)
        if u.scheme != "https" and u.hostname not in ("localhost", "127.0.0.1"):
            fail(f"refusing to fetch a script over plain http: {path}")
        from urllib.request import urlopen
        try:
            with urlopen(path, timeout=30) as resp:
                return resp.read().decode("utf-8")
        except OSError as e:
            fail(f"could not fetch the script at {path}: {e}")
    with open(os.path.expanduser(path)) as fh:
        return fh.read()


def merge_walks(walks: list[dict]) -> dict:
    """One ``{pressed, dead}`` for the version, in frame order, each label once."""
    pressed, dead = [], []
    for w in walks:
        pressed += [x for x in w.get("pressed", []) if x not in pressed]
        dead += [x for x in w.get("dead", []) if x not in dead]
    return {"pressed": pressed, "dead": dead}


def per_frame(results: list[tuple[str, object]]):
    """One frame: its result as the engine's single-page script returns it.
    Several: keyed by frame name, in order."""
    if len(results) == 1:
        return results[0][1]
    return {name: value for name, value in results}


# --- the upload ----------------------------------------------------------------

def upload_helper() -> str:
    here = os.path.dirname(os.path.abspath(__file__))
    for path in (os.path.join(here, "..", "universal-critique", "critique_source.py"),
                 os.path.expanduser("~/.whales/scripts/critique_source.py")):
        if os.path.isfile(path):
            return os.path.abspath(path)
    return ""


def upload(png: str) -> dict:
    """``{"source_id": ...}`` or ``{"error": ...}``, never raises."""
    helper = upload_helper()
    if not helper:
        return {"error": "critique_source.py not found (reinstall the whales plugin)"}
    try:
        done = subprocess.run([sys.executable, helper, "upload", png, "--exact"],
                              capture_output=True, text=True, timeout=UPLOAD_SECONDS)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"error": str(exc)}
    try:
        result = json.loads(done.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        result = {}
    if done.returncode == 0 and result.get("source_id"):
        return {"source_id": result["source_id"]}
    return {"error": result.get("detail") or done.stderr.strip()[-500:] or f"exit {done.returncode}"}


# --- the browser -------------------------------------------------------------

def press(page, label: str, timeout: int = 3000) -> None:
    """Press what a person names, the way a person would (rethink press.py):
    buttons and links by accessible name first, then any text; the first match
    a real click can reach."""
    w = page.locator("#window")
    if not w.count():
        w = page.locator("body")
    words = [x for x in re.split(r"\W+", label) if x]
    rx = re.compile(r"\W*".join(re.escape(x) for x in words), re.I) if words else None
    groups = [w.get_by_role("button", name=label, exact=True), w.get_by_role("button", name=label),
              w.get_by_role("link", name=label), w.get_by_text(label, exact=True), w.get_by_text(label)]
    if rx:
        groups += [w.get_by_role("button", name=rx), w.get_by_role("link", name=rx), w.get_by_text(rx)]
    for loc in groups:
        for i in range(min(loc.count(), 6)):
            el = loc.nth(i)
            try:
                el.click(trial=True, timeout=600)
            except Exception:  # noqa: BLE001 — hidden, covered or disabled: try the next
                continue
            el.click(timeout=timeout)
            return
    raise RuntimeError(f"nothing a person could press is named {label!r}")


def load(page, url: str, settle_ms: int = 1200) -> None:
    page.goto(url)
    page.wait_for_timeout(settle_ms)
    try:
        if page.evaluate(UNCLIP_JS):
            page.wait_for_timeout(300)
    except Exception:  # noqa: BLE001
        pass


def shot(page, selector: str | None, png: str) -> None:
    loc = page.locator(selector or "#window")
    if loc.count():
        loc.first.screenshot(path=png)
    elif selector:
        raise RuntimeError(f"no element matches {selector!r}")
    else:
        page.screenshot(path=png, full_page=True)


def walk(page, url: str) -> dict:
    """v9's dead-button walk: reload, press each label, compare the board."""
    labels = page.evaluate(LABELS_JS)
    dead = []
    clock = getattr(page, "clock", None)
    try:
        clock.install()
    except Exception:  # noqa: BLE001 — older Playwright: plain waits instead
        clock = None
    for label in labels:
        page.goto(url)
        page.wait_for_timeout(600)
        if clock:
            try:
                clock.pause_at(int(time.time() * 1000) + 1000)
            except Exception:  # noqa: BLE001
                clock = None
        before = page.evaluate(SNAPSHOT_JS)
        try:
            press(page, label)
            if clock:
                clock.run_for(700)
            page.wait_for_timeout(300 if clock else 1000)
            if page.evaluate(SNAPSHOT_JS) == before:
                dead.append(label)
        except Exception:  # noqa: BLE001 — a press that fails is a dead action
            dead.append(label)
    return {"pressed": labels, "dead": dead}


def _in_whales_env() -> bool:
    return os.path.realpath(sys.prefix) == os.path.realpath(SHOOT_ENV)


def use_whales_env(argv: list[str]) -> None:
    """Re-runs this program under whales' screenshot environment, setting it up first when it isn't ready (the
    setup started at install may still be going: this waits for it). Never returns when it re-runs."""
    if _in_whales_env() or os.environ.get(REEXEC):
        return
    if not os.path.isfile(os.path.join(SHOOT_ENV, "whales_ready.json")):
        if not os.path.isfile(UPDATER):
            fail(f"whales' screenshot tool isn't installed. Reinstall whales, or run: {SETUP}", 2)
        print("Setting up whales' screenshot tool (once, a minute or two)...", file=sys.stderr, flush=True)
        done = subprocess.run([sys.executable, UPDATER, "--setup-shooter"], stdout=sys.stderr, stderr=sys.stderr)
        if done.returncode != 0 or not os.path.isfile(SHOOT_PY):
            fail(f"whales' screenshot tool could not be set up (see ~/.whales/shoot-setup.log). Run: {SETUP}", 2)
    os.environ[REEXEC] = "1"
    os.execv(SHOOT_PY, [SHOOT_PY, os.path.abspath(__file__), *argv])


def _first_line(exc: Exception) -> str:
    return str(exc).strip().splitlines()[0][:200] if str(exc).strip() else exc.__class__.__name__


# The designer's Chrome (nothing to download), else Playwright's Chromium.
CHANNELS = ({"channel": "chrome"}, {})


class Browser:
    """What a run shoots with: ``new_page()`` and ``close()``. With ``profile`` (Dec 22, JUL-1310), whales' own
    signed-in profile, one context for every frame; ``profile_error`` says why it could not be opened (another shot
    has it open, say), and the run then starts a fresh browser as before. Without, a fresh page per frame, as before."""

    def __init__(self, pw, viewport: tuple[int, int], profile: str = "", headed: bool = False):
        self.viewport = {"width": viewport[0], "height": viewport[1]}
        self.context = self.browser = None
        self.profile = self.profile_error = ""
        errors = []
        if profile:
            opts: dict = {"headless": not headed}
            if headed:
                # A window the designer signs in through, at its normal size. Without the automation banner and flag:
                # some sign-in pages refuse a browser that announces it is driven by a program.
                opts.update(no_viewport=True, ignore_default_args=["--enable-automation"],
                            args=["--disable-blink-features=AutomationControlled"])
            else:
                opts["viewport"] = self.viewport
            for how in CHANNELS:
                try:
                    self.context = pw.chromium.launch_persistent_context(profile, **how, **opts)
                except Exception as exc:  # noqa: BLE001 — no Chrome here, or the profile is in use
                    errors.append(_first_line(exc))
                    continue
                self.profile = profile
                self._restore_session_cookies()
                return
            self.profile_error = "; ".join(errors)
            if headed:
                fail(f"Could not open whales' browser window ({self.profile_error}). Run: {SETUP}", 2)
        for how in CHANNELS:
            try:
                self.browser = pw.chromium.launch(**how)
                return
            except Exception as exc:  # noqa: BLE001 — no Chrome here, or its Chromium was never downloaded
                errors.append(_first_line(exc))
        fail(f"Could not start a browser ({'; '.join(errors)}). Run: {SETUP}", 2)

    def new_page(self):
        if self.context is not None:
            return self.context.new_page()
        return self.browser.new_page(viewport=self.viewport)

    def close(self) -> None:
        if self.profile:
            self._save_session_cookies()
        (self.context or self.browser).close()

    def _cookie_file(self) -> str:
        return os.path.join(self.profile, SESSION_COOKIES_FILE)

    def _restore_session_cookies(self) -> None:
        try:
            with open(self._cookie_file()) as fh:
                cookies = json.load(fh)
            if isinstance(cookies, list) and cookies:
                self.context.add_cookies(cookies)
        except Exception:  # noqa: BLE001 — none kept yet, or one the browser won't take: shoot without
            pass

    def _save_session_cookies(self) -> None:
        try:
            cookies = [c for c in self.context.cookies() if c.get("expires", -1) in (-1, None)]
            fd = os.open(self._cookie_file(), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as fh:
                json.dump(cookies, fh)
        except Exception:  # noqa: BLE001 — the window is already gone: keep what was saved before
            pass


def launch(pw, viewport: tuple[int, int] = DEFAULT_VIEWPORT, profile: str = "", headed: bool = False) -> Browser:
    return Browser(pw, viewport, profile, headed)


def run(args) -> dict:
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        fail(f"whales' screenshot tool is missing Playwright. Run: {SETUP}", 2)
    viewport = parse_viewport(args.viewport)
    frames = parse_frames(args.frames, args.url)
    lint_js, conv_js = read_script(args.lint_js), read_script(args.conv_js)
    out = os.path.abspath(os.path.expanduser(args.out or tempfile.mkdtemp(prefix="whales-autopilot-")))
    os.makedirs(out, exist_ok=True)
    # The signed-in profile only for a site the designer signed in to; every other shot as before.
    signed_in = signed_in_origins()
    profile = profile_dir() if any(origin(f["url"]) in signed_in for f in frames) else ""

    shots, lint, conv, walks, panel, held_back = [], [], [], [], None, ""
    with sync_playwright() as pw:
        browser = launch(pw, viewport, profile)
        signed_in_now = bool(profile) and not browser.profile_error
        try:
            for i, frame in enumerate(frames):
                page = browser.new_page()
                load(page, frame["url"])
                png = os.path.join(out, f"{i + 1:02d}-{safe_name(frame['name'])}.png")
                wall = "" if args.keep_sign_in_page else page_signin_wall(page, frame["url"])
                if wall:
                    # Kept on disk for the designer to see, never sent to whales as the screen.
                    shot(page, frame["selector"], png)
                    shots.append({"name": frame["name"], "png": png, "signin_wall": True, "signin_reason": wall,
                                  "url": frame["url"]})
                    page.close()
                    continue
                # Dec 22 (JUL-1310): signed in to a live site, a press acts as the designer (it could delete or send
                # something real), so whales presses only on a local app or board.
                presses_ok = not signed_in_now or is_local(frame["url"])
                if not presses_ok and (args.press or args.walk):
                    held_back = "whales doesn't press buttons on a live site you're signed in to"
                if args.press and i == 0 and not presses_ok:
                    panel = {"pressed": args.press[-1], "changed": False, "error": held_back}
                elif args.press and i == 0:
                    # A panel step: earlier presses replay the path, the last is this step's.
                    for n, label in enumerate(args.press):
                        before = page.evaluate(SNAPSHOT_JS)
                        try:
                            press(page, label)
                            page.wait_for_timeout(900)
                            panel = {"pressed": label, "changed": page.evaluate(SNAPSHOT_JS) != before}
                        except Exception as exc:  # noqa: BLE001
                            panel = {"pressed": label, "changed": False, "error": str(exc)[:300]}
                            break
                shot(page, frame["selector"], png)
                shots.append({"name": frame["name"], "png": png})
                for script, into in ((lint_js, lint), (conv_js, conv)):
                    if script:
                        try:
                            into.append((frame["name"], page.evaluate(script)))
                        except Exception as exc:  # noqa: BLE001
                            into.append((frame["name"], {"error": str(exc)[:300]}))
                if args.walk and presses_ok:
                    walks.append(walk(page, frame["url"]))
                page.close()
        finally:
            browser.close()

    measurements: dict = {}
    if lint:
        measurements["lint"] = per_frame(lint)
    if conv:
        measurements["conv"] = per_frame(conv)
    if args.walk:
        measurements["walk"] = merge_walks(walks)
    walls = [s for s in shots if s.get("signin_wall")]
    wall_url = walls[0]["url"] if walls else ""
    for s in walls:
        s.pop("url")
    result = {"source_ids": [], "frames": shots, "measurements": measurements}
    if panel is not None:
        result["panel"] = panel
    if held_back:
        result["presses_held_back"] = held_back
    if walls:
        result["signin_wall"] = True
        result["sign_in"] = sign_in_command(wall_url)
    if browser.profile_error:
        result["profile_error"] = browser.profile_error
    if not args.no_upload:
        errors = []
        for s in shots:
            if s.get("signin_wall"):
                continue
            up = upload(s["png"])
            if up.get("source_id"):
                s["source_id"] = up["source_id"]
                result["source_ids"].append(up["source_id"])
            else:
                errors.append({"frame": s["name"], "error": up.get("error")})
        if errors:
            result["upload_errors"] = errors
    return result


def _page_text_ready(page) -> dict | None:
    try:
        seen = page.evaluate(SIGNIN_JS)
    except Exception:  # noqa: BLE001 — mid-navigation, or the window is gone
        return None
    if seen.get("ready") != "complete" or not (seen.get("text") or "").strip():
        return None
    return seen


def _bare(url: str) -> str:
    """A URL without its query or fragment, which can carry a sign-in code: safe to print."""
    u = urlparse(url or "")
    return f"{u.scheme}://{u.netloc}{u.path}" if u.scheme in ("http", "https") else ""


def sign_in(url: str, timeout_s: int = SIGN_IN_SECONDS, headed: bool = True) -> dict:
    """Dec 22 (JUL-1310): opens whales' own profile at ``url`` in a window the designer can see and waits until they
    have signed in. Done when the page, having shown a sign-in wall, has shown the site without one twice in a row;
    or when they close the window; or after ``timeout_s``. Nothing is uploaded and no cookie is read or printed:
    the profile keeps the sign-in on this machine for later shots."""
    if urlparse(url).scheme not in ("http", "https"):
        raise ValueError(f"--sign-in needs a web address (http or https), got {url!r}")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        fail(f"whales' screenshot tool is missing Playwright. Run: {SETUP}", 2)
    # The check needs a page that isn't itself a sign-in address: given a login link, the site's front page stands in.
    check_as = url if not is_auth_url(url, pages=True) else origin(url) + "/"
    status, last_url, saw_wall, clear = "timed_out", url, False, 0
    with sync_playwright() as pw:
        browser = launch(pw, DEFAULT_VIEWPORT, profile_dir(), headed=headed)
        context = browser.context
        try:
            page = context.pages[0] if context.pages else context.new_page()
            page.goto(url)
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            print("whales opened a browser window: sign in there. It closes by itself once you're in (or close it when you're done).",
                  file=sys.stderr, flush=True)
            deadline = time.time() + timeout_s
            while time.time() < deadline:
                open_pages = [p for p in context.pages if not p.is_closed()]
                if not open_pages:
                    status = "window_closed"
                    break
                if page.is_closed():
                    page = open_pages[-1]
                seen = _page_text_ready(page)
                if seen is not None:
                    last_url = seen.get("url") or last_url
                    wall = signin_wall(check_as, last_url, seen.get("text") or "", int(seen.get("passwords") or 0))
                    saw_wall = saw_wall or bool(wall)
                    clear = clear + 1 if (saw_wall and not wall) else 0
                    if clear >= 2:
                        status = "signed_in"
                        break
                try:
                    page.wait_for_timeout(SIGN_IN_POLL_MS)
                except Exception:  # noqa: BLE001 — the designer closed the page between checks
                    time.sleep(SIGN_IN_POLL_MS / 1000)
            if status == "signed_in":
                page.wait_for_timeout(1000)  # let the site finish storing what it keeps
        finally:
            try:
                browser.close()  # closing writes the sign-in to the profile
            except Exception:  # noqa: BLE001 — already gone with the window
                pass
    remember_sign_in(url, last_url)
    result = {"status": status, "url": _bare(last_url), "profile": PROFILE_DIR}
    if status == "signed_in":
        result["next"] = "Shoot the page again: shots of this site now use the signed-in profile."
    elif status == "window_closed":
        result["next"] = "Shoot the page again; if it still shows sign-in, the designer didn't finish signing in."
    else:
        result["next"] = (f"The designer didn't finish signing in within {timeout_s // 60} minutes. "
                          "Ask them, or have them paste a screenshot instead.")
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--url", help="the app URL, or a file:// URL or path to a wireframe HTML")
    parser.add_argument("--sign-in", metavar="URL",
                        help="open whales' own browser at URL in a visible window and wait for the designer to sign "
                             "in; later shots of that site are signed in")
    parser.add_argument("--frames", help="JSON list (or a file of it): names or {name, url_or_path?, selector?}")
    parser.add_argument("--viewport", help="WxH, e.g. 390x844 (default 1800x1000)")
    parser.add_argument("--lint-js", help="scripts.lint_js_url as given, or a file holding scripts.lint_js")
    parser.add_argument("--conv-js", help="scripts.conv_js_url as given, or a file holding scripts.conv_js")
    parser.add_argument("--walk", action="store_true", help="press up to 5 buttons per frame, report dead ones")
    parser.add_argument("--press", action="append",
                        help="panel step: press this control on the first frame (repeat to replay earlier presses)")
    parser.add_argument("--out", help="directory for the PNGs (default: a new temp dir)")
    parser.add_argument("--no-upload", action="store_true", help="shoot and measure only")
    parser.add_argument("--keep-sign-in-page", action="store_true",
                        help="shoot and upload a sign-in page as the screen (when the sign-in page IS the screen)")
    return parser


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not args.url and not args.sign_in:
        parser.error("one of --url or --sign-in is required")
    try:
        import playwright  # noqa: F401 — already set up in this interpreter (a test, or a designer's own setup)
    except ImportError:
        use_whales_env(list(sys.argv[1:] if argv is None else argv))
    if args.sign_in:
        try:
            result = sign_in(args.sign_in)
        except (ValueError, OSError) as exc:
            fail(str(exc))
        print(json.dumps(result))
        return 1 if result["status"] == "timed_out" else 0
    try:
        result = run(args)
    except (ValueError, OSError) as exc:
        fail(str(exc))
    print(json.dumps(result))
    if result.get("signin_wall"):
        return 3
    return 1 if result.get("upload_errors") else 0


if __name__ == "__main__":
    sys.exit(main())
