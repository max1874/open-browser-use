<img src="docs/icon/icon.png" width="96" alt="">

# open-browser-use

Open Browser Use lets several coding agents share one real, logged-in browser on
your Mac at the same time, in the background, without ever taking your screen.

<img src="docs/demo.gif" width="800" alt="Three agent sessions open tabs in their own coloured groups of one Chrome, one of them clicks through a menu, and two close their tabs again, while an editor stays in front and is typed in">

Drawn from what three scripted sessions called and printed in one run (Chrome 159, 2026-12-25).

It is a thin layer on top of [browser-use/browser-harness](https://github.com/browser-use/browser-harness).
browser-harness gives an agent direct control of Chrome over the DevTools
Protocol. This repository makes that safe to leave running all day for Claude
Code, Codex and their sub-agents:

| Problem | What happens here |
|---|---|
| Agents drive the tab you are reading | One dedicated Chrome on its own profile and port; your everyday browser is never touched |
| Two sessions fight over one tab | Each agent session gets its own tabs, derived from the session id, with no flag to remember; another session's tabs are refused |
| Background clicks silently do nothing | Focus emulation turns a hidden tab's input back on, so clicks and key presses land without raising Chrome |
| You cannot tell whose tabs are whose | Every session's tabs share one named, coloured tab group: `🔑 Sign up for Tiingo` |
| You cannot see what the agent is doing | A glowing pointer glides to each click before it lands |
| Personal and company projects need different accounts on the same sites | Chrome profiles in the one agent Chrome, picked by the project folder, used side by side |
| Ended sessions leave tabs and processes behind | A reaper reads the agents' own session records and closes what belongs to sessions that have ended |

> Status: early. This is the public home of a setup that has run daily on one
> Mac since August 2026, on Google Chrome, and has been installed from scratch
> on a second one. See [todo.md](todo.md).

The agent Chrome, captured in the background: three sessions, each with its named
group, and the pointer of the one that just opened a menu.

<img src="docs/tabs.png" width="800" alt="A Chrome window with three coloured tab groups named Plan a week in Oslo, Check the v0.3.0 release and Fix the dropdown menu, and the agent's pointer on a menu button">

## How it fits together

```text
agent (Claude Code / Codex)
  │  browser-harness <<'PY' … PY
  ▼
bin/browser-harness            wrapper with the upstream name, so every doc and example still works
  ├─ BH_OWNER = cc-<session> / cx-<thread>      one set of tabs per session
  ├─ BU_CDP_URL = 127.0.0.1:9333                bin/open-browser-use starts the agent Chrome if needed
  └─ every 10 min: open-browser-use reap        free ended sessions' tabs, close their groups
  ▼
one browser-harness daemon for every session ──CDP──► agent Chrome (own profile, own port)
  │                                 └─ extension/  tab groups, pointer, tab marks
  ▼
agent_helpers.py               loaded by browser-harness's own extension point:
                               focus emulation, new_tab() grouping, name_session(),
                               mark_tab(), close_session(), pointer glide
```

## Install

Requires macOS, [uv](https://docs.astral.sh/uv/) and Google Chrome.

```bash
curl -fsSL https://raw.githubusercontent.com/max1874/open-browser-use/main/install.sh | sh
```

That fetches the latest release into `~/.local/share/open-browser-use/repo` and
runs its [`install.sh`](install.sh); rerun the same line to update, add
`-s -- v0.2.2` to pin a release, and check with `open-browser-use --version`.
To work on it, clone the repository and run `install.sh` from the clone; the
links then point into the clone, so a `git pull` is the update.

`install.sh` is idempotent. It installs browser-harness as a uv tool, links the
wrapper and the helpers into place, turns browser-harness's data collection off,
and copies the skill into `~/.claude/skills` (Claude Code) and `~/.agents/skills`
(Codex and other agents) when they exist. The agent Chrome starts on the first browser call.

Then, once, install the extension in the agent Chrome: open
`chrome://extensions`, turn on Developer mode, click "Load unpacked" and choose
the `extension/` folder of the installed release
(`~/.local/share/open-browser-use/repo/extension`, or your clone's). Chrome keeps it from then on. Each
[release](https://github.com/max1874/open-browser-use/releases) also carries
the extension as a zip, made by `scripts/release.sh`.

The agent Chrome is a separate profile, so it starts logged out. To sign in to a
site once, for every later session:

```bash
open -a "Google Chrome" --args --user-data-dir="$HOME/.local/share/open-browser-use/chrome"
```

Chrome deletes every cookie it cannot decrypt, so one start without access to
the keychain signs every profile out of everything. Each cold start therefore
first copies each profile's `Cookies`, `Web Data`, `Login Data` and
`Preferences` to `~/.local/share/open-browser-use/login-backups/`, keeping the
last five copies and each profile's newest one holding a Google login, and
warns when a profile's Google login has gone since the previous start. To put
the logins back, quit the agent Chrome and run `open-browser-use restore-login`:
each profile without a Google login gets its newest copy that has one.

### Personal and work logins

To keep two sets of accounts apart (a personal and a company Cloudflare, say),
add a Chrome profile to the agent Chrome, install the extension and sign in
there, and map project folders to profiles in
`~/.config/open-browser-use/profiles.json`:

```json
{ "default": "Personal", "folders": { "~/Projects/Company": "Work" } }
```

Sessions in both run at the same time, each in its own profile's windows. See
[docs/profiles.md](docs/profiles.md).

## What the agent calls

Everything browser-harness offers, plus:

```python
name_session("🧾 Download invoices")   # once, when browser work starts: names the tab group
new_tab("https://example.com")          # grouped under this session automatically
click_at_xy(x, y)                       # the pointer glides there first (OBU_CURSOR=0 to turn off)
mark_tab("handoff")                     # the user has to act here: keep it open
mark_tab("deliverable")                 # a result the user should look at: keep it open
close_session()                         # close this session's tabs, except the marked ones
print(snapshot())                       # the page's controls with refs: @e3 button "Sign in"
click("@e3"); fill_input("@e5", "hi")   # refuse a hidden, covered or changed element; click prints what it changed
wait_for("Saved", "Failed")             # until the page shows one of them; or js="…", or gone=True
```

The `/open-browser-use` skill in [skills/open-browser-use/SKILL.md](skills/open-browser-use/SKILL.md)
tells agents when to call each of these.

## Known limits

- **Chromium only.** Everything here and in browser-harness speaks the Chrome
  DevTools Protocol, and the tab groups use `chrome.tabGroups`. Firefox dropped
  CDP; Safari never had it. `OBU_CHROME_APP` can name Edge, Brave or
  Chromium, but only Google Chrome has been tested.
- **macOS only.** The launcher starts Chrome with `open -g` and no window, and
  the extension opens the first one unfocused, so Chrome never comes to the
  front ([design](docs/design.md#starting-without-taking-the-front)).
- **Codex's sandbox cannot launch Chrome.** It blocks LaunchServices, so `open`
  fails inside it. Start the agent Chrome once from a normal terminal
  (`open-browser-use start`); after that Codex connects normally.
- **Sub-agents share their parent's session id**, so they share its tabs. Give
  each browser sub-agent its own `BU_NAME`.
- **One daemon serves every session**, so when it fails they all notice: a
  killed one is replaced within a second and a hung one after 15, each session
  on its own tab, and a call cut off in the middle says so
  ([design](docs/design.md#one-daemon-for-every-session)).
- **Pages can still open tabs in front through `window.open()` or a POST
  form.** A link or GET form the agent clicks or presses Enter on that would
  open a new tab opens in the background in the session's group instead
  ([design](docs/design.md#links-and-forms-that-open-a-tab)); the other two
  are left alone, so their tab is in front, ungrouped, and raises Chrome.

## Credits

Built on [browser-use/browser-harness](https://github.com/browser-use/browser-harness)
by Browser Use, a pinned release with no patches (docs/design.md, "Upstream settings").
The skill started from browser-harness's own `SKILL.md`.

MIT licensed; see [LICENSE](LICENSE).
