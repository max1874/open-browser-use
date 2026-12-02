#!/bin/sh
# install.sh — set up (or repair) open-browser-use on this Mac. Idempotent.
#
#   1. browser-harness itself (upstream, a pinned release) as a uv tool
#   2. ~/.local/bin/{browser-harness,open-browser-use} -> this repo's bin/
#   3. agent_helpers.py (focus patch, session groups) -> browser-harness config
#   4. data collection off (telemetry, recordings, version check)
#   5. the skill, into every agent skill directory that exists
#
# Re-run after `uv tool upgrade browser-harness` (it replaces the bin/ shim)
# and after moving this repo (every link points into it).
#
# Piped from curl there is no checkout beside the script: it puts the latest release (or
# the tag given with `sh -s -- vX.Y.Z`) in ~/.local/share/open-browser-use/repo and runs
# that release's install.sh. Rerunning it is the update.
#
#   curl -fsSL https://raw.githubusercontent.com/max1874/open-browser-use/main/install.sh | sh

set -eu

case $0 in
*install.sh) ;;
*)
  url=https://github.com/max1874/open-browser-use
  tag=${1:-$(curl -fsSLI -o /dev/null -w '%{url_effective}' "$url/releases/latest")}
  tag=${tag##*/}
  case $tag in v*) ;; *) echo "install.sh: no release found" >&2; exit 1 ;; esac
  home="$HOME/.local/share/open-browser-use/repo"
  [ -d "$home/.git" ] || git clone -q "$url.git" "$home"
  git -C "$home" fetch -q --tags origin
  git -C "$home" -c advice.detachedHead=false checkout -q "$tag"
  exec "$home/install.sh"
  ;;
esac

REPO="$(cd "$(dirname "$0")" && pwd -P)"
BH_SRC="${BH_SRC:-$HOME/.local/share/browser-harness}"
BH_TOOL="$HOME/.local/share/uv/tools/browser-harness"
BIN="$HOME/.local/bin"
CONFIG="${XDG_CONFIG_HOME:-$HOME/.config}/browser-harness"

# --- 1. browser-harness ----------------------------------------------------
# Upstream, at the release this layer was last tested with. Until 2026-12-02 it
# was a fork with daemon patches that upstream has since made unnecessary
# (docs/design.md, "Upstream settings"); a clone of the fork is moved over.
BH_VERSION=v0.1.15
BH_URL=https://github.com/browser-use/browser-harness.git
[ -d "$BH_SRC/.git" ] || git clone -q "$BH_URL" "$BH_SRC"
git -C "$BH_SRC" remote set-url origin "$BH_URL"
if [ "$(git -C "$BH_SRC" describe --tags --exact-match 2>/dev/null)" != "$BH_VERSION" ] ||
   [ ! -x "$BH_TOOL/bin/browser-harness" ]; then
  git -C "$BH_SRC" fetch -q --tags origin
  git -C "$BH_SRC" -c advice.detachedHead=false checkout -q "$BH_VERSION"
  # --editable: the interaction skills linked below come from the same checkout.
  uv tool install -q --python 3.12 --editable "$BH_SRC" --reinstall
  # A running daemon from before 0.1.14 is left alone: the new client refuses
  # it with daemon-outdated (nothing sent, run --reload), where stopping it here
  # would give its session's next call a fresh blank tab without a word.
fi
# Agents get tools as a command and a skill, never an MCP server, and this one
# would skip the wrapper (no agent Chrome, owner or offline switch).
rm -f "$BIN/browser-harness-mcp"

# --- 2-3. links into this repo --------------------------------------------
mkdir -p "$BIN" "$CONFIG/agent-workspace"
ln -sfn "$REPO/bin/browser-harness" "$BIN/browser-harness"
ln -sfn "$REPO/bin/open-browser-use" "$BIN/open-browser-use"
ln -sfn "$REPO/agent_helpers.py" "$CONFIG/agent-workspace/agent_helpers.py"
echo "linked: $BIN/browser-harness, $BIN/open-browser-use, agent_helpers.py -> $REPO"

# --- 4. data collection off --------------------------------------------------
# Telemetry is on by default and sends scripts and their output verbatim; the
# version check phones home on every run. A far-future fetched_at keeps it quiet.
"$BIN/browser-harness" telemetry disable >/dev/null
"$BIN/browser-harness" recordings disable >/dev/null
version=$("$BH_TOOL/bin/python3" -c "import importlib.metadata as m; print(m.version('browser-harness'))")
printf '{"tag":"%s","fetched_at":99999999999}\n' "$version" > "$CONFIG/version-cache.json"
echo "data collection: off"

# --- 5. skill -----------------------------------------------------------------
# SKILL.md is copied, never linked: Claude Code and Codex both skip a skill whose
# SKILL.md is a symlink, silently (the directory itself may be one, linked to this
# checkout; then it is already current).
for dir in ${OBU_SKILL_DIRS:-"$HOME/.claude/skills" "$HOME/.agents/skills"}; do
  [ -d "$dir" ] || continue
  if [ ! "$dir/open-browser-use" -ef "$REPO/skills/open-browser-use" ]; then
    mkdir -p "$dir/open-browser-use"
    cp "$REPO/skills/open-browser-use/SKILL.md" "$dir/open-browser-use/SKILL.md"
  fi
  ln -sfn "$BH_SRC/interaction-skills" "$dir/open-browser-use/interaction-skills"
  echo "skill: $dir/open-browser-use"
  # Until 2026-11-05 it was installed as browser-harness; remove that copy.
  if grep -qs open-browser-use "$dir/browser-harness/SKILL.md" && [ ! -L "$dir/browser-harness" ]; then
    rm -r "$dir/browser-harness" && echo "removed: $dir/browser-harness (renamed)"
  fi
done

echo
echo "Once, in the agent Chrome: chrome://extensions → Developer mode → Load unpacked → $REPO/extension"
