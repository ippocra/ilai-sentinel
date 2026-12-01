# SPDX-FileCopyrightText: 2026 Ippocra S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""HTTP client for communicating with Mothership API."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urljoin

import requests

from sentinel import __version__

logger = logging.getLogger(__name__)


class SentinelClient:
    """Thin HTTP client for Mothership endpoints."""

    def __init__(self, server_url: str, device_token: str):
        self.server_url = server_url.rstrip("/")
        self.device_token = device_token
        self.session = requests.Session()
        self.session.headers.update({
            "Content-Type": "application/json",
            "Accept": "application/json",
        })

    def _token(self) -> str:
        return self.device_token

    def _with_sentinel_version(self, data: dict[str, Any]) -> dict[str, Any]:
        """Return a POST body annotated with the running Sentinel version.

        The mothership stores this in `reporter_version`; we send both keys so
        older and newer backends each find the field they expect.
        """
        return {
            "sentinel_version": __version__,
            "reporter_version": __version__,
            **data,
        }

    def _snapshot_with_sentinel_version(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Return a metrics snapshot annotated with the running Sentinel version.

        The mothership's metrics ingestion reads `reporter_version`; send both
        keys so the fleet dashboard's Sentinel column is populated. The
        `reporter_version` mirrors the snapshot's own `sentinel_version` when
        present so the two stay consistent, falling back to the module version
        otherwise.
        """
        version = snapshot.get("sentinel_version", __version__)
        return {
            "sentinel_version": version,
            "reporter_version": version,
            **snapshot,
        }

    def _post(self, path: str, data: dict[str, Any], timeout: int = 30) -> dict[str, Any] | None:
        url = urljoin(self.server_url, path)
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            resp = self.session.post(
                url,
                json=self._with_sentinel_version(data),
                headers=headers,
                timeout=timeout,
            )
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            logger.error("Sentinel API POST %s failed: %s", path, exc)
            return None

    def _get(self, path: str, timeout: int = 10) -> dict[str, Any] | None:
        url = urljoin(self.server_url, path)
        headers = {"Authorization": f"Bearer {self._token()}"}
        try:
            resp = self.session.get(url, headers=headers, timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            logger.error("Sentinel API GET %s failed: %s", path, exc)
            return None

    # ── Enrollment ──

    def enroll(
        self,
        code: str,
        hostname: str,
        sentinel_version: str = __version__,
        hermes_version: str = "",
    ) -> dict[str, Any] | None:
        """Exchange enrollment code for device token."""
        url = urljoin(self.server_url, "/api/enroll/")
        try:
            resp = self.session.post(url, json={
                "code": code,
                "hostname": hostname,
                "sentinel_version": sentinel_version,
                "reporter_version": sentinel_version,
                "hermes_version": hermes_version,
            }, timeout=30)
            resp.raise_for_status()
            return resp.json()
        except requests.RequestException as exc:
            logger.error("Enrollment failed: %s", exc)
            return None

    # ── Sentinel endpoints ──

    def heartbeat(
        self,
        status: str = "online",
        sentinel_version: str | None = None,
        hermes_version: str = "",
        llm_info: dict | None = None,
    ) -> dict | None:
        return self._post("/api/heartbeat/", {
            "status": status,
            "sentinel_version": sentinel_version or __version__,
            "reporter_version": sentinel_version or __version__,
            "hermes_version": hermes_version,
            "llm": llm_info,
        })

    def submit_metrics(self, snapshots: list[dict]) -> dict | None:
        versioned_snapshots = [self._snapshot_with_sentinel_version(snapshot) for snapshot in snapshots]
        return self._post("/api/metrics/", {"snapshots": versioned_snapshots})

    def submit_hardware_profile(self, profile: dict) -> dict | None:
        return self._post("/api/hardware-profile/", {"profile": profile})

    def submit_session_event(self, event: dict) -> dict | None:
        return self._post("/api/session-event/", {"event": event})

    def claim_backup_job(self, tier_names: list[str] | None = None) -> dict | None:
        """Claim the next backup job.

        When ``tier_names`` is provided (tiered mode), mothership returns one
        presigned PUT URL per tier key in ``upload.tier_uploads``.
        """
        data = {}
        if tier_names:
            data["tiers"] = tier_names
        return self._post("/api/jobs/next/", data)

    def complete_backup_job(self, job_id: str, status: str = "success", **kwargs) -> dict | None:
        data = {"status": status, **kwargs}
        return self._post(f"/api/backup-jobs/{job_id}/complete/", data)
