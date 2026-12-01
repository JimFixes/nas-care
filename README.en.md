# NAS Care

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python](https://img.shields.io/badge/python-3.8%2B-3776AB.svg)](https://www.python.org/)
[![Dependencies](https://img.shields.io/badge/dependencies-none-brightgreen.svg)](#why-it-exists)
[![Platform](https://img.shields.io/badge/platform-Linux-lightgrey.svg)](#compatibility)

**Lightweight NAS status monitoring + backup health checks.** Zero third-party dependencies, zero frontend build — reads directly from `/proc`, `/sys`, `df`, `smartctl`, `docker`, 5-second sampling, built-in history charts and alert explanations; plus a backup health module that watches whether your backups are actually running. Includes a fnOS app package.

> [中文](README.md)

> Screenshots pending on-device capture ([see #1](https://github.com/JimFixes/nas-care/issues)). Current UI shares upstream `nas-dash` origin, with added "Backup Health" module and Chinese/English toggle.

## Why it exists

The market isn't short on NAS monitors; it's short on the "install and it works" kind. This project's trade-offs:

- **No dependencies introduced.** No Docker, Node, database, Prometheus needed. Most NAS boxes have `python3` — drop a few files in and it runs.
- **Read-only.** Doesn't modify system config, doesn't write to disk; the only writes are its own directory's history data, backup tasks, and auto-generated password.
- **Low collection overhead.** One sampling round ≈ 110 ms CPU; SMART throttled separately (default 5 min) so the panel won't wake disks.
- **Won't choke weak devices.** Detects low-memory devices or old iPad Safari and auto-degrades: disables glassmorphism, caps DPR at 1.5, defaults refresh to 5 seconds.
- **Panel itself is customizable.** Modules can be dragged, resized, hidden; color schemes and density are switchable; config lives in the browser, doesn't touch the server.
- **Backup health is a first-class feature.** A backup script "saying it succeeded" ≠ "can be restored" — NAS Care labels these separately, flags timeouts red, reminds when restore drills are due.

## Features

| Module | Content | Data Source |
|---|---|---|
| Overview | CPU usage/freq/temp, memory & swap, network rate, total capacity | `/proc/stat`, `/proc/meminfo`, `/proc/net/dev`, `df` |
| Load Trends | Last 1 hour CPU / memory / network dual charts | Server ring buffer (8640 points) |
| Volumes | Usage, free space, internal/external flag per mount | `df -kP` |
| Disks & SMART | Model, capacity, temperature, power-on hours, reallocated/pending sectors, health verdict | `smartctl` (USB bridges auto `-d sat`, devices live-enumerated via `lsblk`) |
| Containers | Running status & image, **click to see per-container CPU / memory / network details** | `docker ps` + cgroup v2 |
| Arrays / Sensors | mdadm array status, motherboard/CPU/disk/NVMe temps | `/proc/mdstat`, `sensors` |
| Alerts | Swap pressure, volume near-full, disk reallocated sectors, overheating, SMART self-test overdue, etc.; **each explains what happened, impact, and how to investigate** | Built-in rules, sorted & displayed on frontend |
| Backup Health | Task registry, heartbeat reporting, timeout flagged red; three states: **Reported Success / File Check Passed / Restore Verified**; restore drill due reminders | Backup script reports + target directory freshness check |
| Health Check | 7 check groups + health score (deduction-based, see [docs/health-check.md](docs/health-check.md)); ring score + "problems only" filter; manual trigger | Existing snapshot + backup state + `df -i` |
| Security Baseline | SSH effective config (`sshd -T`), accounts / empty passwords / keys, listening ports, firewall, failed-login aggregation, kernel error summary; read-only | `sshd -T`, `/etc/passwd`, `/proc/net/tcp`, logs |
| Network Diagnostics | Latency / Ping / traceroute / speed test (domestic and international as two separate numbers); POST trigger, allowlisted targets, 30 s cooldown | Standard-library sockets, ping, traceroute, HTTP Range |
| Reclaimable Space | Reclaimable bytes for Docker, journald, `/tmp`, old logs + suggested commands; **display only, deletes nothing** | `docker system df`, `journalctl`, `find` |
| Login Throttling | 5 failures in 5 minutes locks the IP; progressive backoff 60 s → 5 min → 15 min, capped at 1 h, with `Retry-After` | Server-side `Throttle` |

Interaction:

- **Free layout**: Drag modules to reorder, cycle widths, hide, "+ Add card" dropdown to restore hidden cards, one-click restore defaults; layout stored in `localStorage` (v2 format, corrupt data is backed up and defaults restored).
- **Fullscreen / Wall**: Fullscreen via browser `requestFullscreen()` (button hidden on iOS where unsupported); Wall mode shows only the health score and alerts; the two toggles are independent.
- **Four color schemes**: Night (default) / Paper / Mono / Glass, three density levels; **Chinese/English one-click toggle** (top-right language selector).
- **Refresh interval 1–60 sec**, persisted in `localStorage`; background tabs auto-pause.
- **Server-side ETag / 304**: No retransmit if data unchanged, saves bandwidth and power on weak networks and low-end devices.

## Quick Start

### Method 1: Docker Compose (recommended)

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
cp .env.example .env   # optional: fill NASCARE_AUTH=user:pass, else auto-generated on first start
docker compose up -d
```

Open `http://<NAS-IP>:8066`. Port defaults to loopback only (`127.0.0.1:8066`); for direct LAN access, change the mapping in `docker-compose.yml`. On first start without a password, it's printed in container logs (`docker compose logs nas-care`) and stored in `data/auth_token` (0600).

### Method 2: FeiNiu fnOS App

1. Download `fnos/dist/nas-care-0.3.0.fpk` (see [Releases](https://github.com/JimFixes/nas-care/releases))
2. FeiNiu Desktop → App Center → Settings → Manual Install App → pick `.fpk` file
3. "NAS Care" appears on desktop, click to use

It routes through FeiNiu unified gateway (`/app/nas-care/`), no port occupied, external access via FN Connect works too. Details in [`docs/fnos.md`](docs/fnos.md).

### Method 3: One-click install script (native deploy)

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
./scripts/install.sh --dry-run   # preview what it does
./scripts/install.sh              # installs to /opt/nas-care
cd /opt/nas-care && ./nas-care.sh
```

Script downloads release artifacts from Gitee first, falls back to GitHub (doesn't rely on `raw.githubusercontent.com`); upgrades don't overwrite `data/` or `.env`, failed installs auto-rollback, also supports `./scripts/install.sh --rollback` for manual rollback.

### Method 4: Run directly on NAS

```bash
git clone https://github.com/JimFixes/nas-care.git
cd nas-care
python3 nasdash.py --mode local --port 8066
```

Defaults to listening on `0.0.0.0:8066` + enforced password. For local reverse proxy only, add `--bind 127.0.0.1`.

### Method 5: Local UI viewing remote NAS

Local machine (Windows/macOS both work) only displays; collection runs via SSH on the NAS:

```bash
python3 nasdash.py --mode ssh --remote 'ssh -o BatchMode=yes root@nas.local {cmd}' --port 8066
```

`--remote` just needs to non-interactively execute a command (use key auth, **not** `sshpass` with plaintext password — password would enter command history and process list).

### Method 6: systemd

```bash
sudo install -m 755 nasdash.py /opt/nas-care/nasdash.py
sudo install -m 644 index.html /opt/nas-care/index.html
sudo install -m 644 deploy/nas-care.service /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now nas-care
```

Change port/args by editing `ExecStart` in the service file.

## How Backup Health works

1. Register a task in the panel's "Backup Health" module: task name, target path (absolute path where backup lands), expected interval (hours), drill interval (days).
2. After backup script finishes, report a heartbeat once (`status` = `success` or `failed`):

```bash
# Get CSRF Token first (rotates on each startup)
CSRF=$(curl -s -u admin:your_password http://<NAS-IP>:8066/api/csrf | python3 -c "import sys,json;print(json.load(sys.stdin)['csrf'])")
curl -u admin:your_password -X POST http://<NAS-IP>:8066/api/backup/report \
  -H "Content-Type: application/json" -H "X-NasCare-CSRF: $CSRF" \
  -d '{"name":"Photo backup","status":"success"}'
```

3. The panel shows each task in one of these states:
   - **Reported Success**: the script reported success within the expected interval;
   - **File Check Passed**: the target directory actually has recent new files (checked with `stat` only, contents never read);
   - **Restore Verified**: you actually did a restore drill and tapped "Drill check-in" — only this state means the backup can really be restored;
   - **Overdue / Reported Failure**: no report within the expected interval, or the script reported failure — flagged red and can trigger an alert.
4. When the drill interval is due, the task reminds you "Restore drill due" — restore a few files, verify they open, come back and tap "Drill check-in".

Full guide: [`docs/backup-health.md`](docs/backup-health.md).

## Alert channels

When a backup fails, goes overdue, or recovers, NAS Care can notify your own channel (**only on state change, no spam**):

| Channel | Config |
|---|---|
| Generic Webhook | Env var `NASCARE_WEBHOOK_URL` (WeCom / Feishu / DingTalk / Bark / ntfy all work, JSON POST), comma-separated for multiple; or `--webhook-url` at startup |
| Email | Env vars `NASCARE_SMTP_HOST/PORT/USER/PASS/FROM/TO` (STARTTLS supported), password kept in memory only |

No Telegram: NAS boxes in mainland China cannot reach Telegram directly — pushing it would only generate "cannot connect to API" tickets. Test a channel with `curl -X POST /api/alert/test` (auth + CSRF required).

## Parameters

| Flag | Default | Notes |
|---|---|---|
| `--mode` | `local` | `local` reads this machine; `ssh` hands off to `--remote` |
| `--remote` | empty | Command template for `ssh` mode, `{cmd}` is the placeholder |
| `--port` | `8066` | TCP port, `0` = don't listen |
| `--bind` | `0.0.0.0` | Listen address; `127.0.0.1` for local reverse-proxy only |
| `--sock` | empty | Extra Unix Socket listener (FeiNiu gateway, e.g. `$TRIM_APPDEST/app.sock`) |
| `--auth` | auto-generated | HTTP Basic auth, `user:pass`; if omitted, a random Token is generated on first start (printed once, saved to `data/auth_token`, 0600); also via env var `NASCARE_AUTH` |
| `--allowed-hosts` | empty | Extra Host whitelist, comma-separated |
| `--drop-user` | empty | Drop privileges to this user after binding the port (needs root to start) |
| `--redact` / `--no-redact` | hidden by default | Hide disk serial numbers / show them (not recommended) |
| `--webhook-url` | empty | Alert Webhook, repeatable |
| `--smtp-host/port/user/pass/from/to` | empty | Email alert config (also via env vars) |
| `--interval` | `30` | Sampling interval in seconds (server-side, unrelated to page refresh) |
| `--no-sample` | off | Read cache only, no active sampling (for frontend work / screenshots) |
| `--no-gateway-trust` | off | Don't trust the FeiNiu gateway login headers |
| `--debug` | off | Write HTTP requests to `data/requests.log` |

Data directory via env var `NASCARE_DATA` (legacy name `NASDASH_DATA` still works), default `data/` next to the script (history + latest snapshot + backup tasks + auto-generated password, survives restarts).

## Security

Default is "listen on LAN + enforced password" — **no password, no entry**. Before exposing further:

- **Auth is mandatory.** Without `--auth` / `NASCARE_AUTH`, a random Token is generated on first start, printed once to the log and saved to `data/auth_token` (0600); reused on restart; change it with `--auth user:pass`.
- **Monitoring only, no control.** No API starts/stops containers, deletes files, or changes config; the only write APIs are backup task registration, heartbeat report, drill check-in, and alert test — all require auth + CSRF Token. **(Since v0.3.0 there are opt-in "controlled operations": see "Security model" below.)**
- **Host whitelist.** Loopback, `localhost`, private IPs, `.local`, and the machine hostname are allowed; everything else gets 403 (anti DNS-rebinding); the Unix Socket behind the FeiNiu gateway skips the Host check.
- **Serial numbers hidden by default**, only returned with explicit `--no-redact`.
- **Don't expose the panel directly to the internet.** It shows container names, volume usage, disk health, and more; use a reverse proxy + HTTPS with another auth layer in front. See [`deploy/nginx.conf.example`](deploy/nginx.conf.example) — two things to note:
  - Only allow `GET`/`POST`, and `POST` only for `/api/backup/*` and `/api/alert/test`;
  - A public entry must strip the `X-Trim-*` headers, or anyone can fake the FeiNiu gateway login.
- **Weather data source**: the weather module uses Open-Meteo (https://open-meteo.com/) data, CC BY 4.0; it only goes online after the user sets a city, off by default.
- **Gateway trust (`X-Trim-*`) only accepts requests from 127.0.0.1**, so a reverse proxy in front must clear those three headers.

Full security notes: [`SECURITY.md`](SECURITY.md).

### Security model (v0.3.0 controlled operations)

Since v0.3.0 the panel extends from "monitor only" to "monitor + controlled operations": app deploy, system cleanup, batch rename and one-click update. All four are off by default and gated as follows.

**Risk labels**: 🟢 Safe (low irreversible risk — panel cache, `/tmp` files, apt cache, dangling images, batch rename with two-phase rename + 30-day undo journal, toolbox which computes locally); 🟡 Confirm (irreversible — unused images, stopped containers, dangling volumes, container logs, log rotation; each item must be previewed and explicitly checked); 🔴 High risk (affects the panel or the system — one-click update which restarts the panel, app deploy which creates containers).

**Gates**: master switch defaults to `false` (all write APIs return 403 while off; first enable requires re-entering the login password); previews (cleanup preview, rename preview, file scan) are read-only and stay available while the master switch is off — only execute/deploy/update are gated (decided 2026-12-01: previews stay open); per-category switches; write operations require `POST` + `Content-Type: application/json` + `X-CSRF-Token` and a same-origin Origin; cleanup and rename issue a preview first and a 5-minute single-use plan token bound to the preview content hash; sandboxed roots and whitelists (scan/rename roots must be added explicitly, system directories and symlink escapes rejected; cleanup only deletes 9 whitelisted item types, `prune -af --volumes`, arbitrary paths and named volumes are forbidden; app deploy only serves 6 fixed apps with pinned image + tag + digest from docker.io/ghcr.io/lscr.io, first deploy only, rollback on failure); updates require Ed25519 offline signature + SHA-256 four-step verification and reject downgrades; every write is written to `data/audit.log` (JSON Lines, 0600, 5MB rotation, no delete API); login throttling (5 failures in 5 minutes, backoff 60s → 5m → 15m → 1h); a persistent status bar shows while operations are enabled.

## How it works

```
            every N sec                              per request
 ┌──────────────────────────┐          ┌──────────────────────────┐
 │ bash collection script   │          │ /api/snapshot → latest    │
 │ (one round trip)         │          │ /api/history  → history   │
 │  @@HOST @@MEM @@CPU ...   │  ──────► │ /api/refresh  → sample now│
 │ parsed into snapshot dict│  cached  │ /api/backup   → backup    │
 └──────────────────────────┘          │ /api/i18n     → UI strings│
              │                         └──────────────────────────┘
              └──────────► data/history.json ────────┘
```

- Collection is **one bash script** emitting `@@NAME`-separated sections, parsed by Python. One process round trip per sample — matters most in `ssh` mode.
- Platform differences live in `adapters/`: generic Linux (`/proc`, `df`, `smartctl`, `docker`), FeiNiu fnOS, Synology (experimental); `nasdash.py` keeps only platform-neutral parsing and HTTP.
- Container stats don't call `docker stats` (fixed 2 s delay, slower with more containers) — they read cgroup v2 `cpu.stat` / `memory.current` directly, cost barely depends on container count.
- Frontend is vanilla JS + Canvas, no framework, no build step; `index.html` opens standalone in a browser (just without data).
- Weak-device detection: `navigator.deviceMemory <= 2` or iOS < 16 adds `data-lite` to `<html>`, disabling `backdrop-filter`, capping DPR, defaulting refresh to 5 s.

## Directory structure

```
.
├── nasdash.py              # Server: collection + parsing + HTTP (zero deps)
├── backup.py               # Backup health: tasks, heartbeat, three states, drills
├── alerts.py               # Alert channels: generic Webhook + email
├── health.py               # Checkup / security baseline / reclaimable / netdiag: pure functions (command runner, TTL cache, deduction scoring)
├── adapters/               # Platform layer: linux.py / fnos.py / synology.py (experimental)
├── i18n/                   # UI strings: zh.json / en.json
├── index.html              # Frontend: layout, charts, themes, backup health (single file, no build)
├── Dockerfile
├── docker-compose.yml
├── .env.example
├── deploy/
│   ├── nas-care.service    # systemd unit
│   └── nginx.conf.example  # Reverse proxy + auth + strip X-Trim headers
├── scripts/
│   ├── install.sh          # One-click install (Gitee first, --dry-run, rollback)
│   ├── build-fpk.sh        # Sync files + build FeiNiu FPK
│   ├── ci-i18n-check.py    # CI: i18n completeness
│   └── ci-smoke-test.py    # CI: API smoke test
├── docs/
│   ├── install.md
│   ├── fnos.md
│   ├── backup-health.md
│   ├── troubleshooting.md
│   ├── privacy.md
│   └── 1panel.md           # 1Panel site layout (how a native site shows up in the panel)
├── .github/workflows/ci.yml
└── fnos/                   # FeiNiu fnOS app project (fpk)
    ├── manifest
    ├── config/privilege    # run-as: root (reads /sys, cgroup, docker)
    ├── cmd/main            # Lifecycle script
    ├── app/server/         # Embedded nasdash.py + index.html + adapters/ + i18n/
    ├── app/ui/config       # Desktop entry: socket-type gateway
    └── dist/*.fpk          # Built package
```

## Compatibility

- **Systems**: any Linux with `/proc` (FeiNiu, Synology, TrueNAS, regular distros). BSD/macOS not adapted.
- **Python**: 3.8+, standard library only.
- **Optional deps**: `docker` (containers), `smartctl` (SMART), `sensors` (temperatures), `mdadm` (arrays). Missing one just leaves its module empty.
- **Windows**: `--mode ssh` only, to view a remote NAS; local collection needs `/proc`.
- **Privileges**: reading SMART and `docker ps` needs root (or docker group + setuid `smartctl`). Non-root still runs, with two modules empty; `--drop-user` drops privileges after binding the port.

## Privacy

No user data collected, no telemetry. The only writes are your own `data/` directory: history, latest snapshot, backup tasks, reports, auto-generated password. Alerts go only to the Webhook/email you configured. See [`docs/privacy.md`](docs/privacy.md).

## Known limitations

- History lives in memory + one JSON file, 8640 samples (~12 h at 5 s intervals), no long-term storage. For long-term data, hook up Prometheus.
- Alerts are Webhook + email only — no Telegram or Bark push; read the `warnings` field of `/api/snapshot` to forward elsewhere.
- Single machine only, no multi-host aggregation.
- Synology support is experimental (placeholder `adapters/synology.py`; v0.1 targets FeiNiu fnOS + generic Linux).
- In Docker, SMART and real volume sizes are mostly unavailable — use native install or the FeiNiu FPK for full data.

## Docs

- [Install guide](docs/install.md) · [FeiNiu FPK](docs/fnos.md) · [Backup health](docs/backup-health.md) · [Health check & security](docs/health-check.md) · [Network diagnostics](docs/netdiag.md) · [Troubleshooting](docs/troubleshooting.md) · [Privacy](docs/privacy.md) · [Changelog](CHANGELOG.md) · [Security](SECURITY.md)

## License

[MIT](LICENSE) © 2026 JhonLinus; NAS Care is continued by [JimFixes](https://github.com/JimFixes) on that base (fork of [jhonlinus/nas-dash](https://github.com/jhonlinus/nas-dash)).
