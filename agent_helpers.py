"""Local agent helpers (not upstream — loaded by helpers._load_agent_helpers).

Managed by: the open-browser-use repo (docs/design.md); linked in by install.sh

Problem this solves
-------------------
CDP input (Input.dispatchMouseEvent / Input.dispatchKeyEvent) silently does
nothing when the target tab is not the selected tab in its Chrome window, or
when its window is occluded. Clicks fire no events at all; key presses are
dropped. Only Input.insertText and Runtime.evaluate keep working.

`Emulation.setFocusEmulationEnabled` flips the page's visibilityState to
"visible" for that CDP session and restores trusted mouse and key events —
without activating the tab, so Chrome is never raised to the macOS
foreground.

Verified 2026-08-24 on Chrome 151:
  hidden tab, no emulation → click events [] , press_key ''
  hidden tab, emulation on → click ["trusted=true"] , press_key 'Q'

The flag is per CDP session, so it is re-armed whenever the daemon attaches to
a different target (new_tab / switch_tab / ensure_real_tab), and before the
agent's input when the page reads hidden (the daemon also re-attaches silently).

Session tab groups
------------------
new_tab() also puts the tab into a tab group per agent session (BH_OWNER),
titled "Claude · <cwd basename>" (or Codex) until the agent calls
name_session("🔑 Sign up for Tiingo") (emoji picked per task), the way Codex names its groups. CDP has no
tab-group API, so this calls the session-groups extension's service worker
over CDP. Purely cosmetic: any failure leaves the tab ungrouped and never
breaks the caller.

Codex-style cursor and tab status
---------------------------------
click_at_xy() and scroll() first glide a glowing pointer (drawn by the same
extension) to the target and wait for it to arrive, so a person watching sees
where the agent acts. capture_screenshot() hides it for the shot.
OBU_CURSOR=0 turns the cursor off. mark_tab() marks a tab as "deliverable" or
"handoff"; close_session() closes the session's tabs when its browser work is
done, keeping the marked ones.

One daemon for every session
---------------------------
bin/browser-harness gives all sessions one daemon, which keeps each to its own
tabs and refuses another's (tab-taken). So a daemon that hangs or restarts
concerns them all: _hung(), restart_daemon() and _send() below.

Element refs
------------
snapshot() lists the page's interactive elements with
refs ("@e3") for click() and fill_input(), which re-find a re-rendered element
by role and name and refuse rather than act on another one (docs/design.md).
"""

import collections
import contextlib
import functools
import json
import os
import signal
import subprocess
import time

import browser_harness.helpers as _bh
from browser_harness import _ipc, admin as _admin


# --- The shared daemon -----------------------------------------------------------

_SHARED = _bh.NAME if _bh.NAME.startswith("obu-") else None  # named by bin/browser-harness; others are a session's own
_KEY = _bh.OWNER  # this session, to the daemon and to the extension; set by bin/browser-harness
_PID_FILE = _ipc.pid_path(_bh.NAME)
_ensure_daemon, _restart_daemon, _daemon_send = _admin.ensure_daemon, _admin.restart_daemon, _bh._send

# BU_NAME=<x> names a session here, but x may have a browser of its own.
_asked = os.environ.get("OBU_ASKED_NAME")
if _SHARED and _asked and (_own := _admin._ping(_asked).get("endpoint")) not in (None, _ipc.endpoint_label()):
    raise RuntimeError(f"browser-mismatch: {_asked} has a daemon that drives {_own}, not the agent Chrome. Nothing was sent. "
                       "Give the BU_CDP_URL or BU_CDP_WS it was started with again, or use another name.")


def _hung(process):
    """Whether this daemon should be up and answers nothing for 15 s.

    Upstream takes it for one that is still starting and waits a minute for it,
    on every call of every session (0.1.15, 2026-12-25)."""
    if time.time() - _PID_FILE.stat().st_mtime < 60:  # it may be starting
        return False
    end = time.monotonic() + 15
    while (left := end - time.monotonic()) > 0:
        if _ipc.ping(_SHARED, timeout=left) or _admin._fingerprinted_pending_generation(_PID_FILE) != process:
            return False
        time.sleep(0.2)
    return True


def restart_daemon(name=None, require_clean=False):
    """Stop the daemon; the next call starts another. Sessions keep their tabs, which it writes down at every change.

    Killed, since one with requests under way took 15 s to stop when asked. And
    not while another starts: upstream ends by removing the socket and pid file
    of whichever daemon there is by then, and one just started by another
    session ran on unreachable (2026-12-25).
    """
    if not _SHARED or name not in (None, _SHARED):
        return _restart_daemon(name, require_clean)
    with _admin._spawn_lock(_SHARED, timeout=30) as lock:
        process = _admin._fingerprinted_pending_generation(_PID_FILE)
        if lock.fd is None or not _daemon:
            return
        if process and process[0] == _daemon:  # else another session has replaced it
            with contextlib.suppress(Exception):  # it may have just started, see ensure_daemon()
                _ipc.ping(_SHARED) and _daemon_send({"meta": "name_session"})
            with contextlib.suppress(ProcessLookupError):  # it was on its way out
                os.kill(_daemon, signal.SIGKILL)
        elif not process and _ipc.identify(_SHARED) == _daemon:  # Codex's sandbox allows neither ps nor signals
            with contextlib.suppress(OSError):
                _daemon_send({"meta": "shutdown"})
            end = time.monotonic() + 20
            while _PID_FILE.exists() and time.monotonic() < end:  # removed last
                time.sleep(0.1)


def ensure_daemon(wait=None, name=None, env=None):
    """Upstream's, for every script as it starts.

    A daemon that starts takes the sessions' tabs back from its file, but writes
    the file before it has the last tab's mark (0.1.15): the next one would not
    know of it. Naming a session makes it write again."""
    global _daemon
    _ensure_daemon(wait, name, env)
    if _SHARED and name in (None, _SHARED):
        found, _daemon = _daemon, _ipc.identify(_SHARED)
        if _daemon != found:
            _daemon_send({"meta": "name_session"})


_admin.restart_daemon = restart_daemon  # ensure_daemon() calls it when Chrome does not answer
_daemon = _ipc.identify(_bh.NAME)  # the pid of the one this script uses
if _SHARED and not _daemon and (_silent := _admin._fingerprinted_pending_generation(_PID_FILE)):
    _daemon = _silent[0]
    if _hung(_silent):
        restart_daemon()


def _send(req, **kwargs):
    """Upstream's request to the daemon, which may be replaced while a script runs."""
    global _armed
    try:
        answer = _daemon_send(req, **kwargs)
    except (FileNotFoundError, ConnectionRefusedError):  # it is gone and got nothing
        if _bh.NAME != _SHARED:
            raise
        ensure_daemon()
        _armed = False
        answer = _daemon_send(req, **kwargs)
    except (ConnectionResetError, BrokenPipeError):
        answer = None
    if not answer:  # it stopped before it answered; upstream returns {} then, as if all were well
        _armed = False
        raise RuntimeError(f"daemon-restarted: the connection to Chrome was replaced during {req.get('method') or req.get('meta')}, "
                           "which may or may not have been done. Look at the page before you repeat it.")
    return answer


_bh._send = _send
_orig_cdp = _bh.cdp
_armed = False
_TAB_LOST = ("tab-closed", "tab-released", "tab-crashed")


def _aside(method, **params):
    """A page call the helpers make for themselves around the agent's own.

    Its failure is not the agent's, with one exception: the daemon says once,
    to the first call on the current tab, that the tab is gone, and then gives
    the next call a new blank tab. That word must reach the agent, or its
    click lands on the blank tab and returns (2026-12-02). None on failure.
    """
    try:
        return _orig_cdp(method, **params)
    except Exception as e:  # a timeout too: a page held by alert() does not answer
        if isinstance(e, RuntimeError) and str(e).startswith(_TAB_LOST):
            raise
        return None


def _arm_focus_emulation():
    """Enable focus emulation once for the daemon's current CDP session."""
    global _armed
    _armed = _aside("Emulation.setFocusEmulationEnabled", enabled=True) is not None


def cdp(method, session_id=None, **params):
    """Raw CDP, with focus emulation armed lazily on the first call to the current tab."""
    if not _armed and session_id is None and not method.startswith(("Target.", "Browser.")):
        _arm_focus_emulation()
    with _taking(params.get("targetId")) if method in _TAB_CALLS else contextlib.nullcontext():
        return _orig_cdp(method, session_id=session_id, **params)


def _rearm_after(fn):
    """Attaching to another target starts a new CDP session — re-arm."""

    def wrapper(*args, **kwargs):
        global _armed
        try:
            return fn(*args, **kwargs)
        finally:
            _armed = False

    wrapper.__name__ = getattr(fn, "__name__", "wrapper")
    wrapper.__doc__ = getattr(fn, "__doc__", None)
    return wrapper


for _name in ("new_tab", "switch_tab", "ensure_real_tab"):
    _fn = getattr(_bh, _name, None)
    if _fn is not None:
        globals()[_name] = _rearm_after(_fn)
del _name, _fn


_GROUPS_SW = "/bh_session_groups_sw.js"
_GROUPS_API = 16  # must match self.bhApi in extension/bh_session_groups_sw.js
_PROFILE = os.environ.get("OBU_PROFILE")  # set by bin/browser-harness from profiles.json
_DATA = os.environ.get("OBU_CHROME_DATA") or os.path.expanduser("~/.local/share/open-browser-use/chrome")
_OBU = os.path.join(os.path.dirname(os.path.realpath(__file__)), "bin", "open-browser-use")


@contextlib.contextmanager
def _as(key):
    """Talk to the daemon as session key."""
    _bh.OWNER = key
    try:
        yield
    finally:
        _bh.OWNER = _KEY


# When this session last ran browser-harness, for libexec/reap.py: it closes the
# tabs of one that has not for two hours, and stops a daemon of a session's own
# after a day. Nothing is written in the session's file.
_ipc.log_path(_KEY).touch()
_ipc.log_path(_bh.NAME).touch()


def _targets(type):
    return [t for t in _orig_cdp("Target.getTargets")["targetInfos"] if t["type"] == type]


def _find_groups_workers():
    return [t for t in _targets("service_worker") if t["url"].endswith(_GROUPS_SW)]


def _wait_groups_workers(wake):
    """Our extension's workers, one per Chrome profile that has it. They keep
    themselves running; wake=True still opens (and closes) a background
    about:blank when there is none, which wakes a worker from before that. Not
    in a Chrome without a window, which would come to the front for it."""
    workers = _find_groups_workers()
    if workers or not wake or not _targets("page"):
        return workers
    waker = _orig_cdp("Target.createTarget", url="about:blank", background=True)["targetId"]
    try:
        for _ in range(20):  # give it ~2s
            time.sleep(0.1)
            if workers := _find_groups_workers():
                return workers
        return []
    finally:
        _orig_cdp("Target.closeTarget", targetId=waker)


def _eval_in(sw, expr):
    sid = _orig_cdp("Target.attachToTarget", targetId=sw["targetId"], flatten=True)["sessionId"]
    try:
        r = _orig_cdp("Runtime.evaluate", session_id=sid, expression=expr,
                      awaitPromise=True, returnByValue=True)
        return r.get("result", {}).get("value")
    finally:
        _orig_cdp("Target.detachFromTarget", sessionId=sid)


def _current(sw):
    """sw itself, or after reloading a stale worker script, its replacement; None if that fails."""
    for _ in range(10):  # a worker that has just started has not run its script yet
        if (api := _eval_in(sw, "self.bhApi")) is not None:
            break
        time.sleep(0.1)
    if api == _GROUPS_API:
        return sw
    # A reload clears storage.session, i.e. every session's tab status (tab
    # ids survive it), so the new script finds them in storage.local. A mark made
    # after they were copied would be lost, so it is refused: mark_tab() retries.
    try:
        _eval_in(sw, """void (async () => {
          self.bhMarkTab = async () => null;
          await new Promise((done) => setTimeout(done, 100));  // for one under way
          const { status } = await chrome.storage.session.get("status");
          await chrome.storage.local.set({ carried: status || {} });
          chrome.runtime.reload();
        })()""")
    except Exception:
        pass  # another session's reload took the worker away
    for _ in range(30):
        time.sleep(0.1)
        fresh = next((w for w in _find_groups_workers() if w["browserContextId"] == sw["browserContextId"]
                      and w["targetId"] != sw["targetId"]), None)  # not the old one on its way out
        api = fresh and _eval_in(fresh, "self.bhApi")
        if api == _GROUPS_API:
            return fresh
        if api:  # the old script came back, which does not know of them
            _eval_in(fresh, """chrome.storage.local.get("carried").then(async ({ carried }) => {
              if (!carried) return;
              await chrome.storage.session.set({ status: carried });
              await chrome.storage.local.remove("carried");
            })""")
    return None


def _profile_dir():
    """The directory of this session's Chrome profile, "Profile 3"; None if no profile has its name."""
    with open(os.path.join(_DATA, "Local State")) as f:
        profiles = json.load(f)["profile"]["info_cache"]
    return next((d for d, p in profiles.items() if p.get("name", "").lower() == _PROFILE.lower()), None)


def _dir_of(sw):
    """The directory of the profile worker sw runs in.

    Chrome tells an extension nothing about its profile, but chrome://version
    shows it. Read there once, in a background tab that bhOpenTab() then hands
    out next, and kept by the worker."""
    if known := _eval_in(sw, "bhProfileDir()"):
        return known
    tid = _eval_in(sw, "bhOpenTab()")["targetId"]
    # Attaching to a tab takes it, and the next session to ask gets this one: not in our name.
    with _as(f"{_KEY}-probe"):
        sid = _orig_cdp("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
        try:
            _orig_cdp("Page.navigate", session_id=sid, url="chrome://version/")
            for _ in range(50):
                time.sleep(0.1)
                path = _orig_cdp("Runtime.evaluate", session_id=sid, returnByValue=True,
                                 expression="document.querySelector('#profile_path')?.textContent")["result"].get("value")
                if path:
                    break
            _orig_cdp("Page.navigate", session_id=sid, url="about:blank")
        finally:
            _orig_cdp("Target.detachFromTarget", sessionId=sid)
            _bh._send({"meta": "release_tabs"})
    if not path:
        raise RuntimeError("chrome://version did not say which Chrome profile it is in")
    directory = os.path.basename(path)
    _eval_in(sw, f"bhSetProfileDir({json.dumps(directory)}, {json.dumps(tid)})")
    return directory


def _load_profile():
    """Load this session's profile, or without one the last used, into the running Chrome, without a window; its worker."""
    r = subprocess.run([_OBU, "load", _PROFILE or ""], capture_output=True, text=True)
    if r.returncode:  # e.g. no such profile, or it lacks the extension: says how to fix it
        raise RuntimeError(r.stderr.strip())
    want, others = _PROFILE and _profile_dir(), set()
    deadline = time.monotonic() + 10
    while time.monotonic() < deadline:
        for sw in _find_groups_workers():
            if sw["browserContextId"] in others:
                continue
            try:
                current = _current(sw)
                if current and (not _PROFILE or _dir_of(current) == want):
                    return current
                others.add(sw["browserContextId"])
            except Exception:
                pass  # it is still starting
        time.sleep(0.1)
    raise RuntimeError(
        f'Chrome loaded the profile "{_PROFILE or "last used"}", but the Open Browser Use extension of this version did not start in it. Ask the '
        f'user to look at chrome://extensions in that profile: Developer mode and the extension must be on. If '
        f'they are, `open-browser-use restart` starts Chrome afresh (it refuses while other sessions are attached).')


def _groups_worker(wake=False, open_profile=False):
    """The extension's worker in this session's profile; None if there is none."""
    want = _profile_dir() if _PROFILE else None
    for sw in _wait_groups_workers(wake):
        try:  # a worker can go away under us, e.g. with its profile's last window
            sw = _current(sw)
            if sw and (not _PROFILE or (want and _dir_of(sw) == want)):
                return sw
        except Exception:
            continue
    return _load_profile() if _SHARED and open_profile else None


def _call_groups_worker(fn, *args, wake=False, open_profile=False, sw=None):
    """Call fn(*args) in this session's extension worker; None if there is none."""
    sw = sw or _groups_worker(wake, open_profile)
    if not sw:
        return None
    return _eval_in(sw, f"{fn}({', '.join(json.dumps(a) for a in args)})")


def _group_tab(target_id, sw=None):
    """Put the tab into this session's group via the extension."""
    try:
        agent = {"cc": "Claude", "cx": "Codex"}.get(_KEY.split("-")[0], _KEY)
        default_title = f"{agent} · {os.path.basename(os.getcwd()) or '/'}"
        _call_groups_worker("bhGroup", target_id, _KEY, default_title, sw=sw)
    except Exception:
        pass


def name_session(title):
    """Name this session's tab group, Codex style: emoji picked for the task + a short task name, e.g. "🔑 Sign up for Tiingo".

    Call it once when browser work starts (before or after the first new_tab()).
    The name sticks to the session, so a group recreated later gets it back.
    Returns False if the session-groups extension is not loaded.
    """
    try:
        return _call_groups_worker("bhNameSession", _KEY, str(title), wake=True, open_profile=True) is not None
    except Exception:
        return False


# --- Tab lock ------------------------------------------------------------------

# Every session's tabs are in one Chrome, and switch_tab(), js(target_id=),
# activate_tab() and close_tab() take any target id. The daemon refuses a tab
# that another session holds; these are the CDP calls it checks.
_TAB_CALLS = ("Target.attachToTarget", "Target.activateTarget", "Target.closeTarget")


@contextlib.contextmanager
def _taking(target_id):
    """Around a call that takes a tab: what the daemon cannot know about tabs in groups.

    A session that called close_session() keeps only the tabs it marked for the
    user, and lets go of them when another wants one. A tab taken from a
    session, that one or one that has ended, moves to this session's group.
    """
    try:
        info = _orig_cdp("Target.getTargetInfo", targetId=target_id)["targetInfo"] if target_id else {}
    except RuntimeError as e:
        if "No target with given id" not in str(e):
            raise
        info = {}  # the call itself says so
    sw = info.get("type") == "page" and next(
        (w for w in _find_groups_workers() if w["browserContextId"] == info["browserContextId"]), None)
    sw = sw and _current(sw)
    owner = (sw and _eval_in(sw, f"bhOwner({json.dumps(target_id)})")) or {}
    key = owner.get("key", _KEY)
    if key != _KEY and owner["done"]:
        with _as(key):
            held = [t for t in _bh._send({"meta": "tabs"})["tabs"] if t["owner"] == "you"]
            if all(t["mark"] for t in held):  # else it is at work in another profile
                _bh._send({"meta": "release_tabs"})
    elif key != _KEY and _ipc.ping(key):  # a daemon of its own, from before v0.3.0, which the shared one does not know
        raise RuntimeError(f"tab-taken: tab {target_id} is driven by session {key}. Nothing was sent.")
    yield
    if key != _KEY or owner.get("done"):
        _group_tab(target_id, sw)


def _takes_tab(fn):
    @functools.wraps(fn)
    def wrapper(target=None, *args, **kwargs):
        with _taking(_bh._target_id(target)):
            return fn(target, *args, **kwargs)

    return wrapper


switch_tab = _takes_tab(switch_tab)
close_tab = _takes_tab(_bh.close_tab)
_new_tab = globals()["new_tab"]


def _blank(url):
    return url in ("", "about:blank") or url.startswith(("about:blank#", "chrome://newtab", "chrome://new-tab-page"))


def _context(target_id):
    return _orig_cdp("Target.getTargetInfo", targetId=target_id)["targetInfo"]["browserContextId"]


def new_tab(url="about:blank"):
    sw = _groups_worker(wake=True, open_profile=True)
    if not sw:  # a browser of the session's own, without the extension
        return _new_tab(url)
    # CDP opens tabs only in the last used profile, so the tab comes from this
    # profile's worker. The daemon's own blank tab is reused when it is here,
    # and closed when it went to another profile.
    try:
        cur = _bh.current_tab()
    except RuntimeError:  # tab-closed: close_session(), or the user closed it
        cur = None
    if cur and _blank(cur["url"]) and _context(cur["targetId"]) == sw["browserContextId"]:
        tid = cur["targetId"]
    else:
        opened = _eval_in(sw, "bhOpenTab()") or {}
        if "targetId" not in opened:
            if _PROFILE:
                raise RuntimeError(f'could not open a tab in the Chrome profile "{_PROFILE}": {opened.get("error")}')
            return _new_tab(url)
        tid = opened["targetId"]
        switch_tab(tid)
        # A named daemon's own tab is about:blank; anything else may be the user's.
        if cur and cur["url"] == "about:blank" and os.environ.get("BU_NAME"):
            _orig_cdp("Target.closeTarget", targetId=cur["targetId"])
    if url != "about:blank":
        _goto_url(url)
    _group_tab(tid, sw)
    return tid


new_tab.__doc__ = _new_tab.__doc__

_goto_url = _bh.goto_url


def goto_url(url):
    if _SHARED:
        # The daemon's first tab comes from CDP, which puts it in the last used
        # profile: navigate there and this session would be on the other
        # profile's logins. Without the extension new_tab() says so.
        here = _context(_bh.current_tab()["targetId"])
        workers = [_groups_worker()] if _PROFILE else _find_groups_workers()
        if not any(sw and sw["browserContextId"] == here for sw in workers):
            new_tab()
    return _goto_url(url)


goto_url.__doc__ = _goto_url.__doc__


# --- The agent's own input ----------------------------------------------------

# Two things are checked around each click, key press and scroll, in one page
# evaluation before the input:
#
# - Focus emulation. The daemon re-attaches silently when its CDP session
#   drops, and the new session starts without it: after close_session() and
#   new_tab(), every click did nothing (2026-11-17, when the daemon still moved
#   to a replacement tab). A hidden page is re-armed here.
# - Pages opening a tab. A target=_blank link or GET form opens its tab in
#   front and raises Chrome (2026-11-17, a Taobao link), and nothing stops that
#   once the page has asked. For the length of the input the page leaves them
#   to us, and they open as background tabs in the session's group
#   (docs/design.md). POST forms and window.open() are left alone.
_INPUT_GUARD = r"""(() => {
  if (!window.__obuLinks) {
    const newContext = (t) => !["", "_self", "_parent", "_top"].includes(t.toLowerCase())
      && !document.querySelector(`iframe[name="${CSS.escape(t)}"], frame[name="${CSS.escape(t)}"]`);
    const baseTarget = () => document.querySelector("base[target]")?.target ?? "";
    const g = window.__obuLinks = {links: []};
    const take = (e, url, rel) => {
      e.preventDefault();
      g.links.push({url, referrer: /\bnoreferrer\b/i.test(rel) ? "" : location.href});
    };
    // Left behind when the input opens a dialog; must not take the user's later clicks.
    const over = () => performance.now() - g.at > 10000;
    g.click = (e) => {
      if (over() || e.defaultPrevented || e.button !== 0 || e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return;
      const a = e.composedPath().find((n) => n.localName === "a" || n.localName === "area");
      if (!a || !a.href || a.hasAttribute("download") || /\bopener\b/i.test(a.rel)) return;
      if (newContext(a.getAttribute("target") ?? baseTarget())) take(e, a.href, a.rel);
    };
    g.submit = (e) => {
      const f = e.target, s = e.submitter, rel = f.getAttribute("rel") || "";
      if (over() || e.defaultPrevented || /\bopener\b/i.test(rel)) return;
      if ((s?.getAttribute("formmethod") ?? f.method).toLowerCase() !== "get") return;
      if (!newContext(s?.getAttribute("formtarget") ?? f.getAttribute("target") ?? baseTarget())) return;
      const url = new URL(s?.hasAttribute("formaction") ? s.formAction : f.action);
      try { url.search = new URLSearchParams(new FormData(f, s)); } catch { return; }
      take(e, url.href, rel);
    };
    addEventListener("click", g.click);
    addEventListener("submit", g.submit);
  }
  window.__obuLinks.at = performance.now();
  return document.visibilityState;
})()"""
_INPUT_TAKE = """(() => {
  const g = window.__obuLinks;
  if (!g) return [];
  removeEventListener("click", g.click);
  removeEventListener("submit", g.submit);
  delete window.__obuLinks;
  return g.links;
})()"""


def _open_in_background(url, referrer):
    """A background tab of this session's profile and group; the daemon stays where it is."""
    sw = _groups_worker(wake=True)
    tid = ((sw and _eval_in(sw, "bhOpenTab()")) or {}).get("targetId")
    if not tid:
        return _orig_cdp("Target.createTarget", url=url, background=True)["targetId"]
    sid = _orig_cdp("Target.attachToTarget", targetId=tid, flatten=True)["sessionId"]
    try:  # the referrer a real click would have sent
        _orig_cdp("Page.navigate", session_id=sid, url=url, referrer=referrer,
                  referrerPolicy="strictOriginWhenCrossOrigin")
    finally:
        _orig_cdp("Target.detachFromTarget", sessionId=sid)
    _group_tab(tid, sw)
    return tid


def _dialog():
    """The alert(), confirm() or prompt() open on the page, "alert 'Delete it?'", or None. It holds
    every evaluation, and the answer to the input that opened it, until it is handled."""
    d = _bh._send({"meta": "pending_dialog"}).get("dialog")
    return d and f'{d.get("type")} {d.get("message")!r}'


def _agent_input(fn):
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        r = _aside("Runtime.evaluate", expression=_INPUT_GUARD, returnByValue=True)
        if r is None:
            return fn(*args, **kwargs)
        if r["result"].get("value") == "hidden":
            _aside("Emulation.setFocusEmulationEnabled", enabled=True)
        try:
            return fn(*args, **kwargs)
        except TimeoutError:
            if not _dialog():  # with one, the input arrived and opened it
                raise
        finally:
            try:
                if dialog := _dialog():
                    r = None
                    print(f"the page opened a dialog: {dialog}; "
                          'cdp("Page.handleJavaScriptDialog", accept=True or False) answers it')
                else:
                    r = _aside("Runtime.evaluate", expression=_INPUT_TAKE, returnByValue=True)
            except RuntimeError as e:  # this took the daemon's one word that the tab is gone
                raise RuntimeError(f"{str(e).split(':')[0]}: the input was sent, then its tab was lost. "
                                   "Open another with new_tab().") from None
            for link in (r and r["result"].get("value")) or []:  # none: the input navigated away, guard and all
                tid = _open_in_background(link["url"], link["referrer"])
                print(f"opened in a background tab, switch_tab({tid!r}) to work there: {link['url']}")

    return wrapper


press_key = _agent_input(_bh.press_key)


# --- Codex-style cursor --------------------------------------------------------

_CURSOR_ON = os.environ.get("OBU_CURSOR", "").strip().lower() not in {"0", "false", "no", "off"}
_CURSOR_GLIDE_S = 0.32  # the extension's CSS transition is 0.3s


def _cursor_to(x, y):
    """Glide the page's agent cursor to (x, y); wait for it only if it actually moves."""
    if not _CURSOR_ON:
        return
    expr = (
        "(() => { const e = document.documentElement;"
        " if (!e.hasAttribute('data-browser-harness-ext')) return false;"
        " const prev = e.getAttribute('data-browser-harness-cursor') || '';"
        f" const at = '{float(x)},{float(y)}';"
        " e.setAttribute('data-browser-harness-cursor', at + ',' + Date.now());"
        " return prev !== '' && !prev.startsWith(at + ','); })()"
    )
    r = _aside("Runtime.evaluate", expression=expr, returnByValue=True)
    if r and r.get("result", {}).get("value"):
        time.sleep(_CURSOR_GLIDE_S)


def _set_cursor_hidden(hidden):
    expr = ("document.documentElement.setAttribute('data-browser-harness-cursor-hidden','')" if hidden
            else "document.documentElement.removeAttribute('data-browser-harness-cursor-hidden')")
    _aside("Runtime.evaluate", expression=expr)


_click_at_xy = _agent_input(_bh.click_at_xy)
_scroll = _agent_input(_bh.scroll)
_capture_screenshot = _bh.capture_screenshot


def click_at_xy(x, y, button="left", clicks=1):
    _cursor_to(x, y)
    return _click_at_xy(x, y, button=button, clicks=clicks)


def scroll(x, y, dy=-300, dx=0):
    _cursor_to(x, y)
    return _scroll(x, y, dy=dy, dx=dx)


def capture_screenshot(path=None, full=False, max_dim=None):
    if path:
        # A missing directory was the most common screenshot failure (36 times
        # in 10 sessions, October 2026): agents save straight into a new
        # acceptance folder.
        os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if not _CURSOR_ON:
        return _capture_screenshot(path, full=full, max_dim=max_dim)
    _set_cursor_hidden(True)
    try:
        return _capture_screenshot(path, full=full, max_dim=max_dim)
    finally:
        _set_cursor_hidden(False)


_js = _bh.js


def js(expression, target_id=None):
    try:
        return _js(expression, target_id=target_id)
    except RuntimeError as e:
        # Every call evaluates in the page's global scope, so a top-level
        # const/let from an earlier call makes the same name fail the next
        # time (129 failures in 8 sessions). A block gives it its own scope
        # and keeps the last statement's value as the result. Retrying is safe:
        # the redeclaration is rejected before any of the script runs.
        if "has already been declared" not in str(e):
            raise
        return _js("{\n" + expression + "\n}", target_id=target_id)


_page_js = js


def wait_for(*texts, js=None, gone=False, timeout=30.0):
    """Wait until the page shows one of texts, and return that text; or until the
    JavaScript expression js is truthy, and return its value. gone=True waits for
    none of the texts, or a falsy js, instead. "Save" is also found where
    the page's style shows it as "SAVE"; text inside an iframe is not seen.

    Raises after timeout seconds, saying what the page shows by then.
    """
    if bool(texts) == bool(js):
        raise ValueError("wait_for() takes texts, or js=...")
    deadline, problem = time.monotonic() + timeout, ""
    while True:
        if dialog := _dialog():
            raise RuntimeError(f"wait_for: the page has a dialog open: {dialog}")
        try:
            if js:
                try:
                    seen = _page_js(js)
                except RuntimeError as e:
                    if "Object reference chain is too long" not in str(e):
                        raise
                    seen = True  # an object that cannot be returned, such as any element React made
                # As JavaScript has it: an element, which arrives as {}, and [] are true, NaN is not.
                met = isinstance(seen, (dict, list)) or bool(seen) and seen == seen
            else:
                shown = _page_js("document.body.innerText")
                seen = next((t for t in texts if t in shown or t.upper() in shown), None)
                met = bool(seen)
            if met != gone:
                return True if gone else seen
            problem = ""
        except RuntimeError as e:
            if str(e).startswith(_TAB_LOST) or "SyntaxError" in str(e):
                raise
            problem = f" ({str(e)[:200]})"  # between two pages, or not rendered yet
        if time.monotonic() > deadline:
            break
        time.sleep(0.2)
    what = js or " or ".join(json.dumps(t, ensure_ascii=False) for t in texts)
    try:
        if dialog := _dialog():
            raise RuntimeError(f"it has a dialog open: {dialog}")
        page = _page_js("({url: location.href, text: document.body?.innerText.trim().slice(-300) ?? ''})")
        page = f"The page is {page['url']} and its text ends with: {page['text']}"
    except RuntimeError as e:
        page = f"The page could not be read: {str(e)[:200]}"
    raise RuntimeError(f"wait_for: after {timeout:g} s {what} is {'still' if gone else 'not'} there{problem}. {page}")


for _f, _orig in ((click_at_xy, _click_at_xy), (scroll, _scroll), (capture_screenshot, _capture_screenshot), (js, _js)):
    _f.__doc__ = _orig.__doc__
del _f, _orig


# --- Element refs ---------------------------------------------------------------

# Agents found elements in the raw accessibility tree and clicked by
# coordinates, so a click that landed on a cookie banner, or on whatever had
# taken the element's place, still read as success. A ref names one element of
# a snapshot. Each browser-harness call is its own process, so refs live in a
# file per session next to the daemon's log, with the tab and document they
# came from: backend node ids are only meaningful within one document.
_REF_ROLES = {
    "button", "link", "textbox", "searchbox", "combobox", "listbox", "option", "checkbox", "radio",
    "switch", "slider", "spinbutton", "tab", "menuitem", "menuitemcheckbox", "menuitemradio", "treeitem",
}
_REF_STATES = ("disabled", "checked", "selected", "expanded")
_REFS = _ipc.log_path(_KEY).with_suffix(".refs")

# Before the input: the element's centre, scrolled into view, or why a click
# there would not reach it. A listener then records whether the press did, for
# _PRESS_TAKE to read after it: the first of pointerdown and mousedown, since a
# page that cancels pointerdown (most menu buttons do) gets no mousedown, and the
# click that opened the menu was reported as a miss (25 times in December 2026).
_PRESS_POINT = r"""function () {
  if (!this.isConnected) return {error: "is no longer on the page"};
  let r = this.getBoundingClientRect();
  if (r.top < 0 || r.left < 0 || r.bottom > innerHeight || r.right > innerWidth) {
    this.scrollIntoView({block: "center", inline: "center", behavior: "instant"});
    r = this.getBoundingClientRect();
  }
  if (!r.width || !r.height || !this.checkVisibility({visibilityProperty: true})) return {error: "is hidden"};
  if (this.matches(":disabled")) return {error: "is disabled"};
  const x = r.left + r.width / 2, y = r.top + r.height / 2;
  if (x < 0 || y < 0 || x >= innerWidth || y >= innerHeight) return {error: "is outside the viewport"};
  let hit = document.elementFromPoint(x, y);
  for (let inner; hit?.shadowRoot && (inner = hit.shadowRoot.elementFromPoint(x, y)) && inner !== hit;) hit = inner;
  const mine = [this, ...(this.labels || [])];  // a click on its label reaches a field too
  const within = (n) => { for (; n; n = n.parentNode || n.host) if (mine.includes(n)) return true; return false; };
  if (!within(hit)) {
    const what = hit ? hit.localName + (hit.id ? "#" + hit.id : "") + [...hit.classList].slice(0, 2).map((c) => "." + c).join("") : "nothing";
    return {error: `is covered by <${what}> at its centre`};
  }
  const p = window.__obuPress = {hit: "none", on: (e) => { if (p.hit === "none") p.hit = e.composedPath().some((n) => mine.includes(n)); }};
  for (const t of ["pointerdown", "mousedown"]) addEventListener(t, p.on, {capture: true});
  return {x, y};
}"""
_PRESS_TAKE = """(() => {
  const p = window.__obuPress;
  if (!p) return null;
  for (const t of ["pointerdown", "mousedown"]) removeEventListener(t, p.on, {capture: true});
  delete window.__obuPress;
  return p.hit;
})()"""
_SELECT_TEXT = """function (clear) {
  if (this.select) {
    this.select();
    if (!clear) try { this.setSelectionRange(this.value.length, this.value.length); } catch {}
  } else {
    getSelection().selectAllChildren(this);
    if (!clear) getSelection().collapseToEnd();
  }
}"""
_CHANGED = """function () {
  this.dispatchEvent(new Event("input", {bubbles: true}));
  this.dispatchEvent(new Event("change", {bubbles: true}));
}"""


def _load_refs():
    try:
        return json.loads(_REFS.read_text())
    except (OSError, ValueError):
        return {}


def _document():
    return cdp("Page.getFrameTree")["frameTree"]["frame"]["loaderId"]


def _ax_value(node, field):
    return node.get(field, {}).get("value", "")


def _interactive():
    """(backend node id, role, name, AX node) of each interactive element of the page."""
    for n in cdp("Accessibility.getFullAXTree")["nodes"]:
        if not n.get("ignored") and _ax_value(n, "role") in _REF_ROLES and "backendDOMNodeId" in n:
            yield n["backendDOMNodeId"], _ax_value(n, "role"), _ax_value(n, "name"), n


def _describe(role, name, ax):
    props = {p["name"]: p["value"].get("value") for p in ax.get("properties", [])}
    value = _ax_value(ax, "value")
    return (f"{role} {json.dumps(name[:80], ensure_ascii=False)}"
            + (f" = {json.dumps(str(value)[:80], ensure_ascii=False)}" if value != "" else "")
            + "".join(f" [{s}]" for s in _REF_STATES if props.get(s) in (True, "true")))


def _controls():
    """{ref: description} of the page's interactive elements; remembers what each ref names."""
    tid, doc, old = _bh.current_tab()["targetId"], _document(), _load_refs()
    refs = old.get("refs", {}) if old.get("target") == tid else {}
    # An element that got another name gets another ref: a button that turned from
    # "Next" into "Submit" must not be clicked by the ref of "Next".
    known = {(e["node"], e["doc"], e["role"], e["name"]): r for r, e in refs.items()}
    nodes = list(_interactive())
    count = collections.Counter((role, name) for _, role, name, _ in nodes)
    n, now = old.get("next", 1), {}
    for node, role, name, ax in nodes:
        ref = known.get((node, doc, role, name))
        if not ref:  # numbers are never reused, so an old ref cannot name a new element
            ref, n = f"e{n}", n + 1
        # Refs that are not on the page now stay: click() looks at the page twice,
        # and one from before a re-render is still found by role and name.
        refs[ref] = {"node": node, "doc": doc, "role": role, "name": name, "dup": count[role, name] > 1}
        now[ref] = _describe(role, name, ax)
    kept = dict(list(refs.items())[-5000:]) | {r: refs[r] for r in now}
    _REFS.write_text(json.dumps({"target": tid, "next": n, "refs": kept}))
    return now


def snapshot():
    """The page's interactive elements, one per line: '@e3 button "Sign in"'.

    click("@e3") and fill_input("@e5", text) take these refs. A ref keeps naming
    the same element across snapshots of the page; after a re-render it is found
    again by role and name, and refused when that is no longer exactly one
    element. Refs belong to this tab: take a new snapshot after switch_tab().
    """
    return "\n".join(f"@{ref} {what}" for ref, what in _controls().items())


def _still(node, role, name):
    try:
        ax = cdp("Accessibility.getPartialAXTree", backendNodeId=node, fetchRelatives=False)["nodes"][0]
    except Exception:
        return False  # gone with its document or garbage-collected
    return not ax.get("ignored") and (_ax_value(ax, "role"), _ax_value(ax, "name")) == (role, name)


def _ref_node(ref):
    """The backend node id of the element ref names now, or an error saying why there is none."""
    key = ref.removeprefix("@")
    refs = _load_refs()
    e = refs.get("refs", {}).get(key)
    if not e:
        raise RuntimeError(f"unknown ref @{key}: take a snapshot() of this page first")
    if refs["target"] != _bh.current_tab()["targetId"]:
        raise RuntimeError(f"@{key} is from another tab: take a snapshot() of this one")
    doc = _document()
    if e["doc"] == doc and _still(e["node"], e["role"], e["name"]):
        return e["node"]
    what = f'@{key} ({e["role"]} {json.dumps(e["name"], ensure_ascii=False)}) is stale'
    if e["dup"]:
        raise RuntimeError(f"{what} and the snapshot had several such elements: take a new snapshot()")
    found = [node for node, role, name, _ in _interactive() if (role, name) == (e["role"], e["name"])]
    if len(found) != 1:
        raise RuntimeError(f"{what} and {len(found) or 'no'} such elements are on the page now: take a new snapshot()")
    e.update(node=found[0], doc=doc)
    _REFS.write_text(json.dumps(refs))
    return found[0]


def _call_on(node, function, *args):
    obj = cdp("DOM.resolveNode", backendNodeId=node)["object"]["objectId"]
    r = cdp("Runtime.callFunctionOn", objectId=obj, functionDeclaration=function, returnByValue=True,
            arguments=[{"value": a} for a in args])
    if "exceptionDetails" in r:
        raise RuntimeError(r["exceptionDetails"].get("exception", {}).get("description") or r["exceptionDetails"]["text"])
    return r["result"].get("value")


def _press(ref, node):
    """Click the element; True if the page answered with a dialog."""
    at = _call_on(node, _PRESS_POINT)
    if "error" in at:
        raise RuntimeError(f"{ref} {at['error']}; nothing was clicked")
    click_at_xy(at["x"], at["y"])
    if _dialog():
        return True
    try:
        landed = _orig_cdp("Runtime.evaluate", expression=_PRESS_TAKE, returnByValue=True)["result"].get("value")
    except Exception:
        landed = None  # the click navigated away
    if landed is False:
        raise RuntimeError(f"the click at ({at['x']:.0f}, {at['y']:.0f}) landed on another element, not {ref}")
    if landed == "none":
        raise RuntimeError(f"the click at ({at['x']:.0f}, {at['y']:.0f}) was sent, but the page saw no press: "
                           f"look at the page before clicking {ref} again")


_CLICK_SETTLE = 0.6  # seconds a click gets to show an effect; slower ones are for wait_for()


def _page_state():
    """What tells cheaply that a page is changing; reading its controls takes 1 s on a page with 3,000."""
    return _page_js("""({url: location.href, doc: performance.timeOrigin, text: document.body?.innerText ?? '',
                         size: document.documentElement.outerHTML.length})""")


def _look(page):
    """What a click can change: the document, its address, its controls and its lines of text."""
    lines = dict.fromkeys(line.strip() for line in page["text"].splitlines() if line.strip())
    return {"doc": page["doc"], "url": page["url"], "controls": _controls(), "lines": lines}


def _report(what, page, before):
    """Print what changed since page and before, once it holds still: the look that would follow a click."""
    start, last = time.monotonic(), page
    while True:
        time.sleep(0.1)
        if dialog := _dialog():
            print(f"{what}: the page opened a dialog: {dialog}; "
                  'cdp("Page.handleJavaScriptDialog", accept=True or False) answers it')
            return
        waited = time.monotonic() - start
        try:
            state = _page_state()
            if state == last and (state != page or waited > _CLICK_SETTLE) or waited > 2:
                now = _look(state)
                if now != before or waited > _CLICK_SETTLE:
                    break
            last = state
        except RuntimeError as e:
            if str(e).startswith(_TAB_LOST):
                raise RuntimeError(f"{str(e).split(':')[0]}: the click was sent, then its tab was lost. "
                                   "Open another with new_tab().") from None
            if waited > 5:
                print(f"{what}: the page is still loading")
                return
            last = None  # between two pages
    if now == before:
        print(f"{what}: nothing changed within {_CLICK_SETTLE:g} s")
        return
    if now["doc"] != before["doc"]:
        print(f"{what}: now at {now['url']}, {len(now['controls'])} controls")
        return
    old, new = before["controls"], now["controls"]
    controls = [f"  {'~' if r in old else '+'} @{r} {d}" for r, d in new.items() if old.get(r) != d]
    named = " ".join(new.values())
    text = [f"  text: {t[:120]}" for t in now["lines"] if t not in before["lines"] and t[:80] not in named]
    gone = len(old.keys() - new.keys())
    print(f"{what}:" + (f" now at {now['url']}" if now["url"] != before["url"] else ""))
    print("\n".join(controls[:12] + text[:5]
                    + ([f"  … {len(controls) - 12} more: snapshot()"] if len(controls) > 12 else [])
                    + ([f"  {gone} controls gone"] if gone else [])))


def click(ref, report=True):
    """Click an element of snapshot() by its ref, "@e3", and print what that changed
    on the page: new controls with their refs, changed ones, new text, a new address.

    Raises instead of clicking when the element is hidden, disabled or covered
    (a dialog, a banner), or when the ref no longer names one element, and when
    the press did not reach it. report=False skips the look at the page.
    """
    node = _ref_node(ref)
    if not report:
        _press(ref, node)
        return
    e = _load_refs()["refs"][ref.removeprefix("@")]
    page = _page_state()
    before = _look(page)
    if not _press(ref, node):
        _report(f'click {ref} {e["role"]} {json.dumps(e["name"][:80], ensure_ascii=False)}', page, before)


_fill_input = _bh.fill_input


def fill_input(selector, text, clear_first=True, timeout=0.0):
    if not selector.startswith("@"):
        return _fill_input(selector, text, clear_first=clear_first, timeout=timeout)
    node = _ref_node(selector)
    if _press(selector, node):  # focuses it, with click()'s checks
        raise RuntimeError(f"nothing was typed into {selector}: clicking it opened a dialog")
    _call_on(node, _SELECT_TEXT, clear_first)
    if clear_first:
        press_key("Backspace")
    for ch in text:
        press_key(ch)
    _call_on(node, _CHANGED)


fill_input.__doc__ = _fill_input.__doc__ + '\n    selector may be a ref from snapshot(), "@e5": clicked, then typed into.\n'


# --- Tab status ----------------------------------------------------------------

_STATUSES = ("deliverable", "handoff", None)
_HERE = object()  # no target given: the current tab


def mark_tab(status, target=_HERE):
    """Mark a tab as held for the user, so close_session() and the reaper leave it open.

    status: "deliverable" (a result the user should look at),
            "handoff" (the user has to act here, e.g. log in or approve; the
            tab is brought to the front, since the user has to go there anyway),
            None (clear). target: a target id or tab dict; default the current tab.
    Returns False if the session-groups extension is not loaded.
    """
    if target is not _HERE and (target in ("deliverable", "handoff") or status not in _STATUSES):
        status, target = target, status  # upstream's order, mark_tab(tab, mark), its tab None for the current one
    if status not in _STATUSES:
        raise ValueError('status must be "deliverable", "handoff" or None')
    target_id = _bh.current_tab()["targetId"] if target in (None, _HERE) else _bh._target_id(target)
    # First the daemon, which refuses a tab that is not this session's. It keeps the
    # mark too: when the reaper has it release an ended session's tabs, it closes the
    # unmarked ones that session opened, a result among them once (2026-10-16).
    _bh._send({"meta": "mark_tab", "target_id": target_id, "mark": status})
    for wait in (1, 0):  # once more if the extension was just being reloaded
        try:
            r = _call_groups_worker("bhMarkTab", target_id, status, wake=True)
        except Exception:
            r = None
        if r:
            break
        time.sleep(wait)
    ok = bool(r) and "error" not in r
    if ok and status == "handoff":
        # Agents called activate_tab() themselves for exactly this in 14 of 95
        # sessions, against the rule that nothing takes the screen.
        _bh.activate_tab(target_id)
    return ok


def close_session():
    """Close this session's tabs when its browser work is done; Chrome drops the group with them.

    Tabs marked with mark_tab() stay open for the user, in their group. Other
    sessions' tabs are never touched. Returns {"closed": n, "kept": n}, or None
    if the session-groups extension is not loaded.
    """
    try:
        r = _call_groups_worker("bhCloseSession", _KEY, wake=True)
        return r if r and "error" not in r else None
    except Exception:
        return None


# Upstream's name for the same thing, in its interaction-skills/tabs.md.
release_tabs = close_session
