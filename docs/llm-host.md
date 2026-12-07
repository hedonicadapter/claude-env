# llm-host

What runs on the Ubuntu Azure VM `llm-host`, how it got there, and what a rebuild needs.
Everything below was set up by hand over SSH; nothing on this page is applied by this repo
except the OpenCode service described in [README.md](../README.md#azure-vm-tailscale-and-opencode).
Treat it as the spec for a future NixOS host module.

## Machine

| | |
|---|---|
| OS | Ubuntu 26.04 LTS, aarch64, Azure (`*-azure` kernel) |
| Admin user | `buster` (passwordless sudo) |
| Tailnet name | `llm-host.tail87a9fd.ts.net` (tailnet only, no Funnel) |
| Disk | 28 GB root, ~72% used (Dec 2026) |

## Services and ports

All ingress is `tailscale serve`, tailnet only. Its config persists in tailscaled's state, not in
any file here. `sudo tailscale serve status` shows the live mapping.

| Tailnet port | Target | What | Runs as | Source |
|---|---|---|---|---|
| 443 | `http://127.0.0.1:8080` | OpenCode web | `opencode-web@buster.service` | this repo, `nix run …/main#serve` at every boot |
| 8443 | `http://127.0.0.1:8090` | todo (PocketBase + PWA) | Docker Compose, container `todo` | [hedonicadapter/todo](https://github.com/hedonicadapter/todo) in `/opt/todo` |
| 10000 | folder `/srv/digest` | digest (static ScrollGate card) | tailscaled serves the files | [hedonicadapter/digest](https://github.com/hedonicadapter/digest) (private) in `/srv/digest` |

Recreate the mappings:

```bash
sudo tailscale serve --bg 8080                                   # 443 → OpenCode
sudo tailscale serve --bg --https=8443 http://127.0.0.1:8090     # todo
sudo tailscale serve --bg --https=10000 /srv/digest              # digest
```

## todo

- Checkout: `/opt/todo`, owned by root. Compose file: `docker-compose.yml` (binds `127.0.0.1:8090` only).
- Secret: `/opt/todo/.env` with `PB_ENCRYPTION_KEY=…` (32 chars). Not in git.
  **Keep a copy outside the VM.** PocketBase encrypts its settings with it; a new machine with a
  different key can't read the old data.
- Data: Docker volume `todo_data` (`/app/pb_data` in the container). **No backup on this host.**
  The restic → Azure Blob job in the todo repo only exists in its NixOS config (`hosts/azure`).
- Auto-update: `todo-update.timer` every 5 min runs `/usr/local/bin/todo-update`, which pulls
  and, only if `HEAD` moved, runs `docker compose up -d --build` and prunes old images.
  Public repo, so no credentials. Runs as root because `/opt/todo` is root-owned.

```sh
# /usr/local/bin/todo-update
#!/bin/sh
set -eu
cd /opt/todo
old=$(git rev-parse HEAD)
git pull --ff-only --quiet
[ "$(git rev-parse HEAD)" = "$old" ] && exit 0
docker compose up -d --build
docker image prune -f
```

```ini
# /etc/systemd/system/todo-update.service
[Unit]
Description=Pull todo and rebuild container on change
Wants=network-online.target docker.service
After=network-online.target docker.service

[Service]
Type=oneshot
ExecStart=/usr/local/bin/todo-update

# /etc/systemd/system/todo-update.timer
[Unit]
Description=Update todo every 5 minutes

[Timer]
OnBootSec=2min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

## digest

- Checkout: `/srv/digest`, owned by `buster`, cloned with `gh repo clone` (private repo).
  Default branch is `claude/kind-bell-cvj59o` (the only branch so far).
- Auth: `buster`'s `gh auth login` (token stored in plain text under `~/.config/gh`), plus
  `gh auth setup-git` so plain `git pull` uses it.
- Served as files straight from the folder, so a pull is live at once. `tailscale serve` sends no
  cache headers; the page loads its JS/CSS with a cache-busting query for that reason.
- Not in git, served anyway: `/srv/digest/config.json` and `/srv/digest/digest-pack.zip`
  (one-off helpers for getting files onto the phone). Everything in the folder is served,
  including `.git/`, which is fine on the tailnet but not behind Funnel.
- Auto-update: `digest-pull.timer` every 5 min.

```ini
# /etc/systemd/system/digest-pull.service
[Unit]
Description=Pull latest digest
Wants=network-online.target
After=network-online.target

[Service]
Type=oneshot
User=buster
ExecStart=/usr/bin/git -C /srv/digest pull --ff-only --quiet

# /etc/systemd/system/digest-pull.timer
[Unit]
Description=Pull digest every 5 minutes

[Timer]
OnBootSec=1min
OnUnitActiveSec=5min

[Install]
WantedBy=timers.target
```

## Checks

```bash
sudo tailscale serve status
systemctl list-timers 'todo-update*' 'digest-pull*'
journalctl -u todo-update.service -u digest-pull.service -n 50
sudo docker ps --filter name=todo
git -C /srv/digest log -1 --oneline; sudo git -C /opt/todo log -1 --oneline
curl -sI https://llm-host.tail87a9fd.ts.net:10000/ | head -1    # digest
curl -sI https://llm-host.tail87a9fd.ts.net:8443/ | head -1     # todo
```

## Not reproducible today

State a rebuild can't get from git:

- `/opt/todo/.env` (`PB_ENCRYPTION_KEY`) and the `todo_data` volume.
- `buster`'s GitHub token (`gh auth login`).
- Tailscale node identity and the `tailscale serve` mappings (in `/var/lib/tailscale`).
- OpenCode's OAuth login (per the README).
- The SSH key for `buster` (provisioned by Azure).

## Toward NixOS

Notes for turning this page into a host module next to [`nixos/azure.nix`](../nixos/azure.nix):

- **OpenCode** is already declared there (`opencode-web` + `tailscale-opencode-serve`).
- **todo**: import `hedonicadapter/todo`'s `nixosModules.default` and set `services.todo`
  (PocketBase as a hardened systemd service, no Docker). Its flake builds for `aarch64-linux`.
  Point `encryptionKeyFile` at an agenix/sops secret holding the current `PB_ENCRYPTION_KEY`, and
  migrate `pb_data` out of the `todo_data` volume. `todo/hosts/azure/default.nix` has the
  `tailscale serve` oneshot and the restic backup to copy.
- **digest**: either keep a pull timer (as above, needs a GitHub token on the host), or pin it as
  a non-flake input (`flake = false`) and serve the store path. Pinning is fully reproducible
  but every content update becomes a rebuild; the repo is private, so Nix needs an access token
  to fetch it.
- **tailscale serve**: one oneshot unit per mapping, as in `nixos/azure.nix`.
