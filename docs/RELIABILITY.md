# Reliability and wake-up

Observed on the 2026-11-06 archive. This does not install a service, raise privileges, or promise that a guest process survives replacement of the virtual machine.

## What the package shows

Collected `2026-11-06T21:42:19Z`. Checksums in the package `SHA256SUMS` matched, including the sqlite backup.

- `who -b`: system boot `2026-11-06 21:06`. dmesg at `21:06:57Z` starts a fresh systemd userspace and includes `random: crng reseeded due to virtual machine fork` (quoted in `FORENSICS.md`).
- `sand-supervisor.log`: boot-fetch saw image-baked host `ea33472`, pointer `0299e17`, applied that swap, then `box-runtime restart signaled`.
- Copy-in log: store rehydrated **4493** files, **4493** verified, **0** failures.
- Workspace files were present after that boot. Many payload birth times cluster at `21:07Z`, which is also consistent with copy-in. The package does not prove the same block device never moved.
- Paper pidfile still said **110945**. Depth pidfile still said **121082**. Neither process was running at collection. Uptime then was about 33 minutes (`2026-11-06T21:40:53Z`).
- Last paper `status.json` write: `2026-11-06T21:06:07Z`. Last depth `response_received_at`: `2026-11-06T21:06:50Z`. Depth has a `started` record and **no** `stopped` record. `--until 2026-11-06T23:20:00Z` was not reached.
- `/workspace/kalshi-paper/venv` was absent. `/usr/bin/python3` was 3.13.5. `box-doctor` reported 11 checks, 0 failed.
- No user systemd bus, no linger, `crontab` not installed, no supervisord/runit/pm2 on `PATH`. A writable `~/.config/systemd/user` would not start units here: loginctl reports this guest was not booted with systemd as PID 1 (PID 1 is tini/pod-daemon).

Unknown, and not filled in: why the host bundle was swapped, whether a write was mid-statement at the cut, and whether the venv was deleted or simply not part of the hydrated tree. No application traceback in the packaged logs was identified as the stop. Depth's own log file in the package is empty (sha256 of empty content).

In-guest `nohup` cannot promise survival across that kind of replacement.

## What the code does

`research/runner.py` and the depth recorder:

- One exclusive `flock` on the output directory. A second writer exits **2** and is not replaced.
- `runner-manifest-v1` records Python, `httpx` version, platform, git commit if `git` works, and pid. It does not pin the host image.
- `runner-heartbeat-v1` is rewritten after snapshots (pid, seq, ticker, last receive time).
- If the last parsed segment `response_received_at` is more than `max(5 × poll, 30)` seconds before a new process starts, the new process appends a `gap` record with `fail_closed: true`. That timestamp is copied from the segment line. `resumed_at` is the process clock. Missing polls are not invented. A `state.json` from `bae7cc4` has no `last_received_at`; the scan still finds the last snapshot. If no line parses, no gap row is written.
- Restart command is `python -m research.runner`. There is no `research.supervise` module. It retries a depth child with backoff capped at 30 seconds until `--until`, and stops on exit 0 or on lock-busy exit 2. It does not run after the machine is gone.
- `scripts/resume-after-wake.sh` uses `$VENV/bin/python` when that file is executable, and `python3` only when it is not. `--dry-run` prints the depth command and does not execute it. `--restore-venv` recreates only a missing venv from `requirements.lock` with `pip install --require-hashes` and does not fall back to unpinned `requirements.txt`. `--check-lock` is a dry-run of that install. `--start-depth` needs an explicit `--until`. The script never deletes a sqlite file, never resets a bankroll, never arms fills, and never passes `--attach`.

Paper execution stays `taker-confirm-v1`. Settlement code is unchanged. A new process that opens the existing database uses the existing manifest; `start_run` does not rewrite baseline cash when the manifest row is already there.

## After an external wake

An outside scheduler may run this once. Do not install it as a guest cron or a system unit on this host.

```bash
# read-only ledger check. Does not start paper.
scripts/resume-after-wake.sh --paper-dir /workspace/kalshi-paper-taker

# show whether the hashed lock can be installed. Does not change an existing venv.
scripts/resume-after-wake.sh --check-lock

# recreate a missing venv only, from requirements.lock with --require-hashes.
# No unpinned fallback. The lock was compiled for Python 3.11; the guest
# python after the boot was 3.13.5. Hashes pin packages, not that interpreter.
scripts/resume-after-wake.sh --restore-venv

# print the depth command. Does not exec it.
scripts/resume-after-wake.sh --dry-run --start-depth --until 2026-11-07T23:20:00Z \
  --depth-dir "$HOME/kalshi-depth-prospective"
```

The printed depth command is `"$VENV/bin/python" -m research.runner --until … -- "$VENV/bin/python" -m research.depth_recorder …`. The operator's separate `DOWNTIME_GAP.json` records the hole from the last depth receive `2026-11-06T21:06:50Z` to resume `2026-11-06T21:56:17Z`. This repository does not read that file and does not copy those clock values into a gap row. A new recorder copies `previous_received_at` from the last segment line that parses.

`/workspace/kalshi-paper-taker/run_taker.py` in the archive exits if `runtime.sqlite` already exists, then writes a new baseline and arms. It is the kickoff tool. It is not the resume tool. Do not delete the sqlite file to make that script run again.

A separate process may attach the same file after the check passes. It does not arm, does not rewrite `baseline.json` or `armed.json`, and unsets `MODEL_PATH`:

```bash
python -m research.resume --sqlite /workspace/kalshi-paper-taker/runtime.sqlite
python -m research.resume --sqlite /workspace/kalshi-paper-taker/runtime.sqlite --attach
```

The first command only prints the preflight. The second is the paper process. This script's wake entry does not pass `--attach`. Confirm the printed manifest still shows baseline cash **100**, `taker-confirm-v1`, `statistical-proxy-v1`, and the original `armed_at` before attaching. Current cash is expected to stay **81.42** with the open position still open. Do not point `DATABASE_PATH` at a new file.

The depth directory from the archive may be resumed. The new process appends a gap after `2026-11-06T21:06:50Z` and then records only new polls. It must not be described as continuous with the pre-boot file. The previous `--until` was `2026-11-06T23:20:00Z` and was not reached.

## Kalshi 403 backoff

The host stays `https://external-api.kalshi.com/trade-api/v2`. A 403 does not switch the client to `api.elections.kalshi.com`.

`KALSHI_HEALTH_PATH` is one file read by both processes. The first 403 marks the run unhealthy, writes `first_failure_at`, `last_status_code`, `consecutive_failures`, and `last_success_at` into that file and into `status.json` beside the sqlite, and logs those fields. New intents stay closed (`kalshi_unhealthy`) until a later response is 2xx. The depth recorder appends one open `gap` and does not store the error body as a book snapshot or advance the book heartbeat. The next 2xx clears the pause, and the depth file then records `resumed_at` from the last real receive time. The existing coverage gate still refuses the first intent after a long hole. Settlement still requires Kalshi `status` of `settled` or `finalized` and `result` of `yes` or `no`. An open YES is not paid just because the contract's close time has passed.

403 waits start at 60 seconds and double, with 0.8–1.2 jitter, until **900 seconds (15 minutes)**. That cap is inside the 10–30 minute range: two processes together then send about one probe every 15 minutes instead of a request every few seconds. 429 and 5xx cap at **600 seconds**. A numeric `Retry-After` is used as given, but not above **1800 seconds**. There is no tight retry loop.

On the box, after stopping the old processes there (not from this workspace), attach the same ledger with the outage start recorded:

```bash
export KALSHI_BASE=https://external-api.kalshi.com/trade-api/v2
export KALSHI_HEALTH_PATH=/workspace/kalshi-public-health.json
export KALSHI_OUTAGE_STARTED_AT=2026-11-07T21:49:37Z
unset MODEL_PATH
python -m research.resume \
  --sqlite /workspace/kalshi-paper-taker/runtime.sqlite \
  --expect-baseline-cash 100 \
  --status /workspace/kalshi-paper-taker/status.json \
  --attach
python -m research.depth_recorder \
  --output /workspace/kalshi-depth-prospective \
  --until 2026-11-14T00:40:00Z \
  --poll-seconds 3
```

Do not delete the sqlite, do not arm again, and do not change the baseline. `KALSHI_OUTAGE_STARTED_AT` is copied into `first_failure_at` only when a 403 is observed and that field is still empty.
