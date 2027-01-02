#!/usr/bin/env sh
# Install the AI Development Orchestrator skill.
#
#   ./install/install.sh                     link into ~/.claude/skills/
#   ./install/install.sh --copy              copy instead of symlink
#   ./install/install.sh --project /path     into <path>/.claude/skills/
#   ./install/install.sh --codex             add an AGENTS.md pointer for Codex
#   ./install/install.sh --codex --project /path
#   ./install/install.sh --antigravity       link into ~/.gemini/config/plugins/
#   ./install/install.sh --antigravity --project /path
#                                            into <path>/.agents/plugins/
#   (--gemini is the same as --antigravity; restart Antigravity afterwards)
#
# SKILL.md is never duplicated: the Claude and Antigravity installs link (or
# copy) this checkout, and the Codex install writes a pointer to it.
set -eu

SKILL_NAME=dev-orchestra
here=$(cd -- "$(dirname -- "$0")" && pwd)
root=$(dirname -- "$here")

mode=claude
target_project=""
use_copy=0
saw_codex=0
saw_antigravity=0

while [ $# -gt 0 ]; do
  case $1 in
    --codex) mode=codex; saw_codex=1 ;;
    --claude) mode=claude ;;
    --antigravity|--gemini) mode=antigravity; saw_antigravity=1 ;;
    --copy) use_copy=1 ;;
    --project)
      shift
      [ $# -gt 0 ] || { echo "--project needs a path" >&2; exit 2; }
      target_project=$1
      ;;
    -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

if [ "$saw_codex" -eq 1 ] && [ "$saw_antigravity" -eq 1 ]; then
  echo "--antigravity and --codex cannot be combined" >&2
  exit 2
fi

# What a copy install carries: the plugin payload, not .git, tests or CI.
PAYLOAD="plugin.json skills .claude-plugin .codex-plugin README.md CONTRIBUTING.md LICENSE scripts bin"

# Written into every copy the installer makes, so that a later run can tell a
# directory it made from one it did not.
SENTINEL=.dev-orchestra-install

# The project's .git/info/exclude gets each entry below its own comment, and
# the uninstaller removes an entry only when its comment is right above it.
EXCLUDE_MARKER="# added by dev-orchestra install --antigravity"
CLAUDE_EXCLUDE_MARKER="# added by dev-orchestra install --claude"

# The pointer block tells the host how to run the CLI, so it has to name an
# interpreter this machine actually has. Distributions that ship Python 3 only
# as `python3` are common enough that a hardcoded `python` sends the agent to a
# command that is not there. A name that runs a Python older than 3.11 is
# passed over, the same as bin/dev-orchestra does.
python_cmd=python
for candidate in python3 python; do
  if command -v "$candidate" >/dev/null 2>&1 &&
    "$candidate" -c 'import sys; sys.exit(sys.version_info < (3, 11))' >/dev/null 2>&1; then
    python_cmd=$candidate
    break
  fi
done

copy_payload() {
  mkdir -p "$1"
  # First: a copy that fails half way is then still ours to replace or remove.
  printf 'Installed by install/install.sh from %s\n' "$root" > "$1/$SENTINEL"
  for item in $PAYLOAD; do
    if [ -e "$root/$item" ]; then
      cp -R "$root/$item" "$1/"
    fi
  done
}

# A full copy of a checkout, .git included, where the Claude install goes:
# what install.sh left under Git Bash, whose `ln -s` copies, before it
# checked for a link. It cannot be told from a clone, so it is explained,
# never removed.
explain_full_copy() {
  [ "$mode" = claude ] || return 0
  [ -e "$1/.git" ] && [ -f "$1/skills/$SKILL_NAME/SKILL.md" ] || return 0
  printf 'If it is a full copy of a checkout, .git included, that an earlier install.sh\n' >&2
  printf 'made under Git Bash, not a clone you work in, remove it once you have checked\n' >&2
  printf 'it holds nothing of yours:\n    rm -rf -- %s\n' "$(shell_quote "$1")" >&2
}

# $1 in single quotes, so that a printed command can be pasted as it is.
shell_quote() {
  printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"
}

# Clear the way for an install at $1, or stop. A link is removed only when it
# resolves to this checkout, a directory only when this installer wrote it
# (the sentinel is there and it is not a clone or the checkout itself), and
# anything else is left where it is.
release_destination() {
  dest=$1
  if [ -L "$dest" ]; then
    target=$(cd -P -- "$dest" 2>/dev/null && pwd) || target=""
    if [ -n "$target" ] && [ "$target" = "$(cd -P -- "$root" && pwd)" ]; then
      rm -- "$dest"
      return 0
    fi
    printf '%s is a link to %s, not to this checkout; the installer did not make it.\n' \
      "$dest" "${target:-a path that does not exist}" >&2
    printf 'Remove it by hand if it is no longer wanted:\n    rm -- %s\n' "$(shell_quote "$dest")" >&2
    exit 1
  fi
  # The checkout itself, reached by its own path or through a link above it:
  # removing it would remove the checkout, and the skill is already there.
  if [ -d "$dest" ] && [ "$(cd -P -- "$dest" 2>/dev/null && pwd)" = "$(cd -P -- "$root" && pwd)" ]; then
    printf '%s is this checkout itself; replacing it would delete the checkout.\n' "$dest" >&2
    printf 'Nothing to install: it is already in place. To link or copy it, run the installer from a checkout somewhere else.\n' >&2
    exit 1
  fi
  if [ -d "$dest" ] && [ ! -e "$dest/.git" ] && [ ! -L "$dest/.git" ]; then
    if [ -f "$dest/$SENTINEL" ]; then
      rm -rf -- "$dest"
      return 0
    fi
  fi
  if [ -e "$dest" ]; then
    printf '%s exists and the installer did not write it; it was left in place.\n' "$dest" >&2
    printf 'Remove it by hand if it is no longer wanted, then re-run.\n' >&2
    explain_full_copy "$dest"
    exit 1
  fi
}

# Entries at the checkout root that Antigravity would load along with the
# skill. install.ps1 spells out the same list.
autoload_entries() {
  for entry in hooks.json mcp_config.json plugins.json rules; do
    if [ -e "$root/$entry" ] || [ -L "$root/$entry" ]; then
      printf '%s\n' "$entry"
    fi
  done
  for entry in "$root"/agents/*.md; do
    if [ -e "$entry" ]; then
      printf 'agents/%s\n' "${entry##*/}"
    fi
  done
}

# The exclude file of the project: <project>/.git/info/exclude. Where .git is a
# file (a linked worktree, a submodule), the one in the directory it leads to.
# Prints nothing when there is none.
git_exclude_file() {
  git_dir="$target_project/.git"
  if [ -f "$git_dir" ]; then
    pointed=$(sed -n 's/^gitdir: //p' "$git_dir" | tr -d '\r')
    case $pointed in
      '') return 0 ;;
      /* | [A-Za-z]:*) git_dir=$pointed ;;
      *) git_dir="$target_project/$pointed" ;;
    esac
    if [ -f "$git_dir/commondir" ]; then
      pointed=$(tr -d '\r' < "$git_dir/commondir")
      case $pointed in
        /* | [A-Za-z]:*) git_dir=$pointed ;;
        *) git_dir="$git_dir/$pointed" ;;
      esac
    fi
  fi
  [ -d "$git_dir" ] || return 0
  printf '%s\n' "$git_dir/info/exclude"
}

# Put the text of $1 into $2 and remove $1. Written through $2, which keeps its
# mode and, where it is a link, stays one.
write_back() {
  if ! cat "$1" > "$2"; then
    printf '%s could not be written; its new text is in %s\n' "$2" "$1" >&2
    exit 1
  fi
  rm -f "$1"
}

# Add the entry $1 under the marker $2 to the project's .git/info/exclude,
# unless the entry is there already, with a marker or without one.
exclude_marked() {
  [ -n "$target_project" ] || return 0
  entry=$1
  marker=$2
  exclude_file=$(git_exclude_file)
  if [ -z "$exclude_file" ]; then
    if [ -e "$target_project/.git" ]; then
      printf 'warning: the exclude file of %s was not found; add %s to it by hand.\n' \
        "$target_project" "$entry" >&2
    fi
    return 0
  fi
  mkdir -p "$(dirname -- "$exclude_file")"
  [ -f "$exclude_file" ] || : > "$exclude_file"
  # tr: install.ps1 writes the file with CRLF line endings.
  if ! tr -d '\r' < "$exclude_file" | grep -qxF "$entry"; then
    # A last line without a newline would otherwise run into the marker.
    if [ -s "$exclude_file" ] && [ -n "$(tail -c 1 "$exclude_file")" ]; then
      printf '\n' >> "$exclude_file"
    fi
    printf '%s\n%s\n' "$marker" "$entry" >> "$exclude_file"
    printf 'Excluded %s via .git/info/exclude (local only)\n' "$entry"
  fi
}

copy_for_claude() {
  copy_payload "$1"
  printf 'Copied the skill to %s\n' "$1"
  printf 'Re-run this installer after `git pull` to upgrade.\n'
}

install_claude() {
  if [ -n "$target_project" ]; then
    skills_dir="$target_project/.claude/skills"
  else
    skills_dir="${CLAUDE_CONFIG_DIR:-$HOME/.claude}/skills"
  fi
  mkdir -p "$skills_dir"
  dest="$skills_dir/$SKILL_NAME"

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    release_destination "$dest"
    printf 'Replaced the existing install at %s\n' "$dest"
  fi

  if [ "$use_copy" -eq 1 ]; then
    copy_for_claude "$dest"
  elif ln -s "$root" "$dest" 2>/dev/null; then
    if [ -L "$dest" ]; then
      printf 'Linked %s -> %s\n' "$dest" "$root"
      printf '`git pull` in the checkout now upgrades the skill in place.\n'
    else
      # Git Bash on Windows answers `ln -s` with a full copy of the checkout,
      # .git included, and success. The destination was empty a moment ago,
      # so what is there now is that copy: replace it with the payload.
      rm -rf -- "$dest"
      printf 'warning: could not create a symlink (ln -s made a copy, not a link); copying instead.\n' >&2
      copy_for_claude "$dest"
    fi
  else
    echo "Could not create a symlink; re-run with --copy." >&2
    exit 1
  fi

  # A per-project install drops a directory (usually a symlink to this git
  # checkout) inside someone else's repository. Left alone, `git add -A` there
  # fails with "does not have a commit checked out". Exclude it locally, which
  # touches neither their .gitignore nor their history. Only now: a failed
  # install leaves the exclude file as it was.
  exclude_marked "/.claude/skills/$SKILL_NAME" "$CLAUDE_EXCLUDE_MARKER"
}

install_codex() {
  if [ -n "$target_project" ]; then
    agents_file="$target_project/AGENTS.md"
  else
    agents_file="${CODEX_HOME:-$HOME/.codex}/AGENTS.md"
  fi
  mkdir -p "$(dirname -- "$agents_file")"
  [ -f "$agents_file" ] || : > "$agents_file"

  begin="<!-- BEGIN $SKILL_NAME -->"
  end="<!-- END $SKILL_NAME -->"

  # Idempotent: drop any previous block before appending the current one.
  # BINMODE: Git Bash's awk would otherwise drop the CR of every CRLF line.
  if grep -qF "$begin" "$agents_file" 2>/dev/null; then
    # A BEGIN with no END after it: what follows may be the user's own text,
    # so nothing is taken out.
    if ! awk -v b="$begin" -v e="$end" '
      index($0, b) { if (open) unfinished = 1; open = 1 }
      index($0, e) { open = 0 }
      END { exit open || unfinished }
    ' "$agents_file"; then
      printf '%s has %s with no %s after it; it was left as it is.\n' "$agents_file" "$begin" "$end" >&2
      printf 'Remove the unfinished block by hand, then re-run.\n' >&2
      exit 1
    fi
    tmp="$agents_file.tmp.$$"
    (umask 077 && : > "$tmp")
    # The result ends with a newline only when the file did (eol).
    eol=1
    if [ -s "$agents_file" ] && [ -n "$(tail -c 1 "$agents_file")" ]; then eol=0; fi
    awk -v BINMODE=3 -v b="$begin" -v e="$end" -v eol="$eol" '
      index($0, b) { skip = 1 }
      !skip { printf "%s%s", sep, $0; sep = "\n" }
      index($0, e) { skip = 0 }
      END { if (eol && sep != "") printf "\n" }
    ' "$agents_file" > "$tmp"
    write_back "$tmp" "$agents_file"
  fi
  # Git Bash's /c/... is no path to the programs Codex runs on Windows.
  shown_root=$root
  if command -v cygpath >/dev/null 2>&1; then
    shown_root=$(cygpath -m "$root")
  fi
  # A last line without a newline would otherwise run into the block. The
  # block then ends without one, so that the file still ends the way it did.
  open_end=0
  if [ -s "$agents_file" ] && [ -n "$(tail -c 1 "$agents_file")" ]; then
    printf '\n' >> "$agents_file"
    open_end=1
  fi

  {
    printf '%s\n' "$begin"
    printf '## AI Development Orchestrator\n\n'
    printf 'When the request is to implement a feature or issue, investigate and fix a bug,\n'
    printf 'run a multi-model code review, orchestrate development across AI CLIs, or change\n'
    printf 'the development agent configuration, read and follow:\n\n'
    printf '    %s/skills/dev-orchestra/SKILL.md\n\n' "$shown_root"
    printf 'Its helper CLI is:\n\n'
    # Single quotes, so a `$` or a backtick in the path stays literal.
    printf '    %s %s <command>\n\n' "$python_cmd" "$(shell_quote "$shown_root/scripts/dev_orchestra.py")"
    printf 'That file is the single source of truth; do not rely on a copy of it.\n'
    printf '%s' "$end"
    [ "$open_end" -eq 1 ] || printf '\n'
  } >> "$agents_file"

  printf 'Added the pointer block to %s\n' "$agents_file"
}

copy_for_antigravity() {
  copy_payload "$1"
  printf 'Copied the plugin to %s\n' "$1"
  printf 'Re-run this installer after `git pull` to upgrade.\n'
}

install_antigravity() {
  if [ -n "$target_project" ]; then
    plugins_dir="$target_project/.agents/plugins"
  else
    plugins_dir="$HOME/.gemini/config/plugins"
  fi
  # First, so that a fresh home or a project path that does not exist yet
  # works, and before anything below resolves a path.
  mkdir -p "$plugins_dir"
  dest="$plugins_dir/$SKILL_NAME"

  # A link exposes the whole working tree, and Antigravity loads more than
  # skills/ from a plugin root. A copy carries only the payload. Checked before anything is removed, so that a refused run
  # leaves the existing install in place.
  if [ "$use_copy" -eq 0 ]; then
    loaded=$(autoload_entries)
    if [ -n "$loaded" ]; then
      printf 'Refusing to link: Antigravity would also load these from the checkout:\n' >&2
      printf '%s\n' "$loaded" | sed 's/^/    /' >&2
      printf 'Remove them, re-run with --copy, or install from a clean worktree.\n' >&2
      exit 1
    fi
  fi

  if [ -e "$dest" ] || [ -L "$dest" ]; then
    release_destination "$dest"
    printf 'Replaced the existing install at %s\n' "$dest"
  fi

  if [ "$use_copy" -eq 1 ]; then
    copy_for_antigravity "$dest"
  elif ln_error=$(ln -s "$root" "$dest" 2>&1) && [ -L "$dest" ]; then
    printf 'Linked (symlink) %s -> %s\n' "$dest" "$root"
    printf '`git pull` in the checkout now upgrades the plugin in place.\n'
  else
    # Git Bash on Windows answers `ln -s` with a full copy of the checkout,
    # .git included, and success. The destination was empty a moment ago, so
    # what is there now is that copy: replace it with the payload.
    if [ -e "$dest" ] && [ ! -L "$dest" ]; then
      rm -rf "$dest"
      ln_error="ln -s made a copy, not a link"
    fi
    printf 'warning: could not create a symlink (%s); copying instead.\n' "${ln_error:-ln -s failed}" >&2
    copy_for_antigravity "$dest"
  fi

  # Only now: a failed install leaves the exclude file as it was.
  exclude_marked "/.agents/plugins/$SKILL_NAME" "$EXCLUDE_MARKER"
  printf 'Restart Antigravity: a newly installed plugin directory is only discovered on startup.\n'
}

case $mode in
  claude) install_claude ;;
  codex) install_codex ;;
  antigravity) install_antigravity ;;
esac

printf '\nVerify with:\n    %s/bin/dev-orchestra doctor\n    %s/bin/dev-orchestra config show\n' "$root" "$root"
