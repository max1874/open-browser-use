# Design

Three constraints decide everything else:

1. **Never touch the user's browser.** Agents get their own Chrome: its own
   `--user-data-dir`, its own CDP port (9333), its own process.
2. **Never take the user's screen.** Chrome is started with `open -g` and no
   window (below), tabs are attached without being selected, and nothing calls
   `activate_tab()` on its own.
3. **Keep logins across sessions.** The profile lives in a fixed directory
   (`~/.local/share/open-browser-use/chrome`) and the browser stays up between sessions.

## Starting without taking the front

`open -g` does not keep Chrome in the background: Chrome activates itself when
it opens a window while it has none. Measured on Chrome 157, 2026-11-11, by
sampling the frontmost app every 0.1 s:

| Window opened by | Chrome in front |
|---|---|
| the startup window, `open -g` | 1.5–2 s |
| the startup window, `open -g -j` (hidden) | 0.5 s |
| `Target.createTarget`, no window yet, even `newWindow` + `background` | 1.5 s |
| the extension, `chrome.windows.create({focused: false})` | never |
| a background tab when a window exists | never |

So `open-browser-use start` launches with `--silent-launch` and has the
extension's worker, which runs without a window, open the first one unfocused
before any daemon asks CDP for a tab. It does the same when Chrome is up but the
user has closed every window, loading the profile again first when its worker
ended with its last window (docs/profiles.md). Without the extension the
daemon's first tab still raises Chrome once, and `new_tab()` and `goto_url()`
stop with how to install it.

## The wrapper keeps the upstream name

Without help every local session runs as `default`: they all drive the same tab,
and that daemon attaches to whatever Chrome it finds, the user's.

`bin/browser-harness` sits where uv puts the real launcher and `exec`s it after
setting three variables:

- `BH_OWNER` from the agent's own session id: `CLAUDE_CODE_SESSION_ID` gives
  `cc-<first segment>`, `CODEX_THREAD_ID` gives `cx-<first segment>`. A
  sub-agent, which has its parent's id, names itself with `BU_NAME=sub-<task>`.
- `BU_CDP_URL` pointing at the agent Chrome, after `open-browser-use start` has made
  sure it is running.
- `BU_NAME=obu-<port>`, the one daemon attached to it (below).

It also sets what upstream would otherwise get wrong for us:

- `BH_OWNER_IDLE` to a day. After half an hour without a call upstream lets
  other owners take a session's tabs, among them one that waits for the user to
  log in.
- `BH_TAB_MARKER=0`: upstream writes 🐴, the session's name and a mark emoji
  into the page title, so anything reading titles reads them too.
- `BROWSER_USE_OFFLINE=1` (see Data collection).

A caller that names another browser (`BU_CDP_URL`, `BU_CDP_WS`, a cloud
browser's id, or the name of its daemon) gets a daemon of its own for it. The
everyday Chrome (`OBU_USE_DEFAULT_CHROME`) is left to upstream's `default` daemon,
since each connection there asks the user to Allow it.

It keeps the name `browser-harness` on purpose. Every upstream document and
example says `browser-harness`; a wrapper called anything else is one an agent
copying an example will bypass. Anything that depends on an agent remembering a
flag fails the first time it forgets.

## One daemon for every session

Until v0.3.0 each session had a daemon of its own. On 2026-12-25 there were 19,
425 MB together, and since each knew only its own session, the tab lock, the
marks and the stopping of daemons were a second bookkeeping of ours beside
upstream's. When its pid files changed format, ours saw no session at all and
restarted Chrome under three (Restarting the shared Chrome).

Upstream's daemon has kept owners apart since 0.1.14: a tab belongs to one owner,
each owner has its own current tab, events and dialog, and all of it is written
to `bu-<name>.owners.json` at every change, from which the next daemon takes it
back. So one daemon serves them all, and that file is what the restart guard
and the reaper read.

What one daemon for all adds is that its failures reach everyone:

- **It dies in the middle of a script.** Upstream makes sure of a daemon only
  as a script starts. `_send()` in `agent_helpers.py` starts another when the
  connection is refused, which means nothing was sent. When it broke off before
  the answer, upstream returned an empty result, as if all were well; that is
  now the error `daemon-restarted`.
- **It hangs.** Upstream takes a daemon that runs and answers nothing for one
  still starting, and every call waited a minute and failed. The helpers give it
  a minute from its start, and after that kill it when it is silent for 15 s.
- **It is replaced again and again.** A daemon that starts writes the file before
  it has the last tab's mark, so the one after it did not know that mark, and the
  reaper could have closed a tab kept for the user. The script that starts a
  daemon has it write the file once more.
- **Two sessions restart it at once** (`--reload`, or both find that Chrome does not
  answer). Upstream's restart ends by removing the socket and pid file of
  whichever daemon there is by then; one just started by the other session ran
  on unreachable. It also waits up to 15 s for a daemon with requests under way.
  Ours takes the lock that starting one takes, and kills only the process it
  found when the script began. Codex's `workspace-write` sandbox allows neither
  `ps` nor signals: there the daemon is asked to stop, and a hung one waits for a
  session outside the sandbox.

Measured on Chrome 159, 2026-12-25, on a second agent Chrome with two profiles:

| | |
|---|---|
| 12 sessions in two profiles at once, 12 clicks each | 144 of 144 landed, each in its own tab |
| A click while five sessions each pull 20 MB results and full-page screenshots | median 23 ms, against 24 ms with a daemon per session |
| `kill -9`, twice, under six scripts clicking all the time | 204 of 204 clicks counted, 0.3 s at most, 2 calls `daemon-restarted` |
| five `--reload` in 13 s under six scripts | 0.5 s at most, 3 calls `daemon-restarted`, one daemon left; with upstream's restart, two |
| a frozen daemon, four sessions calling | each back on its tab after 17 s |
| Chrome frozen for 12 s | calls time out after 5 s and go on when it answers |

An `alert()` in one session's tab does not hold up the others, and a download is
reported only to the session whose tab started it. `Browser.setDownloadBehavior`
is Chrome's, not a session's, as it was.

## Background input: focus emulation

CDP's `Input.dispatchMouseEvent` and `Input.dispatchKeyEvent` silently do
nothing when the target tab is not the selected tab of its window, or the window
is covered. No error; no event reaches the page. `Runtime.evaluate` and
`Input.insertText` keep working, which makes the failure look like a page bug.

The variable is the page's `visibilityState`, not macOS focus.
`Emulation.setFocusEmulationEnabled` flips it to `visible` for one CDP session
and restores trusted input without selecting the tab or raising the window.
Measured on Chrome 151, hidden tab:

```text
before   visibilityState=hidden    click events []                 press_key ''
after    visibilityState=visible   click events ["trusted=true"]   press_key 'Q'
```

`agent_helpers.py` arms it lazily on the first `cdp()` call (the daemon does not
exist yet when the helpers load), and disarms after `new_tab()`, `switch_tab()`
and `ensure_real_tab()`, because attaching to another target starts a new CDP
session and the setting belongs to the session.

The daemon also attaches on its own when its CDP session drops, and the
helpers are not told. When it still moved to a replacement tab after its tab
closed, the page read `hidden` after `close_session()` and `new_tab()`, and
every click did nothing (Chrome 157, 2026-11-17). So `click_at_xy()`,
`press_key()` and `scroll()` read `visibilityState` before the input, in the
same evaluation as the guard below, and re-arm when it is `hidden`.

Two traps found while testing this:

- **A broken helpers symlink disables the patch silently**: browser-harness
  skips a missing helpers file without a word. The wrapper warns when the link
  is dangling.
- **A live daemon hides the breakage.** The setting lives on the daemon's
  existing CDP session, so with the patch gone, clicks keep working until the
  daemon restarts. Test any load-time patch after restarting the daemon.

## Tab groups through an extension

CDP has no tab-group API, and `chrome.tabs` does not know CDP target ids. The
extension in `extension/` bridges them with `chrome.debugger.getTargets()`,
which lists both ids without attaching, so Chrome shows no "is debugging this
browser" bar.

`agent_helpers.py` reaches the extension's service worker as a CDP target and
calls functions on it with `Runtime.evaluate`: `bhGroup` after every
`new_tab()`, `bhNameSession`, `bhMarkTab`, `bhCloseSession`. The worker keeps
each session's group id and title in `chrome.storage.local`, so a group that
closed and comes back gets its name back. Tab marks live in
`chrome.storage.session` and survive navigation but not a Chrome restart.

Details that cost a debugging session each:

- **The worker sleeps.** It registers `tabs.onCreated`, so opening a tab wakes
  it; calls that do not open one open and close a background `about:blank`.
- **A reloaded extension can keep running its old worker script.** The worker
  publishes `self.bhApi`; the helpers compare it with their own `_GROUPS_API`
  and reload the extension on a mismatch, carrying the tab marks across.
  Change a worker function, bump both numbers.
- **Installed by hand, once per profile.** Branded Chrome ignores
  `--load-extension` since 137. CDP `Extensions.loadUnpacked` needs
  `--enable-unsafe-extension-debugging` and the extension is gone at the next
  launch; loaded that way and re-loaded on every call, it twice went missing
  from a running Chrome. chrome://extensions → "Load unpacked" persists across
  restarts without any flag (Chrome 156, 2026-11-04) and is the only install
  path. It cannot be scripted: a synthetic CDP drop reaches the page but not
  the browser ("No dragged path"), and `developerPrivate.loadDirectory` crashed
  Chrome. `open-browser-use` reads the profile's Secure Preferences before a
  cold start and says so when the extension is missing. Nobody read that line
  (2026-11-28: Chrome 158 had removed the extension from every profile, and
  agents went on in ungrouped tabs), so since 2026-12-27 an agent's first
  `new_tab()` or `goto_url()` fails with it instead.
- **Group colour** is a hash of `BU_NAME`, so a session keeps its colour.

## Links and forms that open a tab

A `target="_blank"` link clicked by the agent opens its tab in front, and Chrome
activates the window for it, which raises the agent Chrome over the user's
work. It happened on 2026-11-17 with a Taobao link: the new page became the
selected tab. Once the page has asked for the tab, neither CDP nor the
extension can stop the activation; `chrome.tabs.onCreated` comes after it.

So `click_at_xy()`, `press_key()` and `scroll()` put one-shot `click` and
`submit` listeners on the page for the length of the input. A link, or a GET
form (its `target`, or the submit button's `formtarget`), that would open a new
browsing context and that no page handler has already taken
(`defaultPrevented`) is cancelled and opened by the helpers instead, a form as
its action URL with the fields as the query: a background tab from the
extension (`bhOpenTab`), navigated with the referrer a click would have sent
(`strict-origin-when-cross-origin`, none for `rel=noreferrer`), and grouped
with the session. The daemon stays on the page that was clicked, as it did
before, and the call prints the new tab's target id for `switch_tab()`.
Measured on Chrome 157, 2026-11-17, sampling the frontmost app every 0.1 s: a
click on the link, an Enter on it, a click on a GET form's submit button and an
Enter in its field each gave an inactive tab in the session's group with
`document.referrer` set, and the agent Chrome never came to the front. Without
the guard the form raised Chrome, as do `window.open()` from a click handler
and a popup window.

Left alone, so still in front: POST forms (`Page.navigate` cannot carry their
body), `window.open()`, whose caller may use the window it returns, and clicks
inside cross-origin iframes (the listeners are on the top page). Also left
alone: links with `rel=opener` or `download`, and targets naming a frame on the
page. `el.click()` from `js()` on such a link opens nothing at all: without a
user gesture the popup blocker takes it.

The same run checked what else a click can start: a file chooser,
`showOpenFilePicker()`, fullscreen, print, `alert()`, WebAuthn, notification
and location prompts, an external protocol, a download, picture-in-picture,
`window.focus()` and Cmd+N / Cmd+T key events. None brought the unfocused agent
Chrome to the front. `print()` and `alert()` do block the page, so later
`js()` calls time out until the dialog is gone.

## The tab lock

Every session's tabs live in one Chrome, and `switch_tab()`, `js(target_id=)`,
`close_tab()`, `activate_tab()` and `mark_tab()` take any target id. The daemon
refuses one that another session holds with `tab-taken`. A session holds the
tabs it opened or switched to, and those they opened; the user's own are open to
anyone. Until v0.3.0 the lock was ours, by tab group, as the daemons did not know
of each other. Tab groups still count for a session with a daemon of its own
from before v0.3.0: the shared daemon does not know its tabs, so the helpers
refuse them while that daemon runs.

A tab changes hands one way: its session lets go of it. The reaper has the
daemon release an ended session's tabs. A session that called `close_session()`
keeps those it marked for the user until another one wants them: the daemon
does not know that it is done, the extension does (`bhOwner`), so the helpers
then have the daemon release them first, unless that session has unmarked tabs
too: then it is at work again, perhaps in another profile. Upstream releases all of a
session's tabs or none, so its other kept tabs become free with the one that is
wanted; they stay open. Either way the tab moves to the group of
the session that takes it, so its `close_session()` and the reaper treat it as
that session's. There is no way to take a tab from a running session and no
override: an agent would reach for it at the first refusal, and a second session
rarely needs the tab itself, since logins belong to the profile and a tab of its
own has them.

**A closed tab is reported, not replaced.** When its tab closed, the daemon
used to attach to its own first tab or a new blank one and run the call there,
so a click meant for a closed tab landed on another page and returned
normally. Measured with browser-harness 0.1.13, Chrome 157, 2026-11-19:
`close_tab()` then `click_at_xy(10, 10)` returned, and `current_tab()` was a new
`about:blank`. A fork patch answered `tab_gone` until then; since 0.1.14
upstream answers the next call with `tab-closed: … Nothing was sent`, and the
call after that gets a new blank tab of the session's own, never another page
(0.1.15, Chrome 158, 2026-12-02). Switching to a closed tab gives `tab-closed`
too.

Said once, the word goes to whichever call comes first, and the helpers make
calls of their own before the agent's: arming focus emulation, the input guard,
the pointer. Each of those swallowed errors, so on 2026-12-02 a tab closed from
outside was followed by a call that returned `about:blank`. They now go through
`_aside()`, which passes a lost tab on and swallows the rest, timeouts included
(a page held by `alert()` does not answer).

Measured on Chrome 159, 2026-12-25, two sessions in different profiles: B's
`switch_tab`, `js(target_id=)`, `close_tab`, `activate_tab` and `mark_tab` on A's tab
each raised `tab-taken`; after A's `close_session()` a third session took the
tab A had kept, and A was then refused. A's call after its current tab closed
raised `tab-closed`.

Not copied from agent-browser's `--pin-tab`: the lock is always on rather than
a flag, since anything that depends on an agent remembering a flag fails the
first time it forgets; it covers all of the session's tabs rather than one
pinned tab; and a `tab-closed` error carries no last URL for recovery.

## Element refs

Agents found elements in `Accessibility.getFullAXTree` and clicked by
coordinates, so a click on whatever covered the element (a cookie banner, a
dialog) or had taken its place after a re-render still returned normally.

`snapshot()` lists the page's interactive elements, those with an ARIA widget
role, one per line with a ref: `@e3 button "Sign in"`, plus a field's value
and `[disabled]`, `[checked]`, `[selected]` or `[expanded]`. `click(ref)` and
`fill_input(ref, text)` act on them. Each `browser-harness` call is its own
process, so the refs live in a file per session (`bu-<session>.refs`, removed
by the reaper after a week), recording the tab, the
document (its loader id), the backend node id, role and name of each.

A ref keeps naming one element:

- Its node is used while it is in the same document and still has the role and
  name of the snapshot; a framework can reuse a node for other content. Node
  ids from another document are never used.
- Otherwise it is found again by role and name, and refused when that matches
  no element or several, or when the snapshot itself had several; a new
  snapshot is the answer. Refs are numbered once per session, so an old ref can
  never name a new element, and the same node keeps its ref across snapshots.
- Before the press, the element is scrolled into view and its centre is hit
  tested: hidden, zero-sized, disabled, outside the viewport or covered by
  another element (its label counts as the element) is an error and nothing is
  clicked. A listener for `pointerdown` and `mousedown`, whichever comes first,
  then confirms the press reached the element; one that landed elsewhere (a
  dialog that opened in between), or that the page never saw, is an error too.
  It listened for `mousedown` alone until 2026-12-25: a page that cancels
  `pointerdown`, as most menu buttons do, gets no `mousedown`, so 25 clicks in
  December were reported as misses, most of them on menus and drop-downs.

Measured on Chrome 157, 2026-11-19, on TodoMVC's React example in a background
tab: typing three items by ref, toggling one by ref, routing to `#/active` and
back, reloading and adding an item through a ref from before the reload all
worked; a ref to a removed checkbox (several unnamed checkboxes) was refused, a
link replaced by an identical node was found again, a link renamed in place was
refused, and a full-page overlay, a zero-sized link and a dialog that appeared
150 ms after the check each failed the click with the link not followed. A
snapshot of a long Wikipedia article was 745 lines, 24 k characters, 0.17 s.

Not copied from agent-browser's `snapshot`: the full tree with headings and
text (agents read text with `js()`), elements that are only clickable by
`cursor: pointer`, and iframes. Refs cover the top document's ARIA widgets;
anything else is still clicked by coordinates. Its wait for animation frames
before measuring is left out too: a background tab may not run them, and an
instant `scrollIntoView` is measured at once.

**What a click changed.** `click(ref)` looks at the page before and after and
prints the difference: a new address, new controls with their refs, controls
whose state changed, new lines of text, or a dialog. Agents did that in a call
of their own after nearly every click, usually behind a fixed wait. It checks
every 0.1 s until the page holds still, and gives a page that does nothing 0.6 s; what
comes later is for `wait_for()`. At most 12 controls and 5 lines are printed.
Because it reads the page between two clicks, refs that are no longer on the
page are kept, so one from before a re-render is still found by role and name.
An element whose name changed gets a new ref: a script that clicks the ref of
"Next" twice must not press the "Submit" the same button has turned into.
Measured on Chrome 159, 2026-12-25: 0.35 s for a menu, 0.45 s for GitHub's Code
menu among 187 controls, 1.0 s when nothing changes, 3.9 s on a Wikipedia
article with 3,590 controls, where a snapshot alone takes 1.6 s. So while it
waits it compares only the address, the text and the size of the page, and reads
the controls once at the end; `click(ref, report=False)` skips the look.

A click that opens an `alert()` gets no answer from Chrome until the dialog is
handled, and the call that followed waited another 30 s. The helpers now ask the
daemon whether a dialog is open first, and `click()` prints it (5 s).

## Waiting

`wait_for("Saved", "Failed")` returns the first of the texts the page shows,
`wait_for(js="…")` the first truthy value, and `gone=True` waits for the
opposite. After `timeout` it raises with the address and the end of the page's
text, since a wait that only returns False lets the script go on and act on the
wrong page. It survives a navigation, and stops at once for a dialog, a lost tab
or a script that does not parse. Of 440 minutes that Claude Code sessions spent
in browser calls from 2026-12-11 to 12-25, 113 were in loops written by hand for
this and at least 81 in fixed sleeps.

## The pointer

`click_at_xy()` and `scroll()` write the target point onto `<html>` as an
attribute; the content script draws the pointer in a closed shadow root and
lets a 0.3 s CSS transition carry it there. The helper waits for the glide only
when the content script has announced itself and the point actually moved.
`capture_screenshot()` hides the pointer for the shot.

The pointer fades ten seconds after its last move. An earlier version marked the
favicon of the driven tab instead; the mark outlived the agent's turn, so it
said nothing about whether an agent was acting now, and Chrome saved every
marked icon into history as the site's real icon.

## Cleaning up after sessions

Agents call `close_session()` only when they remember to, and nothing says that
a session has ended. On one day the agent Chrome held groups from sessions that
ended 16 hours earlier.

`open-browser-use reap` (`libexec/reap.py`) runs detached from the wrapper, at most every ten minutes. A
session has ended when its agent's own records say so:

| Name | Ended when |
|---|---|
| `cc-<id>` | no running `claude` process holds the session (`~/.claude/sessions/<pid>.json`) **and** its transcript is an hour old |
| `cx-<id>` | its Codex rollout file is a day old |
| anything else | it has made no browser-harness call for a day |

Claude Code needs both signals so neither alone can end a live session. For an
ended session, unmarked tabs close at once and marked ones a day later, and the
daemon releases what it held.

A session left open in a terminal never ends by these signals: on 2026-11-26 a
group last used 25 hours earlier was still open. So the reaper also calls
`close_session()` for a running session that has made no browser-harness call
for two hours: its unmarked tabs close, its marked tabs and its name stay, and
the daemon sees them close, so a later call gets `tab-closed` and opens a new tab
rather than acting on a blank page. The last call is the modification time of
`bu-<session>.log`, which `agent_helpers.py` touches when it loads.

Closing a profile's last tab closes its window and unloads the profile
(docs/profiles.md). The reaper closes grouped tabs only, so before it does it
makes sure the profile has one tab outside every group, an empty one if need be;
that tab stays.

Closing tabs ungroups them first. A group whose window closes with it is not
deleted: Chrome keeps it, closed, in the Tab groups menu, and in Life that menu
had 101 of them by 2026-12-04, made between 10-11 and 11-30. Measured that day
on Chrome 158 against the profile's saved-group store: the last tab of a window
closed in its group left the group saved; ungrouped first, it was deleted, and so
was a group closed while its window had other tabs. Groups open when Chrome
quits are kept the same way, and nothing here runs at a quit.

## Restarting the shared Chrome

Every session's tabs live in one Chrome, so restarting it closes work in
progress. It happened: a restart to load a new extension closed another
session's login page that the user was about to use. `open-browser-use restart`
now refuses while another session has a tab open, and only `--force`, after
the user agrees, goes ahead. It quits Chrome with SIGTERM: CDP's
`Browser.close` closed the tabs and left the process, so three restarts on
2026-12-11 reported success and changed nothing (the start flag, below). Who has a tab open is read from
the daemon's owners file. It used to be read from upstream's pid files, taken
for a bare number, and when they held JSON the guard saw nobody (two restarts
under three other sessions on 2026-12-11). When it cannot be read, the restart
is refused. Browser-wide settings count the same: turning off
tab sync once closed every session's groups, because Chrome removes
account-stored groups from the device when that data type is switched off.

**Chrome must quit when macOS asks.** Until 2026-12-26 it was started with
`--no-startup-window`. Told to quit, such a Chrome closes its tabs and stays,
and on 2026-12-25 macOS cancelled a restart three times over it, 45 s each.
`--silent-launch` opens no window either and quits. Measured on Chrome 159
(a second Mac), 2026-12-26, started by `open-browser-use start` with the extension,
after two sessions had worked in it, every window had been closed and a third
had opened a tab; the quit is the one macOS sends (`NSRunningApplication.terminate`):

| Started with | After the quit | Chrome in front, start to quit |
|---|---|---|
| `--no-startup-window` | still running after 10 s (25 s in a bare Chrome) | never |
| `--silent-launch` | gone in 0.2 s | never |

Loading a profile into the running Chrome still sends `--no-startup-window`
(docs/profiles.md); that does not keep it from quitting. A page with unsaved
input does, as in any Chrome: it shows "Leave site?" and waits for the user.

**Not during a shutdown.** macOS quits Chrome early in a restart of the Mac and
cancels the restart when Chrome comes back, which a relauncher in the author's
setup caused until 2026-11-28. The wrapper starts Chrome for any agent's call,
so it could do the same. A script cannot ask whether a shutdown is under way,
but Chrome saves its files as it quits, so for two minutes after they were last
written the wrapper refuses to start it (`start --for-agent`); a plain
`open-browser-use start` goes ahead. After a crash agents wait as well, since the
files look the same. A shutdown that another app holds up for longer than two
minutes is not covered.

## Upstream settings

Until 2026-12-02 this ran on a fork of browser-harness with three daemon patches.
Upstream 0.1.14 made each of them unnecessary; measured on 0.1.15 against a
headless Chrome 158 on 2026-12-02:

| Fork patch | Upstream now |
|---|---|
| Mark the driven tab with an attribute instead of a 🐴 title prefix | Still prefixes the title, but `BH_TAB_MARKER=0` leaves it alone (set by the wrapper). The extension's pointer no longer needs the attribute: it shows while the agent's clicks move it |
| `release_target`, so a stopping daemon kept a tab handed to the user | A stopping daemon closes no tab, marked or not. The reaper sends `release_tabs` for an ended session, which closes the unmarked tabs the daemon opened for it; `mark_tab()` passes the mark to the daemon so a marked one stays. `close_session()` does not send it: releasing also clears the daemon's word that the current tab closed, and the next call would land on a blank tab |
| `tab_gone` instead of moving to another tab | `tab-closed`, above |

A fourth commit removed the MCP server; `install.sh` removes its command from
`~/.local/bin` instead, since it would bypass the wrapper.

`install.sh` pins a release (`BH_VERSION`) and moves an old clone of the fork
over to upstream. A daemon still running from the fork speaks no protocol, and
the new client refuses it with `daemon-outdated … Nothing was sent`, which says
to run `browser-harness --reload`. `install.sh` does not stop such daemons
itself, so each session is at least told its daemon is being replaced. Either
way the session loses its place: a fork daemon closes its own unmarked first
tab as it stops (often the tab `new_tab()` reused for work), and the new daemon
starts the next call on a new blank tab. The move to one daemon in v0.3.0 costs a
session its place the same way, once: its tabs stay open in its group, and
`switch_tab()` takes them again.

## Data collection

browser-harness enables telemetry by default, and its CLI events skip the
redaction its other events get: a packet capture against v0.1.9 (August 2026,
not rechecked since) showed the full script, its
stdout and every helper argument, verbatim, including a URL with a token in it.
`install.sh` turns telemetry and recordings off and stops the per-run version
check. From 0.1.14 `report_issue()` and `browser-harness feedback` send their
text to Browser Use even with telemetry off; only `BROWSER_USE_OFFLINE=1`
stops them, so the wrapper sets it.
