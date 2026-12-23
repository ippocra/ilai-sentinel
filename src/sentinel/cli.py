# SPDX-FileCopyrightText: 2026 Ippocra S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Sentinel CLI — enrollment, probe, collect, daemon."""

from __future__ import annotations

import argparse
import json
import logging
import os
import shlex
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import requests
from urllib.parse import urljoin

from sentinel import __version__
from sentinel.client import SentinelClient
from sentinel.config import DEFAULT_CONFIG_PATH, load_config, save_config
from sentinel.hardware import collect as hardware_collect
from sentinel.hardware import collect_raw
from sentinel.llm_probe import TokenCounter, probe as probe_llm
from sentinel.queue import OfflineQueue

logger = logging.getLogger(__name__)


def _setup_logging(log_level: str | None = None) -> None:
    """Configure root logging.

    Priority: explicit level > SENTINEL_LOG_LEVEL env var > INFO.
    """
    effective = log_level or os.environ.get("SENTINEL_LOG_LEVEL", "INFO")
    logging.basicConfig(
        level=getattr(logging, effective.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(sys.stderr)],
    )


# ── Custom argument types ──


class ServerURL(str):
    """Argparse type that validates http/https scheme."""

    def __new__(cls, value: str) -> ServerURL:
        if not value.startswith(("http://", "https://")):
            raise argparse.ArgumentTypeError(
                f"Server URL must include a scheme (http:// or https://). "
                f"Got: {value}"
            )
        return super().__new__(cls, value)


# ── CLI Commands ──


def cmd_enroll(args: argparse.Namespace) -> None:
    """Enroll this machine with Mothership using an enrollment code."""
    config = load_config(args.config)
    config_path = _config_path_from_args(args)

    config.server_url = args.server
    config.device_id = ""  # Will be set by enrollment

    fp = collect_raw()
    hostname = _get_hostname()

    client = SentinelClient(config.server_url, "")  # No token for enrollment
    result = client.enroll(
        code=args.code,
        hostname=hostname,
        sentinel_version=__version__,
        hermes_version=fp["raw"].get("hermes_version", ""),
    )

    if not result or "device_token" not in result:
        print("ERROR: Enrollment failed. Check server and code.", file=sys.stderr)
        sys.exit(1)

    token = result["device_token"]

    # Store credentials
    _save_token(token, config.auth.token_file)
    config.device_id = result.get("device_id", "")

    # Persist config to disk
    try:
        saved_path = save_config(config, config_path)
        print(f"✅ Enrolled successfully.")
        print(f"   Device ID: {result.get('device_id', '—')}")
        print(f"   Token stored at: {config.auth.token_file}")
        print(f"   Config saved at: {saved_path}")
        print(f"   ⚠️  Token will NOT be shown again.")
    except Exception as exc:
        print(f"✅ Enrolled successfully.")
        print(f"   Device ID: {result.get('device_id', '—')}")
        print(f"   Token stored at: {config.auth.token_file}")
        print(f"   ⚠️  Token will NOT be shown again.")
        print(f"   ⚠️  Warning: could not save config: {exc}")
        print(f"   Set SENTINEL_SERVER_URL env var to configure server.")


def cmd_run_once(args: argparse.Namespace) -> None:
    """Run a single metrics collection + submit cycle (for testing)."""
    config = load_config(args.config)
    token = _load_token(config.auth.token_file)
    if not token:
        print("ERROR: No device token found. Run 'enroll' first.", file=sys.stderr)
        sys.exit(1)

    client = SentinelClient(config.server_url, token)
    queue = OfflineQueue(config.queue.path, config.queue.max_days)

    # Collect hardware
    snapshot = hardware_collect()
    # Probe LLM (remote cloud endpoint first, then local ports)
    llm_results = probe_llm(
        config.llm.ports,
        config.llm.extra_urls,
        remote_url=config.llm.remote_url,
        remote_api_key=config.llm.remote_api_key,
        remote_model=config.llm.remote_model,
        auto_detect_remote=config.llm.auto_detect,
    )

    # Build payload
    payload = {
        **snapshot,
        "llm": llm_results,
    }

    # Try to submit
    success = False
    try:
        result = client.submit_metrics([payload])
        if result and result.get("created"):
            print(f"✅ Metrics submitted ({result['created']} snapshot(s))")
            success = True
    except requests.RequestException as exc:
        logger.error("Submit failed: %s", exc)

    if not success:
        queue.add(payload)
        print(f"⚠️  Submission failed — queued locally ({queue.size()} items waiting)")


def cmd_probe_llm(args: argparse.Namespace) -> None:
    """Probe for active LLM backends and print results."""
    config = load_config(args.config)
    ports = args.ports if args.ports else config.llm.ports
    urls = args.urls if args.urls else config.llm.extra_urls
    results = probe_llm(
        ports,
        urls,
        remote_url=config.llm.remote_url,
        remote_api_key=config.llm.remote_api_key,
        remote_model=config.llm.remote_model,
        auto_detect_remote=config.llm.auto_detect,
    )
    print(json.dumps(results, indent=2, default=str))


def cmd_collect_hardware(args: argparse.Namespace) -> None:
    """Collect hardware metrics and print results."""
    data = hardware_collect()
    print(json.dumps(data, indent=2, default=str))


def cmd_service(args: argparse.Namespace) -> None:
    """Service management."""
    config_file = str(_config_path_from_args(args))
    if args.action == "install":
        unit_path = _install_user_service(config_file)
        print(f"✅ Installed user service at {unit_path}")
        print("✅ Reloaded user systemd daemon")

        enable = args.yes
        if not args.yes and not args.no_enable:
            answer = input("Enable and start ilai-sentinel now? [y/N]: ").strip().lower()
            enable = answer in {"y", "yes"}

        if enable:
            _run_systemctl(["enable", "--now", "ilai-sentinel"])
            print("✅ Enabled and started ilai-sentinel")
        else:
            print("Skipped enable/start. Run this later if needed:")
            print("  systemctl --user enable --now ilai-sentinel")
    elif args.action == "uninstall":
        print(
            "Uninstall: run "
            "`systemctl --user disable --now ilai-sentinel && "
            "rm ~/.config/systemd/user/ilai-sentinel.service && "
            "systemctl --user daemon-reload`"
        )


def cmd_updates(args: argparse.Namespace) -> None:
    """Upgrade Sentinel and refresh its user-level service wiring."""
    config_file = str(_config_path_from_args(args))

    # --- 1. Upgrade the package, using the mechanism that matches HOW this
    # install was laid down. Boxes are provisioned by bootstrap.sh, which
    # builds a pinned 3.11 venv with `uv venv` + `uv pip install <repo>` — a
    # PLAIN venv, NOT a `uv tool` install. `uv tool upgrade ilai-sentinel` has
    # no record of that and always fails with "is not installed", so it must
    # NOT be the default here. We detect the real layout from the running
    # interpreter (sys.executable is the venv python) and pick:
    #   * venv (box / uv-managed)  ->  `uv pip install -U --python <venvpy> <repo>`
    #   * pip --user (dev / manual)->  `pip install -U ilai-sentinel`
    # An explicit --upgrade-command still wins (operator override); --skip-
    # package-upgrade skips the package step entirely (service refresh only).
    if args.skip_package_upgrade:
        pass
    elif args.upgrade_command:
        upgrade_command = shlex.split(args.upgrade_command)
    else:
        upgrade_command = _default_upgrade_command()
        if upgrade_command is None:
            print(
                "Could not auto-detect an upgrade mechanism (not a venv, no "
                "pip on PATH, and no --upgrade-command given). Re-run with an "
                "explicit command, e.g.:\n"
                "  sentinel updates --upgrade-command 'uv pip install -U --python "
                + sys.executable + " /home/" + os.environ.get("USER", "ilai") + "/src/ilai-sentinel'",
                file=sys.stderr,
            )
            sys.exit(1)
    if not args.skip_package_upgrade:
        if not args.upgrade_command:
            # Auto-detected venv installs reinstall from the local clone
            # (~/src/ilai-sentinel) — but bootstrap cloned it shallow at a
            # pinned tag, so without this fetch the clone can never move
            # forward and `updates` silently reinstalls the same version.
            repo = _local_repo_path()
            if repo is not None:
                _refresh_repo_to_latest_tag(repo)
        print(f"Updating package: {' '.join(upgrade_command)}")
        _run_command(upgrade_command, "package upgrade")

    # --- 2. Refresh the user service unit (idempotent re-install; no-op if the
    # ExecStart path is unchanged) and reload the user systemd daemon.
    service_command = [
        _sentinel_executable(),
        "--config",
        config_file,
        "service",
        "--action",
        "install",
        "--no-enable",
    ]
    print(f"Refreshing user service: {' '.join(service_command)}")
    _run_command(service_command, "user service refresh")

    # --- 3. Restart. The upgraded code only takes effect once the daemon
    # re-execs. When this runs INSIDE the running service (the normal case —
    # the systemd unit runs `sentinel … daemon`, so a `sentinel updates` issued
    # on the box is the daemon's own child), `systemctl restart ilai-sentinel`
    # would SIGTERM our own ancestor and we'd die mid-run before printing
    # anything. So: if we are the daemon's child, exit 0 and let the restart
    # we just triggered (or the operator's next restart) pick up the new code.
    # If we were NOT started by the service (e.g. a direct shell), do the
    # explicit restart ourselves.
    if args.no_restart:
        print("Skipped service restart. Run this later if needed:")
        print("  " + _manual_restart_command())
        return
    if _is_managed_by_systemd():
        print("Running under the ilai-sentinel service — leaving the restart to "
              "systemd (self-restart would kill this process). The upgraded code "
              "is live now that the unit was reloaded; restart the service to "
              "re-exec if it was already running the new binary.")
        print("  " + _manual_restart_command())
        return
    _run_systemctl(["restart", "ilai-sentinel"])
    print("✅ Restarted ilai-sentinel user service")


def cmd_status(args: argparse.Namespace) -> None:
    """Check sentinel status."""
    config = load_config(args.config)
    config_path = _config_path_from_args(args)
    token = _load_token(config.auth.token_file)
    has_token = bool(token)
    queue = OfflineQueue(config.queue.path, config.queue.max_days)

    print("Sentinel Status:")
    print(f"  Version: {__version__}")
    print(f"  Server: {config.server_url}")
    print(f"  Device ID: {config.device_id or 'not enrolled'}")
    print(f"  Token: {'configured' if has_token else 'NOT configured'}")
    print(f"  Offline queue: {queue.size()} items")
    print(f"  Config: {config_path}")


def cmd_logs(args: argparse.Namespace) -> None:
    """Show or follow user-service logs for Sentinel."""
    command = [
        "journalctl",
        "--user",
        "-u",
        "ilai-sentinel",
        "--no-pager",
        "-n",
        str(args.lines),
    ]
    if args.since:
        command.extend(["--since", args.since])
    if args.follow:
        command.append("-f")

    try:
        result = subprocess.run(command, check=False)
    except OSError as exc:
        print(f"ERROR: could not run journalctl: {exc}", file=sys.stderr)
        sys.exit(1)

    if result.returncode != 0:
        print(
            "ERROR: could not read Sentinel logs. Try manually:\n"
            "  journalctl --user -u ilai-sentinel -n 100",
            file=sys.stderr,
        )
        sys.exit(result.returncode or 1)


def cmd_doctor(args: argparse.Namespace) -> None:
    """Check local Sentinel setup and print actionable diagnostics."""
    config = load_config(args.config)
    config_path = _config_path_from_args(args)
    token = _load_token(config.auth.token_file)
    queue = OfflineQueue(config.queue.path, config.queue.max_days)
    sentinel_bin = shutil.which("sentinel") or str(Path.home() / ".local" / "bin" / "sentinel")
    unit_path = Path.home() / ".config" / "systemd" / "user" / "ilai-sentinel.service"
    service = _systemctl_user_show("ilai-sentinel")

    failures = 0
    warnings = 0

    def report(level: str, message: str) -> None:
        nonlocal failures, warnings
        icon = {"ok": "✅", "warn": "⚠️ ", "fail": "❌"}[level]
        print(f"{icon} {message}")
        if level == "fail":
            failures += 1
        elif level == "warn":
            warnings += 1

    print("Sentinel setup check:")
    report("ok", f"Version: {__version__}")
    report("ok" if config_path.exists() else "fail", f"Config file: {config_path}")
    report("ok" if config.server_url else "fail", f"Server URL: {config.server_url or 'missing'}")
    report("ok" if config.device_id else "warn", f"Device ID: {config.device_id or 'not enrolled'}")
    report(
        "ok" if token else "fail",
        f"Device token: {'configured' if token else 'missing'} ({config.auth.token_file})",
    )
    report("ok" if Path(sentinel_bin).exists() else "fail", f"Sentinel executable: {sentinel_bin}")
    report("ok" if unit_path.exists() else "fail", f"User service unit: {unit_path}")

    load_state = service.get("LoadState", "unknown")
    unit_file_state = service.get("UnitFileState", "unknown")
    active_state = service.get("ActiveState", "unknown")
    sub_state = service.get("SubState", "unknown")

    report("ok" if load_state == "loaded" else "fail", f"systemd load state: {load_state}")
    report("ok" if unit_file_state == "enabled" else "fail", f"systemd enable state: {unit_file_state}")
    report(
        "ok" if active_state == "active" else "fail",
        f"systemd active state: {active_state} ({sub_state})",
    )

    queue_size = queue.size()
    report(
        "ok" if queue_size == 0 else "warn",
        f"Offline queue: {queue_size} item(s) waiting at {config.queue.path}",
    )

    if failures or warnings:
        print("\nSuggested next steps:")
    if unit_file_state != "enabled" or active_state != "active":
        print("  systemctl --user enable --now ilai-sentinel")
    if queue_size:
        print("  sentinel logs -n 100")
        print("  sentinel run-once")
    if not token:
        print("  sentinel enroll --server <mothership-url> --code <enrollment-code>")

    sys.exit(1 if failures else 0)


def _backup_tick(client: SentinelClient, config) -> None:
    """Poll for a pending backup job and execute it.

    The full pipeline (archive the Hermes distribution, AES-256-GCM encrypt
    with the mothership-issued data key, upload to object storage, report
    completion) lives in :mod:`sentinel.backup`. A job failure is reported to
    mothership as ``status=failed`` and never crashes the daemon.
    """
    from .backup import BackupError, execute_backup

    # In tiered mode, tell mothership which tiers exist so it can return one
    # presigned PUT URL per tier key.
    tier_names = list(config.backup.tiers.keys()) if config.backup.tiers else None

    try:
        job_result = client.claim_backup_job(tier_names)
    except Exception as exc:
        logger.warning("Job poll error: %s", exc)
        return

    if not job_result or not job_result.get("job"):
        return

    job = job_result["job"]
    upload = job_result.get("upload", {})
    encryption = upload.get("encryption", {})
    job_id = job.get("id", "")
    logger.info("Backup job claimed: id=%s kind=%s", job_id, job.get("job_kind"))
    try:
        payload = execute_backup(
            client,
            config,
            job,
            upload,
            encryption,
        )
    except BackupError as exc:
        logger.error("Backup job %s failed: %s", job_id, exc)
        client.complete_backup_job(job_id, status="failed", output=str(exc))
        return
    except Exception as exc:  # noqa: BLE001 — never crash the daemon
        logger.exception("Backup job %s crashed: %s", job_id, exc)
        client.complete_backup_job(job_id, status="failed", output=str(exc))
        return

    logger.info(
        "Backup job %s uploaded: %d bytes, %d files, object=%s",
        job_id,
        payload["size_bytes"],
        payload["files_backed_up"],
        payload["object_key"],
    )
    try:
        client.complete_backup_job(job_id, **payload)
    except Exception as exc:
        logger.error("Backup job %s: upload OK but completion report failed: %s", job_id, exc)


def cmd_backup_now(args: argparse.Namespace) -> None:
    """Claim the next backup job and execute it immediately (no waiting)."""
    _setup_logging(args.log_level)
    config = load_config(args.config)
    token = _load_token(config.auth.token_file)
    if not token:
        print("ERROR: No device token found. Run 'enroll' first.", file=sys.stderr)
        sys.exit(1)

    client = SentinelClient(config.server_url, token)
    from .backup import BackupError, execute_backup

    tier_names = list(config.backup.tiers.keys()) if config.backup.tiers else None

    try:
        job_result = client.claim_backup_job(tier_names)
    except Exception as exc:
        print(f"ERROR: could not reach mothership: {exc}", file=sys.stderr)
        sys.exit(1)

    if not job_result or not job_result.get("job"):
        print("No pending backup job.")
        sys.exit(0)

    job = job_result["job"]
    upload = job_result.get("upload", {})
    encryption = upload.get("encryption", {})
    job_id = job.get("id", "")
    print(f"Backup job {job_id} claimed — running now...")
    try:
        payload = execute_backup(
            client, config, job, upload, encryption,
        )
    except BackupError as exc:
        print(f"ERROR: backup failed: {exc}", file=sys.stderr)
        client.complete_backup_job(job_id, status="failed", output=str(exc))
        sys.exit(1)

    print(
        f"✅ Backup uploaded: {payload['size_bytes']:,} bytes, "
        f"{payload['files_backed_up']} files\n   Object: {payload['object_key']}"
    )
    client.complete_backup_job(job_id, **payload)


def cmd_restore(args: argparse.Namespace) -> None:
    """Download a backup object and decrypt it.

    Two paths:

    * **Claim path** (``--claim <jwt>``) — the normal box-restore flow. The
      claim JWT is self-authenticating (its signature + expiry prove
      mothership minted it for THIS box), so it works on a fresh box that is
      not yet enrolled. It redeems the claim to fetch the DEK, downloads the
      object, verifies the checksum, and decrypts.
    * **Operator path** (``backup_id`` + ``object_key``) — legacy: requires an
      enrolled device token and asks mothership to unwrap the DEK for a given
      BackupLog.
    """
    _setup_logging(args.log_level)
    config = load_config(args.config)
    token = _load_token(config.auth.token_file)
    server_url = (args.server or config.server_url or os.environ.get("SENTINEL_SERVER_URL", "")).rstrip("/")
    if not server_url:
        print(
            "ERROR: no mothership URL configured. Use --server or set SENTINEL_SERVER_URL.",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.claim and not (args.backup_id and args.object_key):
        print(
            "ERROR: provide --claim <jwt> (box restore) or both backup_id and "
            "object_key (legacy operator path).",
            file=sys.stderr,
        )
        sys.exit(1)

    import base64  # noqa: F401  (kept: data key handling in restore_object)

    from .backup import restore_object

    if args.claim:
        # ── Claim path: self-authenticating, no enrollment required ────────
        data = _redeem_restore_claim(server_url, args.claim)
        data_key_b64 = data.get("data_key", "")
        if not data_key_b64:
            print("ERROR: mothership did not return a data key.", file=sys.stderr)
            sys.exit(1)
        object_key = data.get("object_key") or args.object_key
        if not object_key:
            print("ERROR: redeem response had no object_key.", file=sys.stderr)
            sys.exit(1)
        expected_checksum = data.get("checksum_sha256", "")
        dek_nonce = data.get("dek_nonce", "")
    else:
        # ── Legacy operator path: requires an enrolled device token ─────────
        if not token:
            print("ERROR: No device token found. Run 'enroll' first.", file=sys.stderr)
            sys.exit(1)
        client = SentinelClient(server_url, token)
        url = urljoin(server_url, f"/api/backup-jobs/{args.backup_id}/restore-key/")
        try:
            resp = client.session.post(url, headers={"Authorization": f"Bearer {token}"}, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            print(f"ERROR: could not fetch restore key: {exc}", file=sys.stderr)
            sys.exit(1)
        data_key_b64 = data.get("data_key") or data.get("plaintext_data_key", "")
        if not data_key_b64:
            print("ERROR: mothership did not return a data key.", file=sys.stderr)
            sys.exit(1)
        object_key = args.object_key
        expected_checksum = data.get("checksum_sha256", "")
        dek_nonce = data.get("dek_nonce", "")

    # 2. Download the object — the box has NO storage creds of its own.
    #    Mothership issued a presigned GET (download_url) in the redeem
    #    response; the box just GETs it with plain requests, exactly like the
    #    upload path (where mothership issues a presigned PUT).
    object_path = _download_backup_object(config, object_key, data.get("download_url", ""))

    # Verify the ciphertext integrity before decrypting (defense in depth —
    # the object may have been tampered with in transit or at rest).
    if expected_checksum:
        from .backup import _sha256

        actual = _sha256(object_path)
        if actual != expected_checksum:
            object_path.unlink(missing_ok=True)
            print(
                f"ERROR: checksum mismatch.\n  expected {expected_checksum}\n  got      {actual}",
                file=sys.stderr,
            )
            sys.exit(1)

    # 3. Decrypt.
    workdir = Path(config.backup.workdir)
    out = Path(args.out) if args.out else workdir / "restored"
    restore_object(object_path, out, data_key_b64, dek_nonce)
    print(f"✅ Restored to {out}")
    object_path.unlink(missing_ok=True)


def _download_backup_object(config, object_key: str, download_url: str) -> Path:
    """Fetch the encrypted backup object into the workdir. Returns the local path.

    The box holds NO object-storage credentials and NO boto3 — it only ever
    gets the file that mothership provides. Mothership signs a short-lived
    **presigned GET URL** (``download_url`` from the redeem response, mirroring
    the upload path's presigned PUT) and the box just ``requests.get``s it and
    streams to disk. If no URL was issued (storage unconfigured on mothership),
    there is nothing to download — fail with a clear error.

    Exposed as a seam so tests can substitute a fake download without touching
    the real bucket.
    """
    if not download_url:
        print(
            "ERROR: mothership did not provide a download URL for this backup "
            "(object storage unconfigured on mothership?). The box holds no "
            "storage credentials of its own, so it cannot fetch the object.",
            file=sys.stderr,
        )
        sys.exit(1)

    import requests

    workdir = Path(config.backup.workdir)
    workdir.mkdir(parents=True, exist_ok=True)
    object_path = workdir / (Path(object_key).name)
    print(f"Downloading {object_key} (presigned) ...")
    with requests.get(download_url, stream=True, timeout=600) as resp:
        resp.raise_for_status()
        with open(object_path, "wb") as fh:
            for chunk in resp.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    fh.write(chunk)
    return object_path


def _redeem_restore_claim(server_url: str, claim: str) -> dict:
    """Redeem a restore-claim JWT for its DEK.

    POST /api/backup/restore-claim/redeem/ {claim}. The claim is the
    self-authenticating credential — no device token needed (the box may not be
    enrolled yet). Returns the response dict (data_key, dek_nonce, object_key,
    checksum_sha256). Raises BackupError on any non-200.
    """
    from .backup import BackupError

    url = urljoin(server_url, "/api/backup/restore-claim/redeem/")
    try:
        resp = requests.post(url, json={"claim": claim}, timeout=30)
    except requests.RequestException as exc:
        raise BackupError(f"redeem request failed: {exc}") from exc
    if resp.status_code != 200:
        detail = ""
        try:
            detail = resp.json().get("detail", "")
        except Exception:
            pass
        raise BackupError(f"redeem failed (HTTP {resp.status_code}): {detail}")
    return resp.json()


def _maybe_report_token_usage(
    client: "SentinelClient",
    counter: "TokenCounter",
    probe_result: dict,
    logger: logging.Logger,
) -> None:
    """Diff cumulative token counters and report a session event if tokens moved.

    The mothership dashboard's token totals come from UsageSession rows, which
    are only created by the session-event endpoint. llama.cpp exposes
    cumulative token counters; by diffing them between probe cycles we can
    report the tokens consumed during the interval as a single session event.
    """
    delta = counter.sample(probe_result)
    if delta is None:
        return
    tokens_in, tokens_out = delta
    if tokens_in <= 0 and tokens_out <= 0:
        return
    # Report as a completed usage session: the interval's consumed tokens.
    event = {
        "action": "end",
        "model": "",
        "backend": "",
        "tokens_in": tokens_in,
        "tokens_out": tokens_out,
        "avg_latency_ms": 0,
        "tags": {"source": "sentinel-token-delta"},
    }
    try:
        result = client.submit_session_event(event)
        if result:
            logger.info(
                "Reported token usage: %d in / %d out", tokens_in, tokens_out
            )
        else:
            logger.warning("Token usage session event was not accepted")
    except Exception as exc:
        logger.warning("Failed to report token usage: %s", exc)


def cmd_daemon(args: argparse.Namespace) -> None:
    """Run the main daemon loop."""
    _setup_logging(args.log_level)
    config = load_config(args.config)
    token = _load_token(config.auth.token_file)

    if not token:
        logger.error("No device token found. Run 'enroll' first.")
        sys.exit(1)

    client = SentinelClient(config.server_url, token)
    queue = OfflineQueue(config.queue.path, config.queue.max_days)
    token_counter = TokenCounter()
    # Last successful backup-job poll (epoch seconds). The poll runs on its
    # own cadence (job_poll_interval_seconds, default 6h) independent of the
    # metrics interval, so a queued backup job is picked up within one poll
    # cycle even though the metrics loop ticks much more often.
    # None = "not polled yet": poll on the first cycle regardless of how
    # long the host has been up (monotonic() < interval on a fresh VM
    # otherwise suppresses the first poll entirely).
    last_job_poll = None

    logger.info(
        "Sentinel daemon starting (server=%s, interval=%ds, job-poll=%ds)",
        config.server_url,
        config.metrics_interval_seconds,
        config.job_poll_interval_seconds,
    )

    while True:
        try:
            # 1. Drain offline queue
            if queue.size() > 0:
                logger.info("Draining %d queued items...", queue.size())
                items = queue.drain_with_ids()
                for item_id, payload in items:
                    try:
                        result = client.submit_metrics([payload])
                        if result and result.get("created"):
                            queue.mark_delivered([item_id])
                            logger.info("Delivered queued item %d", item_id)
                    except Exception:
                        logger.warning("Failed to deliver queued item %d", item_id)

            # 2. Collect + submit metrics
            snapshot = hardware_collect()
            llm_results = probe_llm(
                config.llm.ports,
                config.llm.extra_urls,
                remote_url=config.llm.remote_url,
                remote_api_key=config.llm.remote_api_key,
                remote_model=config.llm.remote_model,
                auto_detect_remote=config.llm.auto_detect,
            )
            payload = {**snapshot, "llm": llm_results}

            try:
                result = client.submit_metrics([payload])
                if result and result.get("created"):
                    logger.info("Metrics submitted (%d snapshot(s))", result["created"])
                else:
                    queue.add(payload)
                    logger.warning("Metrics submission failed — queued")
            except requests.RequestException as exc:
                queue.add(payload)
                logger.warning("Metrics submit error: %s — queued", exc)

            # 3. Report token usage (diff of cumulative counters)
            _maybe_report_token_usage(client, token_counter, llm_results, logger)

            # 4. Check for backup jobs — on its own cadence, not every metrics
            # cycle. Backup jobs are low-frequency and the poll was previously
            # hitting /api/jobs/next/ once per metrics interval (default 60s),
            # which is 24x more often than needed. A network failure should not
            # delay the next attempt by a full interval, so the clock only
            # advances on a completed poll.
            now = time.monotonic()
            if last_job_poll is None or now - last_job_poll >= config.job_poll_interval_seconds:
                _backup_tick(client, config)
                last_job_poll = now

            # 5. Wait for next cycle
            time.sleep(config.metrics_interval_seconds)

        except KeyboardInterrupt:
            logger.info("Daemon stopped by user")
            break
        except Exception:
            logger.exception("Unexpected error in daemon loop")
            time.sleep(30)


# ── Helpers ──


def _save_token(token: str, path: str) -> None:
    """Save device token with restricted permissions."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    with open(p, "w") as f:
        f.write(token)
    os.chmod(p, 0o600)


def _service_unit(config_file: str) -> str:
    """Return the user-level systemd unit for Sentinel.

    ExecStart points at the sentinel executable in the SAME bin directory as
    the running interpreter. This works for BOTH install styles:
      * ``pip install --user``  ->  ~/.local/bin/sentinel
      * a ``uv``-managed venv   ->  <venv>/bin/sentinel   (the box pins 3.11)
    Hardcoding ``%h/.local/bin/sentinel`` (the old behaviour) breaks the venv
    path, because there the binary lives under the venv, not in ``~/.local``.
    ``sys.executable`` is always the interpreter that is running this very
    command, so its directory is the correct, install-independent location.
    """
    sentinel_bin = os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "sentinel")
    return f"""[Unit]
Description=Ippocra ILAI Sentinel
After=network-online.target
Wants=network-online.target

[Service]
Type=simple
ExecStart={sentinel_bin} --config {config_file} daemon
Restart=always
RestartSec=10
NoNewPrivileges=true
PrivateTmp=true

[Install]
WantedBy=default.target
"""


def _install_user_service(config_file: str) -> Path:
    """Write the user-level Sentinel systemd unit and reload user systemd."""
    unit_dir = Path.home() / ".config" / "systemd" / "user"
    unit_path = unit_dir / "ilai-sentinel.service"
    unit = _service_unit(config_file)

    try:
        unit_dir.mkdir(parents=True, exist_ok=True)
        unit_changed = not unit_path.exists() or unit_path.read_text() != unit
        if unit_changed:
            unit_path.write_text(unit)
        _run_systemctl(["daemon-reload"])
    except OSError as exc:
        print(f"ERROR: Could not install user service: {exc}", file=sys.stderr)
        sys.exit(1)

    return unit_path


def _user_systemctl_env() -> dict[str, str]:
    """Build the env for ``systemctl --user``.

    A bare (non-login / SSH) shell for the user has no ``XDG_RUNTIME_DIR`` and
    no ``DBUS_SESSION_BUS_ADDRESS`` set, so ``systemctl --user`` fails with
    ``Failed to connect to bus``. When the vars are missing we rehydrate them
    from ``loginctl show-user`` (the user's runtime dir must exist — it does
    once linger is enabled, which bootstrap does). Returns an empty dict when
    nothing needs rehydrating or the lookup fails (the caller then runs with
    the inherited env).
    """
    env = dict(os.environ)
    if env.get("XDG_RUNTIME_DIR") and env.get("DBUS_SESSION_BUS_ADDRESS"):
        return {}  # already in a proper user session
    user = os.environ.get("USER") or os.environ.get("LOGNAME") or ""
    if not user:
        return {}
    try:
        result = subprocess.run(
            ["loginctl", "show-user", user, "-p", "RuntimePath", "--value"],
            check=False, capture_output=True, text=True,
        )
    except OSError:
        return {}
    runtime = (result.stdout or "").strip()
    if not runtime or result.returncode != 0:
        return {}
    bus = f"unix:path={runtime}/bus"
    return {"XDG_RUNTIME_DIR": runtime, "DBUS_SESSION_BUS_ADDRESS": bus}


def _run_systemctl(args: list[str]) -> None:
    """Run a user-level systemctl command and exit cleanly on failure.

    The subprocess is given a user-bus env (see :func:`_user_systemctl_env`)
    so it works even when invoked from a bare shell without a login session.
    """
    command = ["systemctl", "--user", *args]
    try:
        subprocess.run(command, check=True, env=_user_systemctl_env() or None)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: {'systemctl --user ' + ' '.join(args)} failed with exit code {exc.returncode}", file=sys.stderr)
        sys.exit(exc.returncode or 1)
    except OSError as exc:
        print(f"ERROR: {'systemctl --user ' + ' '.join(args)} could not be started: {exc}", file=sys.stderr)
        sys.exit(1)


def _systemctl_user_show(unit: str) -> dict[str, str]:
    """Return selected systemd user-service properties, or empty data if unavailable."""
    command = [
        "systemctl",
        "--user",
        "show",
        unit,
        "--property",
        "LoadState,ActiveState,SubState,UnitFileState,FragmentPath,ExecMainStatus,NRestarts",
        "--no-pager",
    ]
    try:
        result = subprocess.run(command, check=False, capture_output=True, text=True)
    except OSError:
        return {}
    if result.returncode != 0:
        return {}
    properties: dict[str, str] = {}
    for line in result.stdout.splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            properties[key] = value
    return properties


def _run_command(command: list[str], label: str) -> None:
    """Run a command and exit cleanly on failure."""
    if not command:
        print(f"ERROR: {label} command is empty", file=sys.stderr)
        sys.exit(1)

    try:
        subprocess.run(command, check=True)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: {label} failed with exit code {exc.returncode}", file=sys.stderr)
        sys.exit(exc.returncode or 1)
    except OSError as exc:
        print(f"ERROR: {label} could not be started: {exc}", file=sys.stderr)
        sys.exit(1)


def _sentinel_executable() -> str:
    """Return the installed Sentinel executable path used by the user service."""
    user_bin = Path.home() / ".local" / "bin" / "sentinel"
    if user_bin.exists():
        return str(user_bin)
    return "sentinel"


def _read_self_cgroup() -> str:
    """Return the contents of /proc/self/cgroup (empty on any error).

    Indirected so tests can monkeypatch it without touching /proc.
    """
    try:
        with open("/proc/self/cgroup") as f:
            return f.read()
    except OSError:
        return ""


def _is_managed_by_systemd() -> bool:
    """True if this process is running under the ilai-sentinel systemd service.

    Signals, in order:
      1. our own cgroup path names ``ilai-sentinel.service`` (the unit we're
         being updated by) — the precise, preferred signal;
      2. ``$NOTIFY_SOCKET`` is set (Type=notify units only);
      3. we're under a user systemd session (``$XDG_RUNTIME_DIR`` + a
         ``user.slice`` cgroup).
    Returning False when unsure is the SAFE direction for `updates`: a
    false-negative triggers an explicit `systemctl restart` (harmless — the
    unit was just reloaded), whereas a false-positive would silently skip the
    restart and the new code would never load.
    """
    cgroup = _read_self_cgroup()
    if "ilai-sentinel.service" in cgroup:
        return True
    if os.environ.get("NOTIFY_SOCKET"):
        return True
    if os.environ.get("XDG_RUNTIME_DIR") and "user.slice" in cgroup:
        return True
    return False


def _manual_restart_command() -> str:
    """A ``systemctl --user`` restart that works from a bare SSH shell.

    A bare (non-login) shell has no ``XDG_RUNTIME_DIR`` /
    ``DBUS_SESSION_BUS_ADDRESS``, so a plain ``systemctl --user restart``
    fails with ``Failed to connect to bus``. Rehydrate both from
    ``loginctl`` first — the same values :func:`_user_systemctl_env`
    derives for internal calls. ``bash -lc`` is not a fix: SSH shells
    don't source the PAM runtime setup either.
    """
    return (
        'export XDG_RUNTIME_DIR=$(loginctl show-user "$USER" -p RuntimePath --value) '
        'DBUS_SESSION_BUS_ADDRESS="unix:path=$XDG_RUNTIME_DIR/bus"; '
        "systemctl --user restart ilai-sentinel"
    )


def _local_repo_path() -> Path | None:
    """The local clone bootstrap installed from, if present.

    Only the venv (box) layout installs from a local clone; dev installs
    use the package name and have nothing to refresh here.
    """
    repo = Path.home() / "src" / "ilai-sentinel"
    return repo if repo.exists() else None


def _refresh_repo_to_latest_tag(repo: Path) -> bool:
    """Fetch origin and move ``repo`` to the newest ``v*`` tag.

    Bootstrap clones with ``--depth 1 --branch <pinned tag>``, so the
    clone is a single shallow commit with no refs to move to. Without a
    fetch + checkout, ``uv pip install -U <repo>`` reinstalls exactly
    the version the box was provisioned with and ``sentinel updates``
    appears to succeed while changing nothing. Returns True when the
    clone is at (or was moved to) the latest tag. A fetch failure is a
    warning, not fatal: the install step still runs against the current
    checkout rather than stranding the box with no update at all.
    """
    def _git(*args: str, check: bool = False) -> subprocess.CompletedProcess:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, check=check,
        )

    try:
        fetch = _git("fetch", "--tags", "--depth", "1", "origin")
    except OSError as exc:
        print(f"WARNING: could not fetch ilai-sentinel tags from origin ({exc}); "
              f"reinstalling the current checkout at {repo}", file=sys.stderr)
        return False
    if fetch.returncode != 0:
        print(f"WARNING: git fetch of ilai-sentinel tags failed "
              f"(exit {fetch.returncode}); reinstalling the current checkout at {repo}",
              file=sys.stderr)
        return False

    tags = _git("tag", "--list", "v*", "--sort=-v:refname")
    latest = tags.stdout.splitlines()[0].strip() if tags.returncode == 0 and tags.stdout.strip() else ""
    if not latest:
        print(f"WARNING: no v* tags found in {repo} after fetch; reinstalling the current checkout",
              file=sys.stderr)
        return False

    current = _git("describe", "--tags", "--exact-match", "HEAD")
    if current.returncode == 0 and current.stdout.strip() == latest:
        print(f"ilai-sentinel clone already at latest tag {latest}")
        return True

    status = _git("status", "--porcelain")
    if status.returncode == 0 and status.stdout.strip():
        print(f"ERROR: {repo} has uncommitted changes — refusing to move it to "
              f"{latest}. Commit or stash them, then re-run `sentinel updates`.",
              file=sys.stderr)
        sys.exit(1)

    try:
        _git("checkout", "--quiet", latest, check=True)
    except subprocess.CalledProcessError as exc:
        print(f"ERROR: could not check out {latest} in {repo} (exit {exc.returncode})",
              file=sys.stderr)
        sys.exit(exc.returncode or 1)
    print(f"ilai-sentinel clone updated to {latest}")
    return True


def _default_upgrade_command() -> list[str] | None:
    """Pick the upgrade command that matches how THIS install was laid down.

    Boxes are provisioned by bootstrap.sh into a pinned 3.11 venv via
    ``uv venv`` + ``uv pip install <repo>`` — a plain venv, not a ``uv tool``
    install. So the right upgrade is ``uv pip install -U --python <venvpy>
    <repo>`` (or, if uv is unavailable, the venv's own pip). A non-venv
    (dev / ``pip install --user``) install upgrades via ``pip install -U``.
    Returns None if nothing sensible can be detected.
    """
    # Is the running interpreter a venv python? (sys.executable lives in <venv>/bin)
    exe_dir = os.path.dirname(os.path.abspath(sys.executable))
    in_venv = (os.path.basename(exe_dir) == "bin" and
               (Path(exe_dir, "..", "pyvenv.cfg").exists() or
                Path(os.path.dirname(exe_dir), "pyvenv.cfg").exists()))

    if in_venv:
        venv_py = sys.executable
        # Locate uv: the box installs it under ~/.local/bin; fall back to PATH.
        uv = Path.home() / ".local" / "bin" / "uv"
        if not uv.exists():
            uv_raw = shutil.which("uv") or ""
            uv = Path(uv_raw) if uv_raw else None
        uv_found = uv is not None and uv.exists()
        # The repo clone path bootstrap uses; fall back to the package name for
        # a plain `uv pip install -U` if the local clone is absent.
        user = os.environ.get("USER", "ilai")
        repo = Path.home() / "src" / "ilai-sentinel"
        if uv_found:
            target = str(repo) if repo.exists() else "ilai-sentinel"
            return [str(uv), "pip", "install", "-U", "--python", venv_py, target]
        # No uv -> use the venv's own pip to reinstall in place.
        pip = [venv_py, "-m", "pip"]
        target = str(repo) if repo.exists() else "ilai-sentinel"
        return [*pip, "install", "-U", target]

    # Non-venv (dev / pip --user): a plain `pip install -U ilai-sentinel`.
    pip = shutil.which("pip3") or shutil.which("pip")
    if pip:
        return [pip, "install", "-U", "ilai-sentinel"]
    return None


def _config_path_from_args(args: argparse.Namespace) -> Path:
    """Return the config path every command should use for this invocation."""
    if args.config:
        return Path(args.config).expanduser()
    return DEFAULT_CONFIG_PATH


def _load_token(path: str) -> str:
    """Load device token from file."""
    try:
        return Path(path).read_text().strip()
    except FileNotFoundError:
        return ""


def _get_hostname() -> str:
    return socket.gethostname() or "unknown"


# ── CLI Parser ──


def _add_global_options(parser: argparse.ArgumentParser) -> None:
    """Add global (non-command) options available to every subcommand."""
    parser.add_argument(
        "--config",
        default=None,
        help=f"Path to config file (default: {DEFAULT_CONFIG_PATH})",
    )
    parser.add_argument(
        "--log-level",
        choices=["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"],
        default=None,
        help="Logging level (default: INFO or SENTINEL_LOG_LEVEL env)",
    )


def build_parser() -> argparse.ArgumentParser:
    """Build and return the root argument parser."""
    parser = argparse.ArgumentParser(
        prog="sentinel",
        description="Ippocra ILAI Sentinel — local monitoring daemon",
        epilog="Use 'sentinel <command> --help' for per-command help.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
        help="Print the Sentinel version and exit",
    )
    _add_global_options(parser)

    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # ── enroll ──────────────────────────────────────────────────────
    p_enroll = subparsers.add_parser(
        "enroll",
        help="Enroll this machine with Mothership",
        description="Register with Mothership using an enrollment code.",
    )
    p_enroll.add_argument(
        "--server",
        required=True,
        type=ServerURL,
        metavar="URL",
        help="Mothership URL (must start with http:// or https://)",
    )
    p_enroll.add_argument(
        "--code",
        required=True,
        help="Enrollment code",
    )
    p_enroll.set_defaults(func=cmd_enroll)

    # ── run-once ────────────────────────────────────────────────────
    p_once = subparsers.add_parser(
        "run-once",
        help="Run a single metrics collection cycle",
        description="Collect hardware + LLM metrics and submit once (useful for testing).",
    )
    p_once.set_defaults(func=cmd_run_once)

    # ── probe-llm ───────────────────────────────────────────────────
    p_probe = subparsers.add_parser(
        "probe-llm",
        help="Probe for active LLM backends",
        description="Scan for running LLM servers and report what is found.",
    )
    p_probe.add_argument(
        "--ports",
        nargs="+",
        type=int,
        default=None,
        metavar="PORT",
        help="Ports to probe (default: configured llm.ports)",
    )
    p_probe.add_argument(
        "--urls",
        nargs="+",
        default=None,
        metavar="URL",
        help="Extra HTTP URLs to probe",
    )
    p_probe.set_defaults(func=cmd_probe_llm)

    # ── collect-hardware ────────────────────────────────────────────
    subparsers.add_parser(
        "collect-hardware",
        help="Collect hardware metrics",
        description="Gather hardware metrics (CPU, RAM, disk, GPU) and print as JSON.",
    ).set_defaults(func=cmd_collect_hardware)

    # ── backup-now ──────────────────────────────────────────────────
    p_backup = subparsers.add_parser(
        "backup-now",
        help="Run a backup immediately (claim next job, archive, encrypt, upload)",
        description=(
            "Claim the next queued backup job from mothership and execute it "
            "right now: archive the Hermes distribution, AES-256-GCM encrypt "
            "with the issued data key, upload to object storage, report completion."
        ),
    )
    p_backup.set_defaults(func=cmd_backup_now)

    # ── restore ─────────────────────────────────────────────────────
    p_restore = subparsers.add_parser(
        "restore",
        help="Download and decrypt a stored backup object",
        description=(
            "Restore a backup. Either pass --claim <jwt> (the normal box "
            "restore flow: the claim JWT is self-authenticating, works on a "
            "box that is not yet enrolled, and mothership hands over the DEK + "
            "object key + checksum) or use the legacy operator form with "
            "backup_id + object_key (requires an enrolled device token). The "
            "object is downloaded from object storage, its checksum verified, "
            "and it is decrypted locally."
        ),
    )
    p_restore.add_argument(
        "--claim",
        default=None,
        help=(
            "Restore-claim JWT (minted by mothership's restore-claim "
            "endpoint). Self-authenticating — no device token needed. When set, "
            "backup_id/object_key are not required (the redeem response "
            "carries the object key)."
        ),
    )
    p_restore.add_argument(
        "--server",
        default=None,
        type=ServerURL,
        metavar="URL",
        help="Override the configured mothership URL for this restore",
    )
    p_restore.add_argument(
        "backup_id",
        nargs="?",
        default=None,
        help="(legacy operator path) BackupLog id — from mothership dashboard",
    )
    p_restore.add_argument(
        "object_key",
        nargs="?",
        default=None,
        help="(legacy operator path) Object key in the bucket",
    )
    p_restore.add_argument(
        "--out",
        default=None,
        help="Output file path (default: <workdir>/restored)",
    )
    p_restore.set_defaults(func=cmd_restore)

    # ── daemon ──────────────────────────────────────────────────────
    p_daemon = subparsers.add_parser(
        "daemon",
        help="Run as a background daemon",
        description="Start the Sentinel daemon that collects metrics on a schedule.",
    )
    p_daemon.set_defaults(func=cmd_daemon)

    # ── service ─────────────────────────────────────────────────────
    p_service = subparsers.add_parser(
        "service",
        help="Service management",
        description="Install or manage a user-level systemd service unit.",
    )
    p_service.add_argument(
        "--action",
        choices=["install", "uninstall"],
        required=True,
        help="Service action",
    )
    install_mode = p_service.add_mutually_exclusive_group()
    install_mode.add_argument(
        "--yes",
        action="store_true",
        help="With --action install, enable and start without prompting",
    )
    install_mode.add_argument(
        "--no-enable",
        action="store_true",
        help="With --action install, install and reload without enabling or starting",
    )
    p_service.set_defaults(func=cmd_service)

    # ── updates ─────────────────────────────────────────────────────
    p_updates = subparsers.add_parser(
        "updates",
        help="Upgrade Sentinel and refresh the user service",
        description=(
            "Upgrade the package (auto-detecting the install layout: venv "
            "boxes vs pip/dev), reinstall the user systemd service unit, "
            "reload user systemd, and — when not already running under the "
            "service — restart it. When run from inside the service, it leaves "
            "the restart to systemd instead of killing its own process."
        ),
    )
    p_updates.add_argument(
        "--upgrade-command",
        default=None,
        help=(
            "Package upgrade command to run before service refresh. "
            "If omitted, auto-detected from the install layout: venv boxes "
            "use `uv pip install -U --python <venvpy> <repo>`; dev/pip installs "
            "use `pip install -U ilai-sentinel`."
        ),
    )
    p_updates.add_argument(
        "--skip-package-upgrade",
        action="store_true",
        help="Only refresh/restart the user service; do not run the package upgrade command",
    )
    p_updates.add_argument(
        "--no-restart",
        action="store_true",
        help="Refresh the service unit and reload systemd, but do not restart the service",
    )
    p_updates.set_defaults(func=cmd_updates)

    # ── status ──────────────────────────────────────────────────────
    p_status = subparsers.add_parser(
        "status",
        help="Check sentinel status",
        description="Show current enrollment, queue, and config status.",
    )
    p_status.set_defaults(func=cmd_status)

    # ── logs ────────────────────────────────────────────────────────
    p_logs = subparsers.add_parser(
        "logs",
        help="Show Sentinel user-service logs",
        description="Read ilai-sentinel logs from the user-level systemd journal.",
    )
    p_logs.add_argument(
        "-n",
        "--lines",
        type=int,
        default=100,
        help="Number of recent log lines to show (default: 100)",
    )
    p_logs.add_argument(
        "-f",
        "--follow",
        action="store_true",
        help="Follow live logs",
    )
    p_logs.add_argument(
        "--since",
        default=None,
        help='Only show logs since this time, e.g. "1 hour ago" or "2026-08-24"',
    )
    p_logs.set_defaults(func=cmd_logs)

    # ── doctor ──────────────────────────────────────────────────────
    p_doctor = subparsers.add_parser(
        "doctor",
        help="Check whether Sentinel is properly set up",
        description="Verify config, token, executable, user service, active state, and queue.",
    )
    p_doctor.set_defaults(func=cmd_doctor)

    return parser


def main(argv: list[str] | None = None) -> None:
    """CLI entry point.

    Args:
        argv: Optional list of arguments for testing. Defaults to ``sys.argv[1:]``.
    """
    _setup_logging()

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command is None:
        parser.print_help()
        sys.exit(0)

    # Run the selected command
    args.func(args)


if __name__ == "__main__":
    main()
