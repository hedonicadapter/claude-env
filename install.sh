#!/usr/bin/env bash
# Reconstruct a Claude Code user config anywhere: cloud session VM, plain Linux
# box, devcontainer, CI. Idempotent, and always exits 0 — a cloud setup script
# that exits non-zero kills the session before Claude Code launches.
#
#   REF=<sha>   # a branch works but warns
#   curl -fsSL "https://raw.githubusercontent.com/hedonicadapter/claude-env/$REF/install.sh" \
#     | CLAUDE_ENV_REF="$REF" bash
#
# Pass CLAUDE_ENV_REF. This script cannot know its own sha, so without it the
# tree installed is PINNED_REF's, not the one you fetched. See PINNED_REF below.
#
# Exiting 0 is not the same as claiming success: every failure path prints what
# broke, and the final line says "PARTIAL" if anything did.
#
# Env:
#   CLAUDE_ENV_REPO   owner/repo to pull from      (default hedonicadapter/claude-env)
#   CLAUDE_ENV_REF    branch/tag/sha               (default: the pinned sha below)
#   CLAUDE_ENV_SRC    pre-fetched checkout; skips the download entirely
#   CLAUDE_CONFIG_DIR install target               (default $HOME/.claude)

# pipefail matters on the one pipeline below: without it `curl | tar` reports
# only tar's status, so a stream truncated on a member boundary extracts a
# partial tree and exits 0 — a silent partial install.
set -uo pipefail

# CLAUDE_ENV_REF is the real pin, and it is meant to come from the *caller* — the
# cloud environment's variables, or the setup script that fetched this file:
#
#   REF=<sha>
#   curl -fsSL ".../$REF/install.sh" | CLAUDE_ENV_REF="$REF" bash
#
# Passing it matters. This script cannot know which sha it was itself downloaded
# at, so without CLAUDE_ENV_REF it falls back to PINNED_REF — which is baked in at
# commit time and is therefore always at least one commit behind the file you
# fetched. That mismatch installs a tree you did not review. PINNED_REF is a
# last-resort floor for a caller that passes nothing, not the intended path.
PINNED_REF="0d501ede73c45e7ae496ecf3adc8b1729ec98212"

REPO="${CLAUDE_ENV_REPO:-hedonicadapter/claude-env}"
REF="${CLAUDE_ENV_REF:-$PINNED_REF}"
DEST="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"
SRC="${CLAUDE_ENV_SRC:-}"
BACKUP="$DEST/.claude-env-backup"

if [ -n "$SRC" ]; then
  # $REF describes nothing when the tree was handed to us pre-fetched. Reporting
  # it would name a commit this run never looked at — which is exactly the log
  # line you would be trusting during an incident.
  SOURCE="$SRC (pre-fetched)"
else
  SOURCE="$REPO@$REF"
  if [ -z "${CLAUDE_ENV_REF:-}" ]; then
    echo "claude-env: no CLAUDE_ENV_REF set, falling back to PINNED_REF ($PINNED_REF). If you fetched this script at some other sha, the tree being installed is NOT the one you fetched — pass CLAUDE_ENV_REF to keep the two in step." >&2
  elif ! [[ "$REF" =~ ^[0-9a-f]{40}$ ]]; then
    # Not fatal — testing a branch is a legitimate thing to want — but it must
    # not be silent. Anything that isn't a full sha is a target someone else can
    # move under you between one session start and the next.
    echo "claude-env: WARNING: ref '$REF' is not a commit sha — this install tracks a moving target that anyone with push access to $REPO controls" >&2
  fi
fi

TMP="$(mktemp -d)" || exit 0
trap 'rm -rf "$TMP"' EXIT

if [ -z "$SRC" ]; then
  # codeload, not the release-asset host: GitHub release assets are scoped to the
  # repos attached to the session and 403 for anything else.
  # --proto/--proto-redir: -L follows redirects and curl's default redirect
  # protocols include plain http, so an injected redirect could downgrade the
  # fetch. --max-time: a hung connection would otherwise eat the whole ~5 min
  # cloud setup budget and kill the session.
  if ! curl -fsSL --proto '=https' --proto-redir '=https' --max-time 120 \
       "https://codeload.github.com/$REPO/tar.gz/$REF" \
       | tar -xz --strip-components=1 --no-same-owner --no-same-permissions \
             -C "$TMP"; then
    echo "claude-env: fetch failed ($REPO@$REF), leaving existing config alone" >&2
    exit 0
  fi
  SRC="$TMP"
fi

# Guard the layout explicitly. Without this a changed tarball shape makes the
# copy loop below iterate zero times, which is indistinguishable from success.
if [ ! -d "$SRC/claude" ]; then
  echo "claude-env: no claude/ directory under $SRC — unexpected layout, nothing installed" >&2
  exit 0
fi

if ! mkdir -p "$DEST"; then
  echo "claude-env: cannot create $DEST, nothing installed" >&2
  exit 0
fi

# `mkdir -p` accepts a symlink-to-directory as "already there", so a nix- or
# home-manager-managed ~/.claude/scripts -> /nix/store/... would leave every
# write below it aimed at the read-only store. Walk the components and replace
# symlinked ones with real directories.
ensure_real_dir() {
  local acc="$1" rel="$2" part
  # The base itself may not exist yet (the backup dir on a first overwrite).
  # -d follows symlinks, so a deliberately symlinked ~/.claude is left alone;
  # only components *below* the base get de-symlinked.
  if [ ! -d "$acc" ]; then
    mkdir -p "$acc" || return 1
  fi
  while [ -n "$rel" ]; do
    part="${rel%%/*}"
    if [ "$part" = "$rel" ]; then rel=""; else rel="${rel#*/}"; fi
    if [ -z "$part" ] || [ "$part" = "." ]; then continue; fi
    acc="$acc/$part"
    if [ -L "$acc" ]; then
      rm -f "$acc" || return 1
    fi
    if [ ! -d "$acc" ]; then
      mkdir "$acc" || return 1
    fi
  done
  return 0
}

installed=0
skipped=0
backed_up=0
failed=0
exec_files=()

# Overlay, not replace — never clobber sessions/, projects/, history.jsonl.
# Fed by process substitution rather than a pipe so the counters above survive:
# a piped `while` runs in a subshell and its variables die with it.
while IFS= read -r -d '' f; do
  f="${f#./}"
  dir="$(dirname "$f")"
  src="$SRC/claude/$f"
  dst="$DEST/$f"

  # Collected here rather than chmod'd by glob at the end: a glob over
  # $DEST/scripts/* marks whatever else happens to live there executable too,
  # including files this repo never shipped. Recorded before the skip check so
  # a re-run still corrects the mode on an unchanged file.
  case "$f" in
    scripts/*|skills/*/scripts/*) exec_files+=("$dst") ;;
  esac

  # Already byte-identical: skip. Keeps re-runs cheap, shrinks the window in
  # which a live session can observe a half-written file, and on a nix host
  # leaves a matching store symlink alone instead of churning it into a copy.
  if [ -e "$dst" ] && cmp -s "$src" "$dst"; then
    skipped=$((skipped + 1))
    continue
  fi

  if ! ensure_real_dir "$DEST" "$dir"; then
    echo "claude-env: cannot create $DEST/$dir, skipping $f" >&2
    failed=$((failed + 1))
    continue
  fi

  # Whatever is here is user-authored (or an older claude-env) and is about to
  # be destroyed — CLAUDE.md and settings.json especially. Keep a copy. On a
  # re-run the file already matches and we skipped above, so the first backup
  # is never overwritten by our own output.
  if [ -e "$dst" ] || [ -L "$dst" ]; then
    if ensure_real_dir "$BACKUP" "$dir" && cp -pL "$dst" "$BACKUP/$f" 2>/dev/null; then
      backed_up=$((backed_up + 1))
    else
      echo "claude-env: could not back up $dst, refusing to overwrite it" >&2
      failed=$((failed + 1))
      continue
    fi
  fi

  # cp-then-rename, never rm-then-cp: self-update.sh runs this against a LIVE
  # session's config dir, and a hook firing mid-write must not see a missing or
  # truncated script. rename(2) is atomic and replaces a symlink outright,
  # which also covers the read-only-store case the old `rm -f` was there for.
  tmpf="$DEST/$dir/.claude-env.tmp.$$"
  if cp -p "$src" "$tmpf" 2>/dev/null && mv -f "$tmpf" "$dst" 2>/dev/null; then
    installed=$((installed + 1))
  else
    rm -f "$tmpf" 2>/dev/null
    echo "claude-env: failed to write $dst" >&2
    failed=$((failed + 1))
  fi
done < <(cd "$SRC/claude" && find . -type f -print0)

if [ "${#exec_files[@]}" -gt 0 ]; then
  chmod +x "${exec_files[@]}" 2>/dev/null
fi

# First writable dir already on a login PATH. Shared by rtk and nix below —
# both land here instead of depending on a shell rc file getting sourced.
writable_bindir() {
  local d
  for d in /usr/local/bin "$HOME/.local/bin"; do
    mkdir -p "$d" 2>/dev/null
    if [ -w "$d" ]; then echo "$d"; return 0; fi
  done
  return 1
}

# rtk: the PreToolUse Bash hook wants it. The hook is guarded and degrades to a
# no-op, so every failure path here is survivable.
if ! command -v rtk >/dev/null 2>&1; then
  os="$(uname -s | tr '[:upper:]' '[:lower:]')"
  arch="$(uname -m)"
  vendored="$SRC/bin/rtk-$os-$arch"

  rtkbin="$(writable_bindir)"

  if [ -z "$rtkbin" ]; then
    echo "claude-env: no writable bin dir for rtk, skipping (hook degrades to a no-op)" >&2
  elif [ -f "$vendored" ]; then
    # Named by uname, and tested with -f rather than -x. Matching on the
    # host's own os/arch stops an x86_64 ELF landing on an arm64 box, where it
    # would satisfy `command -v rtk` and then die with Exec format error on
    # every Bash call; -f stops a binary committed with mode 644 from silently
    # falling through to the cargo path below.
    install -m755 "$vendored" "$rtkbin/rtk" 2>/dev/null \
      || echo "claude-env: could not install $vendored -> $rtkbin/rtk" >&2
  elif command -v cargo >/dev/null 2>&1; then
    # --git, NOT `cargo install rtk`: the crates.io `rtk` is an unrelated tool
    # (reachingforthejack/rtk, "Rust Type Kit"). Installing that would satisfy
    # the hook's `command -v rtk` guard and then fail on `rtk hook claude`.
    #
    # --rev, not a branch or a tag: this binary gets handed command-rewrite
    # authority over every Bash call (the PreToolUse hook returns updatedInput),
    # so it is the last thing that should track a moving target. Tags are
    # mutable upstream; a sha is not. This one is v0.41.0, the version actually
    # verified against `rtk hook claude` and `rtk gain`. --locked pins the
    # dependency tree too, since build.rs runs at install time.
    cargo install --git https://github.com/rtk-ai/rtk \
      --rev 4c6d9147c46384e61652f4cb6c8f0c695f017bfc --locked >/dev/null 2>&1 \
      || echo "claude-env: cargo install of rtk failed (hook degrades to a no-op)" >&2
  else
    echo "claude-env: no vendored rtk for $os-$arch and no cargo, skipping" >&2
  fi
fi

# An rtk that exists but is the wrong rtk is worse than no rtk: `rtk gain` is
# the repo's own documented discriminator (see claude/RTK.md).
if command -v rtk >/dev/null 2>&1 && ! rtk gain >/dev/null 2>&1; then
  echo "claude-env: WARNING: $(command -v rtk) does not answer 'rtk gain' — probably the unrelated Rust Type Kit. The Bash hook will fall back to a no-op." >&2
fi

# nix CLI: not the user's nix config (that stays Mac-only, see the top of
# README), just the `nix` binary itself, so `nix run`/`nix shell` work ad hoc
# in a cloud session. Single-user (--no-daemon): a container has no systemd to
# run nix-daemon under, and there is exactly one user here to isolate from
# anyway. NIX_MARKER is the single-user profile path, not `command -v nix` —
# a foreign multi-user/daemon nix (a devcontainer's own install, say) must be
# left alone rather than have its nix.conf rewritten out from under it.
NIX_VERSION="2.35.1"
NIX_INSTALL_SHA256="34e0ef63ec1f3e552e15069660afd9a0a23f69009e340c33067595252888286c"
NIX_MARKER="$HOME/.nix-profile/bin/nix"

if [ ! -x "$NIX_MARKER" ] && ! command -v nix >/dev/null 2>&1; then
  nix_installer="$TMP/nix-install.sh"
  # releases.nixos.org, unlike GitHub release assets, is on the Trusted
  # network allowlist (see the codeload gotcha in README) — why this is
  # fetched directly rather than through codeload like the rest of this repo.
  # The pinned sha is the `install` dispatcher only: it embeds a per-arch hash
  # for the actual binary tarball and checks that itself, so one pin covers
  # every platform the dispatcher knows about.
  if curl -fsSL --proto '=https' --proto-redir '=https' --max-time 60 \
       "https://releases.nixos.org/nix/nix-$NIX_VERSION/install" -o "$nix_installer" 2>/dev/null \
     && [ "$(sha256sum "$nix_installer" 2>/dev/null | cut -d' ' -f1)" = "$NIX_INSTALL_SHA256" ]; then
    # NIX_INSTALLER_NO_CHANNEL_ADD: skips subscribing to and fetching the
    # nixpkgs channel — slow against the ~5 min setup budget, and legacy:
    # flakes (enabled below) resolve nixpkgs directly, no channel needed.
    # NIX_CONFIG="build-users-group =": verified live — Nix 2.24+ hard-errors
    # ("the group 'nixbld' specified in 'build-users-group' does not exist")
    # installing as root without this, even in --no-daemon mode. A single-user
    # root install has no use for a build-users group regardless.
    if NIX_INSTALLER_NO_CHANNEL_ADD=1 NIX_CONFIG="build-users-group =" \
         sh "$nix_installer" --no-daemon --yes >/dev/null 2>&1; then
      echo "claude-env: installed nix $NIX_VERSION (single-user)" >&2
    else
      echo "claude-env: nix install failed, skipping (session continues without it)" >&2
    fi
  else
    echo "claude-env: nix installer download or checksum mismatch, skipping" >&2
  fi
fi

if [ -x "$NIX_MARKER" ]; then
  # Verified live: the installer's own PATH wiring sources nix.sh from rc
  # files, but nix.sh's entire body is guarded on `[ -n "$USER" ]` — silently
  # a no-op in a shell that never exported it. Symlinking next to rtk does not
  # depend on that, and the plain `nix` binary needs nothing else on $PATH:
  # confirmed with `env -i` that it finds Ubuntu's system CA bundle itself and
  # fetches/builds fine with no other env var set.
  nixbin="$(writable_bindir)"
  if [ -n "$nixbin" ]; then
    ln -sf "$NIX_MARKER" "$nixbin/nix" 2>/dev/null
  fi

  # /etc/nix/nix.conf over the per-user config: this is a single-user root
  # install, so there's only the one profile to configure, and /etc/nix
  # applies no matter which $HOME a later shell happens to have.
  if mkdir -p /etc/nix 2>/dev/null && [ -w /etc/nix ]; then
    nixconf=/etc/nix/nix.conf
  else
    mkdir -p "$HOME/.config/nix" 2>/dev/null
    nixconf="$HOME/.config/nix/nix.conf"
  fi
  touch "$nixconf" 2>/dev/null
  # nix-command/flakes: unauthenticated `nix run`/`nix shell` are the
  # "modern" CLI surface; without this they refuse to run at all.
  grep -qs '^experimental-features' "$nixconf" 2>/dev/null \
    || echo "experimental-features = nix-command flakes" >> "$nixconf" 2>/dev/null
  # Persists the same build-users-group override past install time — every
  # `nix build`/`nix run` that isn't a pure cache hit hits the same error
  # otherwise, not just the installer's one-time `nix-env -i`.
  grep -qs '^build-users-group' "$nixconf" 2>/dev/null \
    || echo "build-users-group =" >> "$nixconf" 2>/dev/null
fi

if command -v nix >/dev/null 2>&1 && ! nix --version >/dev/null 2>&1; then
  echo "claude-env: WARNING: $(command -v nix) does not answer 'nix --version'" >&2
fi

# Scrapling: the library and CLI behind skills/scrapling-official. The skill is
# vendored verbatim from D4Vinci/Scrapling at the commit whose version matches
# SCRAPLING_VERSION below — bump both together. Its own Setup section tells the
# agent to make a venv and pip-install; doing that here means a session can
# scrape on its first command instead of spending a turn on setup.
#
# Own venv, not the system python: scrapling[all] pulls playwright, patchright
# and curl_cffi, which must not collide with a project's own pins.
# CLAUDE_ENV_SKIP_SCRAPLING=1 opts out (e.g. a laptop that doesn't want a
# browser downloaded behind its back).
SCRAPLING_VERSION="0.5.4"
SCRAPLING_VENV="$HOME/.local/share/claude-env/scrapling-venv"
SCRAPLING_MARKER="$SCRAPLING_VENV/.claude-env-ready-$SCRAPLING_VERSION"

if [ "${CLAUDE_ENV_SKIP_SCRAPLING:-}" != "1" ] && [ ! -f "$SCRAPLING_MARKER" ]; then
  if ! python3 -c 'import sys; sys.exit(sys.version_info < (3, 10))' 2>/dev/null; then
    echo "claude-env: scrapling needs python3 >= 3.10, skipping" >&2
  else
    # Verified live in a cloud session: `scrapling install` puts its
    # patchright Chromium under $PLAYWRIGHT_BROWSERS_PATH, which the session
    # sets to /opt/pw-browsers. The setup script may run without that var, and
    # a browser landing in ~/.cache instead would not be found at runtime.
    if [ -z "${PLAYWRIGHT_BROWSERS_PATH:-}" ] && [ -d /opt/pw-browsers ]; then
      export PLAYWRIGHT_BROWSERS_PATH=/opt/pw-browsers
    fi
    # timeout: both steps took ~15-20 s each when measured; the cap stops a
    # hung download from eating the ~5 min setup budget.
    if mkdir -p "$(dirname "$SCRAPLING_VENV")" \
       && { [ -x "$SCRAPLING_VENV/bin/python" ] || python3 -m venv "$SCRAPLING_VENV" >/dev/null 2>&1; } \
       && timeout 180 "$SCRAPLING_VENV/bin/pip" install -q --disable-pip-version-check \
            "scrapling[all]==$SCRAPLING_VERSION" >/dev/null 2>&1 \
       && timeout 240 "$SCRAPLING_VENV/bin/scrapling" install --force >/dev/null 2>&1; then
      touch "$SCRAPLING_MARKER"
      echo "claude-env: installed scrapling $SCRAPLING_VERSION into $SCRAPLING_VENV" >&2
    else
      echo "claude-env: scrapling install failed, skipping (the skill can still set it up itself)" >&2
    fi
  fi
fi

if [ -x "$SCRAPLING_VENV/bin/scrapling" ]; then
  scrbin="$(writable_bindir)"
  if [ -n "$scrbin" ]; then
    ln -sf "$SCRAPLING_VENV/bin/scrapling" "$scrbin/scrapling" 2>/dev/null
    # For Python scripts that import scrapling: the skill's examples assume
    # an interpreter that has it, and system python3 does not. A wrapper, not
    # a symlink: verified live that a symlink to the venv's python resolves
    # through to /usr/bin/python3, misses pyvenv.cfg, and can't import scrapling.
    # Written to a temp name and renamed, like the config files above.
    if printf '#!/bin/sh\nexec "%s/bin/python" "$@"\n' "$SCRAPLING_VENV" > "$scrbin/.scrapling-python.$$" 2>/dev/null \
       && chmod 755 "$scrbin/.scrapling-python.$$" \
       && mv -f "$scrbin/.scrapling-python.$$" "$scrbin/scrapling-python"; then
      :
    else
      rm -f "$scrbin/.scrapling-python.$$" 2>/dev/null
      echo "claude-env: could not write $scrbin/scrapling-python" >&2
    fi
  fi
fi

if [ "$failed" -gt 0 ]; then
  echo "claude-env: PARTIAL install of $SOURCE -> $DEST ($installed written, $skipped unchanged, $failed failed)" >&2
else
  echo "claude-env: installed $SOURCE -> $DEST ($installed written, $skipped unchanged)" >&2
fi
if [ "$backed_up" -gt 0 ]; then
  echo "claude-env: overwrote $backed_up pre-existing file(s); originals under $BACKUP" >&2
fi
exit 0
