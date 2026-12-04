# Multi-Edge VPS deployment

The authorized target is **173.199.122.23**. The deployment script has no host override. The PolyHermes/polymtrade execution server **107.191.42.75 is excluded**.

The dashboard uses `https://spaceflag.site/multiedge/` and the existing Binance dashboard login. Caddy asks the authenticated Binance `/health` endpoint on port 4173 before forwarding a request. The application itself binds only to `127.0.0.1:8321`; Caddy strips `/multiedge` and supplies `X-Forwarded-Prefix: /multiedge`.

## Files and resource limits

| Item | Location |
| --- | --- |
| Releases and a separate venv per release | `/opt/multiedge/releases/<UTC>-<commit>/` |
| Active release symlink | `/opt/multiedge/current` |
| Database, data cache and import audit files | `/var/lib/multiedge/` |
| Dedicated Unix account | `multiedge` |
| Dashboard | `multiedge.service`, 180 MB / 20% CPU |
| Daily research job | `multiedge-daily.service`, 160 MB / 25% CPU |
| Intraday Paper checks | `multiedge-paper-monitor.service`, 128 MB / 20% CPU |

All services run with a read-only filesystem except for their own state directory. OpenBLAS and OMP use one thread. The scheduled intraday and daily jobs use different hours; the daily job performs its own close reconciliation within its 160 MB limit. Deployment does not copy Multica CLI authentication, `.env` files, keys, local discussion context, Git metadata or runtime databases. It does not change Binance or GMGN application units or trading configuration.

Prerequisites on the VPS: Python 3.10+ with `venv`, `pip`, `curl`, systemd, Caddy and the existing `/gmgn/` shared-login route. On the Mac, the existing SSH identity is `~/.ssh/polymtrade_vultr_ed25519`; SSH host-key verification remains enabled.

## Deploy

Run the tests and review the working tree before packaging. The script deploys the current working tree, including uncommitted source changes; its release suffix records the base Git commit.

```bash
bash deploy/deploy-vps.sh

# Optional: import a sanitized research-run JSON through jobs.import-run.
bash deploy/deploy-vps.sh --run-json /absolute/path/to/sanitized-run.json
```

Use only a validated run JSON prepared for `multiedge.jobs import-run`. Do not pass a raw issue export, comments, execution logs, CLI settings or token-bearing/signed URLs. The imported JSON is retained under `/var/lib/multiedge/imports/` as an audit record. Multica task status and actual data coverage must remain explicit; five detail attachments do not constitute the full 101-stock result table.

The script checks the target's login gate, packages source, creates an isolated release and venv, runs the full tests, seeds existing cached examples, optionally imports the sanitized run, then atomically switches the active symlink. It backs up the existing units and Caddyfile, adds only its own marked Caddy block, validates before reloading, and checks loopback health plus the unauthenticated public redirect. On failure after activation it restores the previous symlink, units and Caddyfile. State and release directories are retained for inspection; state changes are not rolled back.

Finish verification in a logged-in browser: open the candidate list, one imported stock, its evidence and validation notes, an example strategy HTML report, Paper results and an indicator experiment. A login redirect alone does not verify these pages.

## Daily schedule

The timer is installed but **is not enabled by default**. An already enabled timer retains its state on an update. Enable it after the full data/universe route and one manual daily run are verified:

```bash
sudo systemctl start multiedge-daily.service
sudo journalctl -u multiedge-daily.service --no-pager -n 80
sudo systemctl enable --now multiedge-daily.timer
sudo systemctl list-timers multiedge-daily.timer
```

`--enable-daily` performs the last activation step during deployment when those checks have already passed. The schedule is Monday–Friday at **18:30 America/New_York**, following U.S. daylight saving time. `Persistent=true` catches up a missed timer. The jobs layer must choose a completed session, handle market holidays and persist idempotent progress; the timer itself is not an exchange calendar. It performs research and Paper validation only.

The daily job enrolls default BUY candidates into an independent `structural_retest_v2` account. Verify that legacy automatic accounts only advance existing orders and positions under their original policy, and that accounts flagged `automation_disabled` stay read-only. Compare the old trade history before and after deployment; do not require a simulated fill when no candidate passes. See [Paper rules](../docs/RESEARCH_PLATFORM.md#paper-规则).

## Five-minute Paper schedule

After one manual price check succeeds, enable the separate timer:

```bash
sudo systemctl start multiedge-paper-monitor.service
sudo journalctl -u multiedge-paper-monitor.service --no-pager -n 40
sudo systemctl enable --now multiedge-paper-monitor.timer
sudo systemctl list-timers multiedge-paper-monitor.timer
```

`--enable-monitor` can activate it during later verified deployments. The timer wakes every five minutes from 09:30 through 16:05 New York time on weekdays. The shared NYSE schedule skips published holidays and limits routine checks to five minutes after the scheduled close, including early closes. `Persistent=false` avoids replaying timer ticks; decisions still require actual completed provider bars after registration. Missing, stale or discontinuous quotes pause affected processing and appear in `last-paper-monitor.json` and account records. Normalized bars and source hashes are retained under `/var/lib/multiedge/intraday_quotes`; source exchange delay may be unknown.

Check both `last-job.json` and `last-paper-monitor.json`: the daily job also runs late close reconciliation, and a successful scan does not guarantee complete intraday data. After a delayed Yahoo daily publication, the failed request can be retried for the same date; rejected responses do not block later valid data. See [data reliability](../docs/RESEARCH_PLATFORM.md#拉取可靠性).

## Independent forward Paper schedule

`multiedge-forward-paper.timer` runs the paired study. Its dedicated service executes a copy of the package under `/opt/multiedge-forward` as `multiedge-forward` and stores evidence under `/var/lib/multiedge-forward`. `/etc/multiedge-forward.conf` selects the registered experiment ID. The service restricts writes to its own directory and blocks access to `/var/lib/multiedge`.

The timer wakes the scheduler every minute. The scheduler checks each completed five-minute bar during the New York cash-equity session and retries an incomplete close briefly. It scans completed daily data from 16:30 New York time, retrying incomplete scans no sooner than twenty minutes. Published NYSE dates account for holidays and early closes. Yahoo receipts confirm actual session and market-data coverage. Missed checks leave evidence gaps. [NYSE trading hours and holiday calendar](https://www.nyse.com/trade/hours-calendars)

Use `systemctl status multiedge-forward-paper.timer` and `journalctl -u multiedge-forward-paper.service` to audit the schedule. The latest status is `scheduler-status.json` under the isolated directory. The `weekly-mra/week-YYYY-MM-DD.json` archive contains both immutable report IDs and the paired summary. To stop the isolated schedule, disable `multiedge-forward-paper.timer`.

Historical activation and rollout receipts remain in the [deployment archive](../docs/2026-11-18-DEPLOYMENT.md) and [v2 rollout](../docs/2026-11-19-V2-DEPLOYMENT.md). They do not establish the health of the current deployment.

## Inspect and roll back

```bash
sudo systemctl status multiedge multiedge-daily.timer multiedge-paper-monitor.timer
sudo journalctl -u multiedge -u multiedge-daily --no-pager -n 80
curl --fail http://127.0.0.1:8321/health
readlink -f /opt/multiedge/current
```

For a manual rollback, select a retained release and switch `/opt/multiedge/current` using a temporary symlink plus `mv -Tf`, then restart `multiedge`. The newer release contains `Caddyfile.before` and `.previous-units/` if the route or units also need restoring. Validate the restored Caddyfile before reloading. Keep `/var/lib/multiedge` in place; a code rollback does not reverse database migrations or erase research/Paper history. No release pruning or runtime-state deletion is automated.
