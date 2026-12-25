"""open-browser-use reap — clean up after agent sessions that have ended: free
their tabs and close their tab groups in the agent Chrome.
Run in the background by bin/browser-harness (at most every 10 minutes); safe
to run by hand.

Nothing says that a session (BH_OWNER = cc-<id>/cx-<id>, see
bin/browser-harness) has ended. It is read from the agents' own records, two
signals for Claude Code so neither alone can close a live session's tabs:

  cc-<id>  no running claude process has this session (~/.claude/sessions/
           <pid>.json) and its transcript is untouched for an hour
  cx-<id>  its Codex rollout is untouched for a day
  other    (named by hand, "default") no browser-harness call for a day

The daemon that serves every session is asked to release an ended one's tabs:
other sessions may take them, and the unmarked ones the session opened itself
(its first, ungrouped tab among them) close. That daemon stays. One with a
session's name is from before v0.3.0 or drives a browser of its own (BU_CDP_URL,
cloud), and is stopped through browser-harness's own shutdown
(admin.restart_daemon), which also stops a cloud browser if it holds one.

Tab groups: agents are asked to call close_session() when done, but only
some do, and the tabs it keeps for the user (mark_tab) were never closed:
2026-10-13 the agent Chrome held groups of sessions ended 16 hours before.
So an ended session's group is closed here too (the extension's
bhReapSession), unmarked tabs at once and marked ones a day after the end.
Tabs outside our groups (Codex's own @Chrome groups, ungrouped tabs) have no
owner to read and are left alone.

A session that is left open never ends: 2026-11-26 a group last used 25 hours
before was still there, its Claude Code session idle in a terminal. So a
session that has not run browser-harness for two hours gets close_session()
called for it (bhCloseSession): unmarked tabs close, marked ones and the
session's name stay, and the daemon is told nothing, so its next call raises
tab-closed instead of acting on a blank page. agent_helpers.py records each call
as the modification time of the session's log file.

With tabs closing by themselves, a profile's window would close with its last
group, and the profile with it. So each profile keeps one tab outside every
group.
"""
import glob, json, os, re, sys, time, urllib.request
from browser_harness import _ipc as ipc
from browser_harness.admin import _pid_number, restart_daemon

HOME = os.path.expanduser("~")
HOUR, DAY = 3600, 86400
END = {"cc": HOUR, "cx": DAY}  # idle time after which a session counts as ended
UNUSED = 2 * HOUR  # without a browser-harness call, after which a running session's tabs are closed
SHARED = re.compile(r"obu-\d+|default")  # daemons that serve every session: the agent Chrome's, by port, and the everyday Chrome's
now = time.time()


def alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except PermissionError:  # Codex's sandbox: it runs, we may not signal it
        return True
    except (OSError, OverflowError):
        return False


def newest(pattern):
    return max((os.path.getmtime(p) for p in glob.glob(pattern)), default=0)


live_claude = set()
for f in glob.glob(f"{HOME}/.claude/sessions/*.json"):
    try:
        pid = int(os.path.basename(f)[:-5])
        sid = json.load(open(f)).get("sessionId") or ""
    except (ValueError, OSError, json.JSONDecodeError):
        continue
    if sid and alive(pid):
        live_claude.add(sid.split("-")[0])


def idle(name):
    """Seconds since the session was last active; None while it is running."""
    kind, _, sid = name.partition("-")
    if kind == "cc" and sid:
        return None if sid in live_claude else now - newest(f"{HOME}/.claude/projects/*/{sid}*.jsonl")
    if kind == "cx" and sid:
        return now - newest(f"{HOME}/.codex/sessions/*/*/*/rollout-*-{sid}*.jsonl")
    return unused(name)


def ended(name, grace=0):
    age = idle(name)
    return age is not None and age > END.get(name.split("-")[0], DAY) + grace


def release(daemon, session):
    """Have the daemon let go of the session's tabs and close the unmarked ones it opened."""
    try:
        c, token = ipc.connect(daemon, timeout=2)
        try:
            c.settimeout(10)
            ipc.request(c, token, {"meta": "release_tabs", "owner": session})
        finally:
            c.close()
    except Exception:
        pass  # gone, or a daemon from before the owner protocol


def unused(name):
    """Seconds since the session's last browser-harness call; no record means over
    a week, since logs are removed only after that (below)."""
    try:
        return now - os.path.getmtime(ipc.log_path(name))
    except OSError:
        return float("inf")


def held(daemon):
    """Each session's tabs, which the daemon writes down at every change."""
    try:
        return {session: o["tabs"] for session, o in json.loads(ipc.state_path(daemon).read_text()).items()}
    except (OSError, ValueError):
        return {}


me = os.environ.get("BH_OWNER")
names = sorted(os.path.basename(f)[len("bu-"):-len(".pid")] for f in glob.glob(str(ipc._RUNTIME / "bu-*.pid")))


def in_shared():
    """The tabs held in daemons that serve every session, running or not."""
    files = (f.name[len("bu-"):-len(".owners.json")] for f in ipc._RUNTIME.glob("bu-*.owners.json"))
    return {t for name in files if SHARED.fullmatch(name) for tabs in held(name).values() for t in tabs}


moved = in_shared()  # before any is released below

for name in names:
    if SHARED.fullmatch(name):
        for session in held(name):
            if session != me and ended(session):
                release(name, session)
        continue
    if name == me:
        continue
    # Upstream's own reader: ours took the file for a bare number, and once it
    # held JSON no daemon was ever stopped (found 2026-12-25).
    pid = _pid_number(ipc.pid_path(name))
    if not ended(name) and (pid is None or alive(pid)):
        continue
    try:
        # Not tabs that went on to the shared daemon: this one knows neither their marks there nor who has them now.
        if (moved | in_shared()).isdisjoint(t for tabs in held(name).values() for t in tabs):
            release(name, name)
        restart_daemon(name)  # also clears the endpoint and pid file of a dead one
    except Exception as e:
        print(f"reap: {name}: {e}", file=sys.stderr)
        continue
    # The daemon keeps its tabs in this file and takes them back when it starts
    # again; they are free now, and another session may take them.
    ipc.state_path(name).unlink(missing_ok=True)
    print(f"reap: {name}: " + ("still running" if pid and alive(pid) else "stopped"))

# Files named after a session or daemon that nothing removes: 870 on 2026-12-25,
# from three weeks of one daemon per session.
for f in {*ipc._TMP.glob("bu-*.*"), *ipc._RUNTIME.glob("bu-*.*")}:
    name = f.name[len("bu-"):].split(".")[0]
    if name == me or SHARED.fullmatch(name):  # may be starting now, holding its .spawnlock
        continue
    try:
        # A cloud browser's marker keeps its name from falling back to the local Chrome.
        if not ipc.pid_path(name).exists() and now - f.stat().st_mtime > 7 * DAY and \
                not (f.suffix == ".remote" and "cloud" in f.read_text()):
            f.unlink()
    except FileNotFoundError:  # a daemon's temporary file
        pass


# --- tab groups of ended sessions ---------------------------------------------
# Talks CDP to the agent Chrome directly (no daemon); never launches Chrome.
SW = "/bh_session_groups_sw.js"


def reap_groups():
    port = os.environ.get("OBU_PORT", "9333")
    try:
        ws_url = json.load(urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2))["webSocketDebuggerUrl"]
    except Exception:
        return  # agent Chrome not running
    from websockets.sync.client import connect

    with connect(ws_url, max_size=None, open_timeout=5) as ws:
        ids = iter(range(1, 1 << 30))

        def cdp(method, session=None, **params):
            i = next(ids)
            ws.send(json.dumps({"id": i, "method": method, "params": params, **({"sessionId": session} if session else {})}))
            while True:
                msg = json.loads(ws.recv(timeout=10))
                if msg.get("id") == i:
                    if "error" in msg:
                        raise RuntimeError(f"{method}: {msg['error']}")
                    return msg["result"]

        def workers():  # one per Chrome profile that has the extension
            infos = cdp("Target.getTargets")["targetInfos"]
            return [t for t in infos if t["type"] == "service_worker" and t["url"].endswith(SW)]

        found = workers()
        if not found:  # an older worker sleeps when idle: opening a tab wakes it (tabs.onCreated)
            waker = cdp("Target.createTarget", url="about:blank", background=True)["targetId"]
            try:
                for _ in range(20):
                    time.sleep(0.1)
                    if found := workers():
                        break
            finally:
                cdp("Target.closeTarget", targetId=waker)
        if not found:
            print("reap: groups: extension not found", file=sys.stderr)
        for sw in found:
            try:
                session = cdp("Target.attachToTarget", targetId=sw["targetId"], flatten=True)["sessionId"]

                def ev(expr):
                    r = cdp("Runtime.evaluate", session, expression=expr, awaitPromise=True, returnByValue=True)
                    if "exceptionDetails" in r:
                        raise RuntimeError(r["exceptionDetails"].get("text"))
                    return r["result"].get("value")

                try:
                    # Closing a profile's last tab closes its window and unloads the
                    # profile (docs/profiles.md). What is closed below is in a group,
                    # so one tab outside every group keeps the window.
                    ev("chrome.tabs.query({groupId: chrome.tabGroups.TAB_GROUP_ID_NONE})"
                       ".then((free) => free.length || chrome.tabs.create({active: false})).then(() => 0, () => 0)")
                    for key in ev("bhSessionKeys()") or []:
                        if key == me:
                            continue
                        if ended(key):
                            r = ev(f"bhReapSession({json.dumps(key)}, {json.dumps(ended(key, DAY))})")
                        elif unused(key) > UNUSED:
                            r = ev(f"bhCloseSession({json.dumps(key)})")
                        else:
                            continue
                        if r and r.get("closed"):
                            print(f"reap: {key}: closed {r['closed']} tab(s), kept {r['kept']}")
                finally:
                    cdp("Target.detachFromTarget", sessionId=session)
            except Exception as e:  # one profile's trouble must not stop the others
                print(f"reap: groups: {sw['browserContextId'][:8]}: {e}", file=sys.stderr)


try:
    reap_groups()
except Exception as e:
    print(f"reap: groups: {e}", file=sys.stderr)
