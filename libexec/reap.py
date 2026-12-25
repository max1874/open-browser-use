"""open-browser-use reap — clean up after agent sessions that have ended: stop their
browser-harness daemons and close their tab groups in the agent Chrome.
Run in the background by bin/browser-harness (at most every 10 minutes); safe
to run by hand.

One daemon per session (BU_NAME = cc-<id>/cx-<id>, see bin/browser-harness),
and nothing stops them when the session ends: 2026-10-12 there were 13, the
oldest a day old, each holding a CDP connection and a background tab in the
agent Chrome. Session end is read from the agents' own records, two signals
for Claude Code so neither alone can stop a live session's daemon:

  cc-<id>  no running claude process has this session (~/.claude/sessions/
           <pid>.json) and its transcript is untouched for an hour
  cx-<id>  its Codex rollout is untouched for a day
  other    (BU_NAME set by hand, "default") started over a day ago, or no
           daemon left

A daemon stopped by mistake costs little: the next browser-harness call in
that session starts a new one. The daemon is first asked to release the
session's tabs, which closes the unmarked ones it opened itself (its first,
ungrouped tab among them), then stopped through browser-harness's own shutdown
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
session's name stay, and its daemon keeps running, so its next call raises
tab-closed instead of acting on a blank page. agent_helpers.py records each call
as the modification time of the daemon's log.

With tabs closing by themselves, a profile's window would close with its last
group, and the profile's next session would bring Chrome to the front to open
it again. So each profile keeps one tab outside every group.
"""
import glob, json, os, sys, time, urllib.request
from pathlib import Path
from browser_harness import _ipc as ipc
from browser_harness.admin import _pending_pid_record, restart_daemon

HOME = os.path.expanduser("~")
HOUR, DAY = 3600, 86400
END = {"cc": HOUR, "cx": DAY}  # idle time after which a session counts as ended
UNUSED = 2 * HOUR  # without a browser-harness call, after which a running session's tabs are closed
now = time.time()


def alive(pid):
    try:
        os.kill(pid, 0)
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


def idle(name, started):
    """Seconds since the session was last active; None while it is running."""
    kind, _, sid = name.partition("-")
    if kind == "cc" and sid:
        return None if sid in live_claude else now - newest(f"{HOME}/.claude/projects/*/{sid}*.jsonl")
    if kind == "cx" and sid:
        return now - newest(f"{HOME}/.codex/sessions/*/*/*/rollout-*-{sid}*.jsonl")
    return now - started if started is not None else float("inf")


def ended(name, started, grace=0):
    age = idle(name, started)
    return age is not None and age > END.get(name.split("-")[0], DAY) + grace


def started_at(name):
    try:
        return os.path.getmtime(ipc._RUNTIME / f"bu-{name}.pid")
    except OSError:
        return None


def release(name):
    """Close the unmarked tabs the daemon opened itself (its first tab, which may
    be outside the group). bin/browser-harness makes the session's name its owner."""
    try:
        c, token = ipc.connect(name, timeout=2)
        try:
            c.settimeout(10)
            ipc.request(c, token, {"meta": "release_tabs", "owner": name})
        finally:
            c.close()
    except Exception:
        pass  # gone, or a daemon from before the owner protocol


def unused(name):
    """Seconds since the session's last browser-harness call; 0 when nothing recorded one."""
    try:
        return now - os.path.getmtime(ipc.log_path(name))
    except OSError:
        return 0


def running(name):
    """Whether the session's daemon runs, by upstream's own reader of its pid file:
    ours took the file for a bare number, and once it held JSON no daemon was
    ever stopped (found 2026-12-25)."""
    return bool(_pending_pid_record(Path(ipc._RUNTIME) / f"bu-{name}.pid")) or ipc.ping(name, timeout=1)


me = os.environ.get("BU_NAME")

for pid_file in sorted(glob.glob(str(ipc._RUNTIME / "bu-*.pid"))):
    name = os.path.basename(pid_file)[len("bu-"):-len(".pid")]
    if name == me:
        continue
    try:
        started = os.path.getmtime(pid_file)
    except OSError:
        continue
    if not ended(name, started) and running(name):
        continue
    try:
        release(name)
        restart_daemon(name)  # also clears the endpoint and pid file of a dead one
    except Exception as e:
        print(f"reap: {name}: {e}", file=sys.stderr)
        continue
    # The daemon keeps its tabs in this file and takes them back when it starts
    # again; they are free now, and another session may take them.
    ipc.state_path(name).unlink(missing_ok=True)
    print(f"reap: {name}: " + ("still running" if running(name) else "stopped"))

# Daemon logs: one per name ever used, never removed (170 on 2026-10-12), and
# the element refs agent_helpers.py keeps beside them.
for log in glob.glob(str(ipc._TMP / "bu-*.log")):
    name = os.path.basename(log)[len("bu-"):-len(".log")]
    if not os.path.exists(ipc._RUNTIME / f"bu-{name}.pid") and now - os.path.getmtime(log) > 7 * DAY:
        os.unlink(log)
        if os.path.exists(refs := log[:-len(".log")] + ".refs"):
            os.unlink(refs)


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
                    # profile, and opening it again brings Chrome to the front
                    # (docs/profiles.md). What is closed below is in a group, so one
                    # tab outside every group keeps the window.
                    ev("chrome.tabs.query({groupId: chrome.tabGroups.TAB_GROUP_ID_NONE})"
                       ".then((free) => free.length || chrome.tabs.create({active: false})).then(() => 0, () => 0)")
                    for key in ev("bhSessionKeys()") or []:
                        if key == me:
                            continue
                        started = started_at(key)
                        if ended(key, started):
                            r = ev(f"bhReapSession({json.dumps(key)}, {json.dumps(ended(key, started, DAY))})")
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
