# claude-env

A portable Claude Code user config. One `curl | bash` reconstructs `~/.claude`
on any machine: a Claude Code cloud session VM, a plain Linux box, a
devcontainer, CI.

This is not the user's nix config. The nix config on the Mac installs
*binaries* (`rtk`, `terminal-notifier`, `stay-awake`); this repo carries
*configuration*. `install.sh` does install the `nix` binary itself (see
Gotchas) — that's a different thing, there so `nix run`/`nix shell` work ad
hoc in a session, not a step toward making this the nix config's source of
truth.

## What's in it

```
claude/
├── settings.json              model, effort, output style, permissions, plugins, hooks
├── CLAUDE.md  RTK.md          global memory
├── output-styles/terse.md
├── commands/commit-slices.md
├── skills/slice-commits/      hunk/line-level commit slicing
├── skills/plan-features/      requirements -> conflict-aware feature plan
├── skills/orchestrate/        /orchestrate: plan -> parallel worktrees -> QA -> review
│   ├── workflows/             feature-fanout.js, qa-review.js
│   └── scripts/orch.py        run store, plan validator, worktrees, citation map
├── agents/orch-*.md           one role per file; model/effort presets in frontmatter
└── scripts/
    ├── track-edits.py         PostToolUse: groups edits into vertical slices
    ├── notify.sh              desktop (macOS) + ntfy
    └── self-update.sh         cloud-only re-pull on session start
```

## Use it

### Claude Code cloud sessions

Open the environment selector at [claude.ai/code](https://claude.ai/code) (the
cloud icon above the message box — there is no settings page for it), edit the
environment, and put this in **Setup script**:

```bash
#!/bin/bash
# claude-env v1   <- bump to bust the environment cache
REF="${CLAUDE_ENV_REF:-54855fc34578834feef8e50cbbd354df005c8382}"
curl -fsSL "https://raw.githubusercontent.com/hedonicadapter/claude-env/$REF/install.sh" \
  | CLAUDE_ENV_REF="$REF" bash
exit 0
```

Two details that are load-bearing:

- **The ref is in the URL.** Fetching `main/install.sh` would run whatever is on
  the branch *before* any pinning inside `install.sh` gets a say — the pin would
  only ever constrain the second fetch, never the code doing the fetching.
- **`CLAUDE_ENV_REF` is passed into the pipe.** `install.sh` cannot know which
  sha it was downloaded at, so if you do not tell it, it falls back to its
  built-in `PINNED_REF` — which is baked in at commit time and is therefore
  always at least one commit behind the file you just fetched. It would install
  a tree you never reviewed. One variable spelled twice keeps them in step.

Add to **Environment variables**:

```
CLAUDE_ENV_REF=<the sha you reviewed>
CLAUDE_NTFY_TOPIC=your-topic          # optional
```

`CLAUDE_ENV_REF` is the dial you turn to roll out a config change: push, then
update the variable. It does **not** bust the environment cache, so the setup
script does not re-run — `self-update.sh` picks the new sha up at the next
session start.

**`self-update.sh` does nothing when that variable is unset**, by design. It is
installed by the very tree it downloads, so a pin baked into *it* would ratchet
backwards — the installed copy pins to N-1, fetches N-1, installs N-1's copy of
itself pinning to N-2, and each session start walks the config one commit further
back. A pin cannot live inside the thing it updates. An environment variable can:
it is present in every session and no install can overwrite it. With it unset,
the config simply stays whatever the setup script put there.

If you want ntfy, also set **Network access** to Custom and add `ntfy.sh` —
it is not on the Trusted allowlist. Cloud sessions already notify the Claude
mobile app, so this is optional.

### Anywhere else

```bash
REF=54855fc34578834feef8e50cbbd354df005c8382
curl -fsSL "https://raw.githubusercontent.com/hedonicadapter/claude-env/$REF/install.sh" \
  | CLAUDE_ENV_REF="$REF" bash
```

Honors `CLAUDE_ENV_REPO`, `CLAUDE_ENV_REF`, `CLAUDE_CONFIG_DIR`, and
`CLAUDE_ENV_SRC` (a pre-fetched checkout, which skips the download). Passing
`main` works and installs fine — it just prints a warning, because a branch is a
target someone with push access can move between one session start and the next.

The install overlays onto an existing `~/.claude` rather than replacing it, so
anything this repo does not ship — `sessions/`, `projects/`, `history.jsonl` —
survives untouched. Paths it *does* ship are overwritten: if you already have a
`~/.claude/CLAUDE.md` or `settings.json`, **they get replaced**. The original is
copied to `~/.claude/.claude-env-backup/` first and the run tells you how many
files that happened to. Re-runs are no-ops for unchanged files, so that backup
is never overwritten by a later install.

### Azure VM: Tailscale and OpenCode

This repository also supplies a Nix deployment for the Ubuntu Azure VM. It is
not a NixOS configuration: Ubuntu continues to own the privileged Tailscale
package and daemon, while Nix produces the OpenCode binary, its declarative
configuration, and a systemd service definition.

After installing Nix with flakes enabled, install the root-owned systemd unit
once from a trusted SSH shell:

```bash
sudo install -Dm644 \
  "$(nix build --no-link --print-out-paths github:hedonicadapter/claude-env/main#systemd-unit)" \
  /etc/systemd/system/opencode-web@.service
sudo systemctl daemon-reload
sudo systemctl enable --now tailscaled.service opencode-web@buster.service
```

On every boot, `opencode-web@<user>.service` runs this exact command as that
unprivileged user:

```bash
nix run github:hedonicadapter/claude-env/main#serve
```

The root-owned unit only supervises this process and starts it after Tailscale.
It has `NoNewPrivileges=true`, no Linux capabilities, and no path to `sudo`.
If GitHub or the Nix cache is unreachable, systemd retries the unprivileged
process; no privileged fallback or update path exists. The OpenCode service:

- starts after Tailscale and listens only on `127.0.0.1:8080`;
- reads the immutable `opencode/opencode.json` built from this repository via
  `OPENCODE_CONFIG`;
- restarts on failure and starts at boot;
- leaves OpenCode OAuth tokens and Tailscale node state in their normal,
  mutable locations under the user home and `/var/lib/tailscale`.

Tailscale Serve is intentionally not reset by the bootstrap. Configure its
persisted proxy once, if it does not already exist:

```bash
tailscale serve --bg 8080
```

Then access OpenCode through the tailnet URL reported by `tailscale serve
status`. Every reboot follows `main`. To pin a reviewed revision instead,
replace `main` in the installed unit with a commit SHA and reload systemd.

### NixOS Azure VM

`nixos/azure.nix` is the replacement-host configuration. It has feature parity
with this Ubuntu VM without a boot-time GitHub evaluation: NixOS declaratively
installs Tailscale and OpenCode, runs OpenCode as the dedicated unprivileged
`opencode` user, binds it to `127.0.0.1:8080`, and configures Tailscale Serve on
tailnet HTTPS port 443. OpenCode's mutable OAuth data is persisted in
`/var/lib/opencode`; agent workspaces are persisted in `/srv/workspace`.

Build an Azure Gen 2 VHD for the target architecture from a Linux builder:

```bash
nix build github:hedonicadapter/claude-env/main#azure-image
```

The image target explicitly falls back to QEMU software emulation when the
builder lacks nested KVM, as is common for Azure VMs. The build is therefore
slower but does not require `/dev/kvm`.

Upload the `.vhd` file in `result/` to Azure and create the VM with Secure Boot
disabled (the image is configured for Azure Generation 2). Azure cloud-init
supplies the initial SSH user and key. After first login, authenticate the node
and OpenCode:

```bash
sudo tailscale up
sudo -u opencode HOME=/var/lib/opencode opencode auth login
sudo systemctl restart opencode-web.service tailscale-opencode-serve.service
```

Check the tailnet endpoint with `tailscale serve status`. For unattended
Tailscale enrollment, keep an auth key outside this public repository and set
`services.tailscale.authKeyFile` in a private host module.

On a first boot, activate Tailscale with `sudo tailscale up` before starting
`tailscale-opencode-serve`; it cannot configure a Serve endpoint while the
node is logged out.

The declared administrator is `buster`, a passwordless `wheel` user; OpenCode
continues to run as the separate, non-admin `opencode` user. Do not put an SSH
public key in this public repository. Provision it through Azure or a private
host module before first SSH login.

`opencode` has Bash as its account shell solely because OpenCode's terminal
tool invokes the service user's login shell. It remains a system account with
no SSH key, no sudo rights, no capabilities, and the service sandbox described
above.

`/srv/workspace` is shared by `buster` and `opencode`; it appears as
`~/workspace` when logged in as `buster` and as `~/workspace` in OpenCode's
web UI through a service-private bind mount. The setgid workspace directory
keeps new files in the shared group. Git and GitHub CLI are installed
system-wide.
Authenticate GitHub separately for each account that needs it:

```bash
gh auth login
sudo -u opencode -H env HOME=/var/lib/opencode gh auth login
```

The OpenCode token is stored only under `/var/lib/opencode`; it is not exposed
to the SSH administrator account.

The OpenCode service rewrites GitHub SSH-style remote URLs such as
`git@github.com:owner/repo.git` to HTTPS and obtains credentials with its
separate `gh auth login` token. This avoids storing an SSH private key in the
service account while preserving standard GitHub clone URLs.

OpenCode uses the repository's `opencode/TERSE.md` as a declarative instruction
file. RTK is installed from nixpkgs and its OpenCode plugin rewrites shell
commands before execution. Credential-like files are denied through OpenCode's
`read` permission rules; shell commands require explicit approval so they cannot
bypass that policy with another file-reading program.

Add declarative OpenCode skills under `opencode/skills/<name>/SKILL.md`. The
NixOS service copies that folder to the Nix store and loads it through
`skills.paths` on its next restart.

## /orchestrate

A requirements-to-merged-code pipeline. The main session plans and holds the
two human gates; two workflows do the parallel work:

1. `plan-features` numbers each requirement (`R1`…, quoted verbatim), splits
   the work into features that own disjoint paths, and decides every future
   merge conflict up front: wave-0 seams for shared code, rules for hot files
   (`regenerate`, `append-only`, `preassigned`, `serialize`), waves, merge
   order, and integration checks for requirements that span features.
   `orch.py validate` rejects plans that break any of that. Requirements that
   already exist, on base or on a branch the user names, become `verify`
   features: tests confirm what is there and only the gap gets implemented.
2. The user approves the plan.
3. `feature-fanout.js`, per wave: a test author writes failing acceptance
   tests, an implementer makes them pass without touching them (retried once
   at higher effort when red), a cheap single-pass reviewer fixes what is
   local and escalates the rest, and a merger lands the wave on the QA
   branch.
4. `qa-review.js`: integration tests on QA, then 3–8 parallel finders review
   QA against base (feature areas split by diff size, plus one on
   requirement conformance and one on feature interactions), then
   deduplication with the escalated notes, and one adversarial verifier per
   finding that also drafts the fix options.
5. The main session walks the user through each finding, highest severity
   first, applies the chosen fixes, and prints the citation map: every
   requirement with its features, commits, files and finding decisions, built
   from the `Req:` / `Feature:` / `Finding:` trailers every agent commit
   carries.

Model and effort per role are set in each `agents/orch-*.md` frontmatter (the
table is in `skills/orchestrate/SKILL.md`). The session default is Opus at
`xhigh`, which every subagent would otherwise inherit; the presets move the
bulk of the tokens (implementation, cheap review, merges) to cheaper settings
and put Fable at `high` on the final-review finders.

Two choices that look wrong at a glance:

- **No agent calls `/code-review`.** That skill fans out to its own finder
  subagents, and subagents are not given the Agent tool (checked: a
  subagent's tool list has `Skill` but no `Agent`), so inside one it would
  quietly degrade to a single pass. The final review's fan-out is done by
  `qa-review.js` launching the finders itself, sized with the skill's rule
  of about one finder per 150 diff lines.
- **Feature worktrees are made by `orch.py`, not by the Workflow tool's
  `isolation: 'worktree'`.** Each feature passes through three agents in
  sequence. Harness worktrees are per agent, so the branch would have to be
  handed from one throwaway checkout to the next, and git refuses to check out
  a branch another worktree still holds. Script-made worktrees persist across
  stages and are removed by `orch.py cleanup`.
- **The run never writes to or deletes a branch it did not create.** Every
  branch it writes is under `orch/<run-id>/` (the validator enforces it). An
  existing branch is copied onto one of those at the sha recorded in the plan,
  then brought up to date with QA there. `orch.py cleanup` removes worktrees
  only and lists the branches left behind.
- **Worktrees live inside the project, run state does not.** Worktrees go to
  `<repo>/.claude/worktrees/orch/<run-id>/`: agents edit files there, and a
  path outside the project would put every one of those edits outside the
  permissions the session grants. `.claude/worktrees/` is where Claude Code
  keeps its own worktrees; the extra `orch/<run-id>/` level is there because
  Claude Code may clean up worktrees directly under `.claude/worktrees/` by
  itself. `prepare-wave` adds the path to `.git/info/exclude` (local, never
  committed). Plans, findings and decisions go to
  `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/orchestrate/<repo-key>/<run-id>/`, for
  the same reason as the edit-groups store: a state file inside the
  repository shows up in diffs and gets reviewed as code.

## How it behaves in a cloud session

Verified against a live session: `$HOME` is `/root`, `~/.claude` is the config
dir, and `cargo`/`rustup` are present.

| | |
|---|---|
| Base image | Ubuntu 24.04, 4 vCPU / 16 GB / 30 GB |
| Preinstalled | python3, git, ripgrep, node, cargo, docker, postgres, redis |
| Setup script | root, before Claude Code launches, must exit 0, ~5 min budget |
| Caching | filesystem snapshot after first run, reused ~7 days |
| `CLAUDE_CODE_REMOTE` | `true` — hooks branch on this |

**The cache is the thing that surprises you.** Pushing here does not re-run the
setup script. Either bump the version comment in the setup script, or rely on
`self-update.sh`, which re-pulls on every session start — through `codeload`,
like `install.sh`, since `raw.githubusercontent.com` is not on the allowlist.
It logs every run to `~/.claude/self-update.log`; check there if a push doesn't
seem to have landed.

## Gotchas encoded in these files

- **Release assets 403.** GitHub release-asset and API requests are scoped to
  repos attached to the session. `install.sh` fetches through `codeload.github.com`
  instead, which goes via the security proxy and is on the Trusted allowlist.
- **rtk is not installable upstream.** It comes from nixpkgs. `install.sh` tries
  `$PATH`, then `bin/rtk-$(uname -s)-$(uname -m)`, then
  `cargo install --git https://github.com/rtk-ai/rtk --rev <sha> --locked`. Not
  plain `cargo install rtk` — the crates.io name belongs to an unrelated tool
  (reachingforthejack/rtk, "Rust Type Kit"), which would install cleanly, satisfy
  the hook's `command -v rtk` guard, and then fail on every Bash call. After
  installing, the script runs `rtk gain` and warns loudly if it's the wrong binary.
- **The rtk rev is pinned, deliberately.** The `PreToolUse` hook hands rtk
  command-rewrite authority over every Bash call — it returns `updatedInput`, so
  what Claude Code executes is whatever rtk says. That is the last thing in this
  repo that should track a moving branch, so the fallback pins a sha (v0.41.0,
  the version verified against `rtk hook claude` and `rtk gain`) rather than HEAD
  or a tag, and `--locked` pins the dependency tree since `build.rs` runs at
  install time. Bumping it is a deliberate edit, not a side effect of upstream
  pushing.
- **The rtk hook survives a broken rtk, not just a missing one.** The
  `PreToolUse` hook captures rtk's output and only emits it on success, so a
  wrong-crate, wrong-arch, or too-old rtk degrades to a no-op instead of
  erroring on every Bash call.
- **ntfy topic is not hardcoded.** This repo is public and ntfy topics are
  unauthenticated. Set `CLAUDE_NTFY_TOPIC` or the channel stays off.
- **nix is installed single-user, deliberately, and needs a config override
  even so.** `--no-daemon`: a container has no systemd to run `nix-daemon`
  under, and there's exactly one user (root) here to isolate from anyway. But
  verified live — Nix 2.24+ still hard-errors installing as root under
  `--no-daemon` (`the group 'nixbld' specified in 'build-users-group' does not
  exist`) unless `build-users-group =` is set empty, and that has to be
  written into `nix.conf` permanently, not just exported for the install
  step — every later `nix build`/`nix run` that isn't a pure cache hit hits
  the same error otherwise.
- **The installer's own PATH wiring can silently no-op.** It sources
  `nix.sh` from `~/.profile`/`~/.zshrc` at login, but `nix.sh`'s entire body
  is guarded on `[ -n "$USER" ]` — verified live, with `$USER` unset it does
  nothing and `nix` is simply missing from a shell that looks like it should
  have it. `install.sh` doesn't depend on that: it symlinks `nix` straight
  into the same writable bin dir rtk uses, same as rtk, so `$PATH` doesn't
  depend on which rc file a given shell happens to source.
- **The install script itself is pinned by sha256, not the nix version it
  installs.** `releases.nixos.org/nix/nix-$VERSION/install` is a small
  dispatcher, checksummed before it's run; it embeds a per-arch hash for the
  real tarball and checks that itself, so one pin covers every platform it
  knows about. `releases.nixos.org` (and `cache.nixos.org`,
  `channels.nixos.org` for the flake registry and binary cache) are covered by
  the `*.nixos.org` Trusted allowlist entry already used for rtk's install.
- **The nixpkgs channel is skipped, on purpose.** `NIX_INSTALLER_NO_CHANNEL_ADD=1`
  skips subscribing to and fetching it — slow against the ~5 min setup budget,
  and legacy: flakes (enabled via `experimental-features = nix-command flakes`
  in `nix.conf`) resolve nixpkgs directly, e.g. `nix run nixpkgs#hello`.
- **A foreign nix is left alone.** The install/symlink/`nix.conf` block only
  fires when `$HOME/.nix-profile/bin/nix` (this script's own single-user
  marker) is absent — not on a bare `command -v nix` — so a devcontainer's own
  multi-user/daemon nix never gets its `nix.conf` rewritten with a
  single-user-only setting.
- **Plugin pinning is looser than nix.** `extraKnownMarketplaces` pins by `ref`,
  not `sha`, and a plugin can ship hooks, skills and MCP servers — arbitrary code
  loaded at launch. Only `anthropics/claude-plugins-official` is configured for
  that reason. For exact pinning, pre-install into a directory during setup and
  point `CLAUDE_CODE_PLUGIN_SEED_DIR` at it — Claude Code then uses it read-only
  with no runtime clone.
- **Cloud env vars are not secrets.** Anyone using the environment can read them.
  Since `CLAUDE_ENV_REPO` and `CLAUDE_ENV_REF` steer what `install.sh` downloads
  and runs, edit access to the environment is equivalent to code execution in it.
- **`permissions.deny` blocks credential reads.** `.env*`, `*.pem`, `*.key`,
  `*_rsa`, `*.tfvars`, `secrets/**`, `~/.ssh`, `~/.aws`, `~/.config/gh`.
  `track-edits.py` skips the same set independently — it writes a full plaintext
  snapshot of every file it tracks, so a tracked credential file would mean two
  more copies of it on disk. Both layers exist because the deny list only
  constrains Claude; the hook fires on any edit.
- **The edit-groups store lives outside the work tree**, under
  `${CLAUDE_CONFIG_DIR:-$HOME/.claude}/edit-groups/<flattened-path>-<hash>/`
  (`track-edits.py --print-store` resolves it; `/commit-slices` asks rather than
  deriving, so the key exists in one place). It used to sit at
  `.claude/edit-groups/` with a generated `.gitignore` of `*` as the only thing
  between a plaintext copy of every edited file — plus verbatim conversation
  text — and a commit. One `git add -f`, one `tar` of the project directory, or
  one tool that does not honour gitignores was enough. Out of tree there is
  nothing to ignore and nothing to leak into a diff. The store root is chmod
  `0700` because it now aggregates plaintext across every repo on the box.

## Security posture

`install.sh` runs as root before Claude Code launches, and `self-update.sh`
re-downloads and executes it on every session start. **Whatever ref that fetch
resolves to is unattended root code execution in every cloud session**, with that
session's repo credentials and network access.

That ref is a **pinned sha**, not `main`. Both scripts default `CLAUDE_ENV_REF`
to `PINNED_REF`, and both warn loudly on stderr if the effective ref is not a
40-hex sha, so tracking a branch is possible but never silent. A branch would
mean the contents of that branch execute here the next time any session starts,
with no review step in between; a sha cannot be moved under you.

Rolling out a config change is two steps:

1. Push it.
2. Set `CLAUDE_ENV_REF` to the new sha in the cloud environment's variables.

Changing an env var does **not** bust the filesystem snapshot, so this keeps the
fast-refresh the self-update mechanism exists for — you just choose when it
happens. Bump `PINNED_REF` in both scripts once a sha has been reviewed, so a
fresh environment with no vars set also lands somewhere known-good.

Push access is still worth treating as a security boundary, since it is what
produces the shas you will pin:

- Branch protection on `main`, no direct pushes.
- 2FA on the GitHub account; no outside collaborators.
- Require signed commits.
- Read merged PRs as though they were `curl | sudo bash` — because the sha you
  pin next will be.

With the pin in place, reviewing a checkout does tell you what runs next session,
which is the whole point of the change. The other pinned things (`--rev` for rtk,
the `official` marketplace only) exist for the same reason.

## Unverified

- `/orchestrate` has not run against a live model yet. `orch.py` is tested
  against a scratch repository (validation, wave preparation, citations,
  cleanup), and both workflow scripts are tested under a mock runtime with
  stubbed agents (retry ladder, blocked-dependency skipping, stop on red QA,
  Fable-to-Opus fallback, finder sizing, no finding lost in dedup). Still to
  confirm live: that `agentType` in a workflow `agent()` call picks up the
  agent file's `model`/`effort` frontmatter — if not, every role silently
  runs on the session's Opus `xhigh`.
- `code-simplifier@official` — confirm the plugin name with
  `/plugin marketplace add anthropics/claude-plugins-official` then `/plugin`.
- `bin/rtk-linux-x86_64` is not committed yet, so `install.sh` falls back to
  `cargo install --git ... --rev <sha> --locked`, which compiles from source
  against the 5-minute setup budget. Vendoring the binary makes this reliable —
  verify a sha256 when you do, since the vendored path is `install -m755`
  straight onto `$PATH`. Name it `rtk-$(uname -s | tr A-Z a-z)-$(uname -m)`; the
  installer only picks up an exact os/arch match.
