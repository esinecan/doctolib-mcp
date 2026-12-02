"""Authenticated session via a dedicated Playwright browser profile.

The problem this solves: the authenticated surface (my_appointments, booking) needs
Eren's real logged-in Doctolib session, but his own Chrome wraps its cookie store in
App-Bound Encryption, so there is no reliable way to lift the cookie out of it offline.

The answer is to not try. Instead this owns a *separate* browser profile — a persistent
Playwright user-data-dir under `.session/<country>/` — that Eren logs into once, loudly,
in a window that pops up. That profile then holds the session (cookie, DataDome device
token, everything) exactly as a browser would, and survives restarts. Re-login is only
needed when Doctolib actually expires the session.

Two ways the rest of the code consumes it, in order of robustness:

- `authed_request()` runs the call *inside* the logged-in browser context. Real TLS
  fingerprint, real cookies, real DataDome device — this is what booking uses, because a
  write path is the wrong place to discover that a cookie replay looks like a bot.
- `cookie_header()` exports the cookie string for httpx replay, for callers that prefer
  the lighter path and can tolerate a DataDome block as a clean failure.

`login()` is interactive by design and always shows a window. What the authenticated helpers
do when they find no session is spawn it: `authed_request` and `AuthedBrowser` catch their
own `NotLoggedIn`, run `doctolib login` as a subprocess, and retry once if it exits 0. See
the auto-login block further down for why it is a subprocess, how to switch it off with
`DOCTOLIB_AUTO_LOGIN=0` for unattended callers, and how it backs off and serialises.

`start_login()` is the same child spawned the other way: non-blocking, for the `initiate_login`
MCP tool. It returns a state in well under a second and the caller polls `status()` for the
outcome. Both paths share one lock and one cooldown map, so a login already in flight is
reported, never duplicated — two windows on one profile dir is not a race the OS would let us
win anyway.

The read path is deliberately excluded. `try_cookie` never prompts and never raises, so a
plain search falls back to the anonymous public view instead of opening a browser.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Optional

from .client import COUNTRY_HOSTS, DoctolibError

SESSION_ROOT = Path(
    os.environ.get("DOCTOLIB_SESSION_DIR")
    or Path(__file__).resolve().parent.parent.parent / ".session"
).expanduser()

# How we know login finished: the account appointments API answers 200 with a data
# envelope only for an authenticated session (it 401/redirects otherwise).
_AUTH_PROBE = "/account/appointments.json"


# The one message the authenticated paths raise with, so the envelope the model sees always
# names both remedies: the tool that opens the window, and the CLI for a human at a terminal.
_NO_SESSION = (
    "no live session. Call `initiate_login` (opens a window on the user's screen) "
    "or run `doctolib login`"
)


class NotLoggedIn(DoctolibError):
    """No live session for this profile.

    Carries the error taxonomy's `auth_expired` kind, plus the remedy as a *branchable field*
    (`detail.login_tool`) rather than prose a model would have to regex out of the message.
    The MCP layer returns `envelope()` instead of letting this raise across the boundary — a
    raised exception becomes framework prose no agent can branch on.
    """

    kind = "auth_expired"

    def envelope(self) -> dict:
        return {
            "error": {
                "kind": self.kind,
                "message": str(self) or _NO_SESSION,
                "detail": {"login_tool": "initiate_login"},
            }
        }


def _profile_dir(country: str) -> Path:
    d = SESSION_ROOT / country
    d.mkdir(parents=True, exist_ok=True)
    return d


def _session_cookies_path(country: str) -> Path:
    return _profile_dir(country) / "session_cookies.json"


def _save_session_cookies(ctx, country: str) -> None:
    """Persist context cookies (including session-only cookies) to a 0600 JSON file."""
    if not hasattr(ctx, "cookies"):
        return
    try:
        cookies = ctx.cookies()
        fd = os.open(
            str(_session_cookies_path(country)),
            os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
            0o600,
        )
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(cookies, fh)
    except Exception:
        pass


def _restore_session_cookies(ctx, country: str) -> None:
    """Restore any missing cookies from session_cookies.json into the context."""
    path = SESSION_ROOT / country / "session_cookies.json"
    if not path.exists() or not hasattr(ctx, "add_cookies"):
        return
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        existing = {
            (c.get("name"), c.get("domain"), c.get("path"))
            for c in (ctx.cookies() if hasattr(ctx, "cookies") else [])
        }
        missing = [
            c for c in saved
            if (c.get("name"), c.get("domain"), c.get("path")) not in existing
        ]
        if missing:
            ctx.add_cookies(missing)
    except Exception:
        pass


def _require_playwright():
    try:
        from playwright.sync_api import sync_playwright  # noqa: F401
        return sync_playwright
    except ImportError as e:
        raise DoctolibError(
            "Playwright is not installed. `pip install playwright && playwright install "
            "chromium` in the doctolib-mcp venv, or install the 'auth' extra."
        ) from e


def _base(country: str) -> str:
    if country not in COUNTRY_HOSTS:
        raise DoctolibError(f"unsupported country {country!r}")
    return COUNTRY_HOSTS[country]


def _is_authed(context, base: str) -> bool:
    """True if the persistent context currently holds a live session."""
    try:
        r = context.request.get(base + _AUTH_PROBE, headers={"Accept": "application/json"})
    except Exception:
        return False
    if not r.ok:
        return False
    try:
        return "data" in r.json()
    except Exception:
        return False


def login(country: str = "de", timeout_s: int = 300) -> dict:
    """Open a visible browser, let the user log in, and persist the session.

    Blocks until the session goes live or `timeout_s` elapses. Meant to be run from the
    CLI (`doctolib login`) — it deliberately shows a real window.
    """
    sync_playwright = _require_playwright()
    base = _base(country)
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(_profile_dir(country)),
            headless=False,
            channel="chromium",
            args=["--disable-blink-features=AutomationControlled"],
            viewport={"width": 1280, "height": 900},
        )
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(base + "/account/appointments", wait_until="domcontentloaded")

        import time
        deadline = time.monotonic() + timeout_s
        authed = False
        while time.monotonic() < deadline:
            if _is_authed(ctx, base):
                authed = True
                _save_session_cookies(ctx, country)
                break
            time.sleep(2)
        ctx.close()

    if not authed:
        raise NotLoggedIn(
            f"login not detected within {timeout_s}s. Re-run `doctolib login` and complete "
            "sign-in (including any 2FA) in the window."
        )
    return {"logged_in": True, "country": country, "profile": str(_profile_dir(country))}


def _probe(country: str) -> bool:
    """The observable auth signal: open the stored profile headless and ask the API.

    Single source of truth for "is this session live". `status`, the login reaper and
    `start_login` all read *this*, so no caller ever classifies a login off an exit code or
    off the clock. Never raises: a missing profile, or a browser that will not open, is a
    False. Note that a running login child holds an exclusive lock on the profile dir, so
    this also reads False (slowly) while one is open — which is why every caller checks the
    login registry before it probes.
    """
    if not (SESSION_ROOT / country).exists():
        return False
    sync_playwright = _require_playwright()
    base = _base(country)
    try:
        with sync_playwright() as p:
            ctx = p.chromium.launch_persistent_context(
                user_data_dir=str(_profile_dir(country)), headless=True, channel="chromium",
            )
            try:
                _restore_session_cookies(ctx, country)
                return _is_authed(ctx, base)
            finally:
                ctx.close()
    except Exception:
        return False


def status(country: str = "de") -> dict:
    """Report whether the stored session is currently live, without prompting.

    Also the poll surface for a login started by `start_login`: while that child runs this
    reports `login: "login_in_progress"` without touching the profile, and once it exits the
    reaper classifies it by re-probing and the answer here becomes signed_in or signed_out.
    """
    started_ago = _reap_login_proc(country)
    if started_ago is not None:
        return {
            "logged_in": False,
            "country": country,
            "login": "login_in_progress",
            "started_s_ago": int(started_ago),
            "reason": ("a login window is open on the user's screen; waiting for them to "
                       "finish signing in. Poll this again in a few seconds."),
        }
    if not (SESSION_ROOT / country).exists():
        return {"logged_in": False, "country": country, "login": "signed_out",
                "reason": "no session profile. Run `doctolib login`"}
    live = _probe(country)
    return {"logged_in": live, "country": country,
            "login": "signed_in" if live else "signed_out",
            "reason": None if live else "session expired. Run `doctolib login`"}


def cookie_header(country: str = "de") -> str:
    """Export the current session as a `name=value; ...` Cookie header for httpx replay.

    Raises NotLoggedIn if the stored profile has no live session.
    """
    sync_playwright = _require_playwright()
    base = _base(country)
    host = base.split("://", 1)[1]
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(_profile_dir(country)), headless=True, channel="chromium",
        )
        try:
            _restore_session_cookies(ctx, country)
            if not _is_authed(ctx, base):
                raise NotLoggedIn(_NO_SESSION)
            cookies = ctx.cookies(base)
        finally:
            ctx.close()
    pairs = [f"{c['name']}={c['value']}" for c in cookies if c.get("domain", "").lstrip(".") in host or "doctolib" in c.get("domain", "")]
    if not pairs:
        raise NotLoggedIn("session profile holds no doctolib cookies. Run `doctolib login`")
    return "; ".join(pairs)


# Small in-process cache so the read tools don't launch a browser on every call. The MCP
# server is a long-lived process, so this is warm across tool calls within a session.
_cookie_cache: dict[str, tuple[Optional[str], float]] = {}
_COOKIE_TTL = 300.0  # seconds


def try_cookie(country: str = "de", ttl: float = _COOKIE_TTL) -> Optional[str]:
    """Best-effort session cookie for authenticating the public read endpoints.

    Returns the cookie header string, or None if there is no live login. Never raises and
    never prompts — the read tools use this to *prefer* the authenticated view and fall
    back to anonymous silently. Cached for `ttl` seconds (including negative results), so a
    logged-in user pays at most one browser launch per window and a logged-out user pays
    nothing after the first miss.
    """
    import time
    now = time.monotonic()
    hit = _cookie_cache.get(country)
    if hit and now - hit[1] < ttl:
        return hit[0]
    if not (SESSION_ROOT / country).exists():
        _cookie_cache[country] = (None, now)
        return None
    try:
        val: Optional[str] = cookie_header(country)
    except Exception:
        val = None
    _cookie_cache[country] = (val, now)
    return val


# --------------------------------------------------------------------- auto-login
#
# When an authenticated call finds no live session, run the interactive login instead of
# telling the user to go and do it by hand. Three things shape how this works.
#
# It runs as a SUBPROCESS, not in-process. Chromium takes an exclusive lock on the profile
# directory, so a login cannot start while another persistent context is open on the same
# dir. Every caller here therefore closes its context (the NotLoggedIn escapes through a
# finally/teardown) before the login is spawned. Running it out-of-process also avoids
# re-entering sync_playwright, which is not reentrant, and gives us the exit code as the
# completion signal: `doctolib login` exits 0 only once the session is actually live.
#
# It is OPT-OUT via DOCTOLIB_AUTO_LOGIN=0. A visible browser window that blocks for minutes
# waiting for a human is the right behaviour at a terminal and the wrong behaviour in an
# unattended worker (cron, a sentinel, a dispatch drone). Unattended callers set that to 0
# and get the old NotLoggedIn immediately.
#
# It BACKS OFF. If a login attempt fails, because the window was dismissed or 2FA was not
# completed, we do not reopen it on the next call. One prompt per cooldown window.

# It SERIALISES. Two authenticated calls that both find no session would otherwise open two
# windows, and the second would fail anyway because Chromium holds an exclusive lock on the
# profile dir. The lock also lets a caller that arrives just after a successful login reuse
# it instead of prompting the user a second time.

_AUTO_LOGIN_TIMEOUT = 120.0
_AUTO_LOGIN_COOLDOWN = 90.0
_auto_login_lock = threading.Lock()
_auto_login_last_failure: dict[str, float] = {}
_auto_login_last_success: dict[str, float] = {}

# Logins started non-blockingly by `start_login`, per country: the live child and when it
# began. The blocking auto-login path has no handle to keep here (subprocess.run owns it),
# so it records its start time in _login_started_at and is detected instead by the lock
# being held — see start_login.
_login_procs: dict[str, tuple["subprocess.Popen", float]] = {}
_login_started_at: dict[str, float] = {}


def auto_login_enabled() -> bool:
    """False when DOCTOLIB_AUTO_LOGIN is set to 0/false/no. Defaults to enabled."""
    return os.environ.get("DOCTOLIB_AUTO_LOGIN", "1").strip().lower() not in ("0", "false", "no")


def try_auto_login(country: str = "de", timeout_s: float = _AUTO_LOGIN_TIMEOUT) -> bool:
    """Spawn the interactive login and report whether it produced a live session.

    Returns True only on exit code 0, which `doctolib login` gives only after the session
    probe succeeds. Never raises: a False return means the caller should surface its own
    NotLoggedIn, so a failed auto-login degrades to the previous behaviour.

    MUST be called with no persistent browser context open on this country's profile.
    """
    if not auto_login_enabled():
        return False
    with _auto_login_lock:
        return _try_auto_login_locked(country, timeout_s)


def _login_child(country: str, timeout_s: float) -> tuple[list[str], dict, int]:
    """argv/env/creationflags for one `doctolib login` child. One command, two callers.

    `try_auto_login` runs it blocking and `start_login` runs it under Popen, but the child
    itself is identical either way — including DOCTOLIB_AUTO_LOGIN=0, so a login subprocess
    can never trigger a login of its own and recurse.

    CREATE_NO_WINDOW suppresses the *helper's* console. The browser it launches is a separate
    process and stays visible, in the viewport, which is the whole point: `login()` runs
    headless=False with a normal viewport and no offscreen positioning.
    """
    src_root = str(Path(__file__).resolve().parent.parent)
    env = dict(os.environ)
    env["PYTHONPATH"] = src_root + os.pathsep + env.get("PYTHONPATH", "")
    env["DOCTOLIB_AUTO_LOGIN"] = "0"
    argv = [sys.executable, "-m", "doctolib_mcp.cli", "login",
            "--country", country, "--timeout", str(int(timeout_s))]
    return argv, env, getattr(subprocess, "CREATE_NO_WINDOW", 0)


def _try_auto_login_locked(country: str, timeout_s: float) -> bool:
    now = time.monotonic()
    won = _auto_login_last_success.get(country)
    if won is not None and now - won < _AUTO_LOGIN_COOLDOWN:
        return True   # another caller just logged in; reuse it instead of prompting again
    last = _auto_login_last_failure.get(country)
    if last is not None and now - last < _AUTO_LOGIN_COOLDOWN:
        return False

    argv, env, flags = _login_child(country, timeout_s)
    _login_started_at[country] = now
    try:
        proc = subprocess.run(
            argv, env=env, capture_output=True, text=True,
            timeout=timeout_s + 30, creationflags=flags,
        )
        ok = proc.returncode == 0
    except Exception:
        ok = False

    if ok:
        _auto_login_last_failure.pop(country, None)
        _auto_login_last_success[country] = time.monotonic()
        _cookie_cache.pop(country, None)  # the old negative cache would mask the new session
    else:
        _auto_login_last_success.pop(country, None)
        _auto_login_last_failure[country] = time.monotonic()
    return ok


# ------------------------------------------------------- non-blocking login initiation
#
# Same child, same lock, same cooldown as auto-login — the only difference is that nobody
# waits for it. Auto-login is right for an authenticated tool call that can afford to block
# and then answer; it is wrong for a model that just wants a login *started*, because a call
# that waits for a human to type a password and a 2FA code is indistinguishable, from the
# agent's side, from a hung server. So this returns in well under a second, always, and the
# outcome is read back from `status()`.
#
# The two paths must never open two windows. They share `_auto_login_lock`: an auto-login in
# flight holds it for the whole blocking run, and this one *tries* the lock rather than
# waiting on it, so a login already under way is reported as login_in_progress instead of
# spawning a second window onto a profile dir Chromium locks exclusively anyway.


def _reap_login_proc(country: str) -> Optional[float]:
    """Seconds since a spawned login started, or None if there is not one running.

    On the way past, reaps an exited child and classifies it by re-running the observable
    probe rather than trusting its exit code: a child can exit 0 and still leave no live
    session (and, killed from outside, exits non-zero having possibly succeeded). The
    success/failure cooldown maps are updated from that probe, so a login that died engages
    the same backoff as one that timed out.
    """
    ent = _login_procs.get(country)
    if ent is None:
        return None
    proc, started = ent
    if proc.poll() is None:
        return time.monotonic() - started
    _login_procs.pop(country, None)
    _cookie_cache.pop(country, None)   # the old negative cache would mask a new session
    if _probe(country):
        _auto_login_last_failure.pop(country, None)
        _auto_login_last_success[country] = time.monotonic()
    else:
        _auto_login_last_success.pop(country, None)
        _auto_login_last_failure[country] = time.monotonic()
    return None


def start_login(country: str = "de", timeout_s: float = _AUTO_LOGIN_TIMEOUT) -> dict:
    """Start an interactive login and return immediately. Never blocks, never raises.

    Returns one of four success-shaped dicts — already_signed_in / login_started /
    login_in_progress / cooldown — or, only if the spawn itself fails, a schema_drift
    envelope. A login the human abandons is a *state* here, not an exception; it surfaces as
    the cooldown that follows, via `status()`.

    State machine: idle -> login_in_progress -> signed_in | failed (-> cooldown -> idle).
    """
    # Non-blocking acquire: a held lock means the auto-login path is mid-login. Waiting for
    # it would be exactly the multi-minute block this tool exists to avoid.
    if not _auto_login_lock.acquire(blocking=False):
        began = _login_started_at.get(country, time.monotonic())
        return {"status": "login_in_progress", "country": country,
                "started_s_ago": int(max(0.0, time.monotonic() - began)),
                "note": "a login is already running (auto-login); no second window was opened",
                "poll": "session_status"}
    try:
        return _start_login_locked(country, timeout_s)
    finally:
        _auto_login_lock.release()


def _start_login_locked(country: str, timeout_s: float) -> dict:
    # Registry before probe, deliberately: while a login child is up it holds Chromium's
    # exclusive lock on the profile dir, so probing would stall and then lie (False).
    running = _reap_login_proc(country)
    if running is not None:
        return {"status": "login_in_progress", "country": country,
                "started_s_ago": int(running), "poll": "session_status"}

    # The cheap probe, before any spawn, so calling this on a live session opens nothing.
    # It also satisfies the no-context-open precondition the spawn inherits from
    # try_auto_login: _probe closes its persistent context in a finally, so the profile lock
    # is free by the time we get here.
    if _probe(country):
        return {
            "status": "already_signed_in",
            "country": country,
            # The auth probe is boolean-only — Doctolib's account identity is not read back
            # anywhere in this repo, so there is nothing honest to put here.
            "identity": None,
            "note": "a live session already exists; nothing was opened",
        }

    now = time.monotonic()
    last = _auto_login_last_failure.get(country)
    if last is not None and now - last < _AUTO_LOGIN_COOLDOWN:
        return {"status": "cooldown", "country": country,
                "retry_after_s": int(_AUTO_LOGIN_COOLDOWN - (now - last)) + 1,
                "note": "a recent login attempt failed; not reopening a window yet"}

    argv, env, flags = _login_child(country, timeout_s)
    try:
        proc = subprocess.Popen(argv, env=env, creationflags=flags,
                                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        # The one case that is genuinely an error rather than a state: we could not even
        # start the child, which is the environment's problem, not the session's.
        return {"error": {"kind": "schema_drift",
                          "message": f"could not spawn the login helper: {str(e)[:200]}",
                          "detail": {"cause": "environment", "argv": argv[:4]}}}

    _login_procs[country] = (proc, now)
    _login_started_at[country] = now
    _auto_login_last_success.pop(country, None)
    return {"status": "login_started",
            "note": "a browser window is now open on the user's screen",
            "poll": "session_status",
            "timeout_s": int(timeout_s),
            "country": country,
            "pid": proc.pid}


def authed_request(
    method: str,
    path: str,
    country: str = "de",
    json_body: Optional[dict] = None,
) -> Any:
    """Run one authenticated API call, opening a login window first if there is no session.

    On NotLoggedIn this spawns the interactive login once and retries. Set
    DOCTOLIB_AUTO_LOGIN=0 to keep the old behaviour of failing immediately, which is what an
    unattended caller wants. See `try_auto_login`.
    """
    try:
        return _authed_request_once(method, path, country, json_body)
    except NotLoggedIn:
        if not try_auto_login(country):
            raise
        return _authed_request_once(method, path, country, json_body)


def _authed_request_once(
    method: str,
    path: str,
    country: str = "de",
    json_body: Optional[dict] = None,
) -> Any:
    """Run one authenticated API call inside the logged-in browser context.

    The robust path — real browser TLS/cookies/DataDome. Returns parsed JSON. Raises
    NotLoggedIn if the session is not live.

    State-changing methods (POST/PUT/DELETE) go through an *in-page* fetch so they carry
    Doctolib's CSRF anti-forgery token from `<meta name="csrf-token">`. `ctx.request` does
    not carry that token, and Rails rejects a tokenless write — which surfaced as an
    opaque HTTP 500 on the first real cancel. Reads stay on the lighter `ctx.request` path.

    For a *multi-step* authenticated flow (the booking funnel) use `AuthedBrowser` instead,
    which keeps one session open across steps so the server-side draft and rotating CSRF
    token stay coherent — one call per launch here would drop that state.
    """
    sync_playwright = _require_playwright()
    base = _base(country)
    is_write = method.upper() not in ("GET", "HEAD")
    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            user_data_dir=str(_profile_dir(country)), headless=True, channel="chromium",
        )
        try:
            _restore_session_cookies(ctx, country)
            if not _is_authed(ctx, base):
                raise NotLoggedIn(_NO_SESSION)

            if not is_write:
                r = ctx.request.fetch(base + path, method=method,
                                      headers={"Accept": "application/json"})
                status_code = r.status
                try:
                    body = r.json()
                except Exception:
                    body = {"_non_json": r.text()[:300]}
            else:
                page = ctx.pages[0] if ctx.pages else ctx.new_page()
                # Land on an account page so the CSRF meta tag is present for this origin.
                page.goto(base + "/account/appointments", wait_until="domcontentloaded")
                out = page.evaluate(_INPAGE_FETCH_JS,
                                    {"path": path, "method": method.upper(), "body": json_body})
                status_code = out["status"]
                body = out["data"]
            _save_session_cookies(ctx, country)
        finally:
            ctx.close()
    if status_code >= 400:
        raise DoctolibError(f"HTTP {status_code} on {path}: {str(body)[:300]}")
    return body


# One in-page fetch that carries the CSRF token and mirrors the app's token rotation:
# it reads `<meta name="csrf-token">` for the request and, if the server hands back a
# rotated token in the response headers, writes it back to the meta so the next call in the
# same page stays valid. Shared by authed_request (single write) and AuthedBrowser (funnel).
_INPAGE_FETCH_JS = """async (a) => {
    const meta = document.querySelector('meta[name="csrf-token"]');
    const csrf = meta ? meta.content : '';
    const r = await fetch(a.path, {
        method: a.method,
        headers: {'Accept':'application/json','Content-Type':'application/json','X-CSRF-Token':csrf},
        body: (a.body === null || a.body === undefined) ? undefined : JSON.stringify(a.body),
    });
    const rotated = r.headers.get('X-CSRF-Token');
    if (rotated && meta) meta.content = rotated;
    let data; try { data = await r.json(); } catch(e) { data = {_non_json:(await r.text()).slice(0,300)}; }
    return {status: r.status, data};
}"""


class AuthedBrowser:
    """One logged-in browser session held open across a multi-step authenticated flow.

    The booking funnel is four sequential calls sharing a server-side draft, and Doctolib
    rotates the CSRF token between them. A per-call browser launch would break both, so this
    keeps a single persistent context + page alive for the whole flow. Every call goes
    through the same in-page fetch as the write path, so cookies, CSRF, token rotation and
    DataDome device are all the real browser's. Use as a context manager:

        with AuthedBrowser("de") as b:
            b.request("POST", "/online_booking/api/.../select_slot", {...})
            b.request("GET",  "/online_booking/api/patient_selection/v1/info")
            ...
    """

    def __init__(self, country: str = "de") -> None:
        self.country = country
        self.base = _base(country)
        self._pw = None
        self._ctx = None
        self._page = None

    def __enter__(self) -> "AuthedBrowser":
        """Open the session, running the interactive login once if there is not one.

        `_open` tears its own context down before NotLoggedIn escapes, so the profile lock is
        released by the time the login subprocess needs it. Chromium would refuse otherwise.
        """
        try:
            return self._open()
        except NotLoggedIn:
            if not try_auto_login(self.country):
                raise
            return self._open()

    def _open(self) -> "AuthedBrowser":
        sync_playwright = _require_playwright()
        self._pw = sync_playwright().start()
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(_profile_dir(self.country)), headless=True, channel="chromium",
            )
            _restore_session_cookies(self._ctx, self.country)
            if not _is_authed(self._ctx, self.base):
                raise NotLoggedIn(_NO_SESSION)
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
            # Same-origin page so the CSRF meta tag exists; the funnel calls are same-origin.
            self._page.goto(self.base + "/account/appointments", wait_until="domcontentloaded")
        except BaseException:
            self._teardown()
            raise
        return self

    def __exit__(self, *exc: object) -> None:
        self._teardown()

    def _teardown(self) -> None:
        try:
            if self._ctx is not None:
                if self._page is not None:
                    _save_session_cookies(self._ctx, self.country)
                self._ctx.close()
        finally:
            if self._pw is not None:
                self._pw.stop()
            self._ctx = self._pw = self._page = None

    def request(self, method: str, path: str, json_body: Optional[dict] = None) -> Any:
        out = self._page.evaluate(
            _INPAGE_FETCH_JS, {"path": path, "method": method.upper(), "body": json_body}
        )
        if out["status"] >= 400:
            raise DoctolibError(f"HTTP {out['status']} on {path}: {str(out['data'])[:300]}")
        return out["data"]
