# SPDX-FileCopyrightText: 2026 Ippocra S.r.l.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the Sentinel backup pipeline (archive, encrypt, upload)."""

from __future__ import annotations

import base64
import hashlib
import io
import secrets
import sqlite3
import tarfile
from pathlib import Path

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESSIV

from sentinel.backup import (
    BackupError,
    _build_tier_tar,
    _count_files,
    _sha256,
    _sqlite_hot_copy,
    build_archive,
    build_tiered_archive,
    encrypt_stream,
    execute_backup,
    restore_object,
)
from sentinel.config import Config


@pytest.fixture
def dek_b64() -> str:
    return base64.b64encode(secrets.token_bytes(32)).decode()


# ── Encryption roundtrip (AES-SIV) ──────────────────────────────────


class TestEncryptStream:
    def test_roundtrip(self, tmp_path, dek_b64):
        src = tmp_path / "plain"
        src.write_bytes(b"hello world" * 100)
        ct = tmp_path / "plain.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)

        assert len(nonce_hex) == 32  # 16 bytes hex (SIV)
        blob = ct.read_bytes()
        assert blob[:16].hex() == nonce_hex
        # seg_count at offset 16
        seg_count = int.from_bytes(blob[16:20], "big")
        assert seg_count == 1  # small file = 1 segment

        restored = tmp_path / "out"
        restore_object(ct, restored, dek_b64, nonce_hex)
        assert restored.read_bytes() == src.read_bytes()

    def test_roundtrip_multi_segment(self, tmp_path, dek_b64):
        """File > 32 MiB produces multiple segments."""
        big = secrets.token_bytes(300 * 1024 * 1024)  # 300 MiB → 10 segments
        src = tmp_path / "big"
        src.write_bytes(big)
        ct = tmp_path / "big.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)

        blob = ct.read_bytes()
        seg_count = int.from_bytes(blob[16:20], "big")
        assert seg_count == 10

        restored = tmp_path / "out"
        restore_object(ct, restored, dek_b64, nonce_hex)
        assert restored.read_bytes() == big

    def test_ciphertext_differs_from_plaintext(self, tmp_path, dek_b64):
        src = tmp_path / "p"
        src.write_bytes(b"secret payload that must not survive in the clear")
        ct = tmp_path / "p.enc"
        encrypt_stream(src, ct, dek_b64)
        assert b"secret payload" not in ct.read_bytes()

    def test_wrong_key_fails(self, tmp_path, dek_b64):
        src = tmp_path / "p"
        src.write_bytes(b"data")
        ct = tmp_path / "p.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)
        other_key = base64.b64encode(secrets.token_bytes(32)).decode()
        with pytest.raises(Exception):
            restore_object(ct, tmp_path / "out", other_key, nonce_hex)

    def test_nonce_mismatch_rejected(self, tmp_path, dek_b64):
        src = tmp_path / "p"
        src.write_bytes(b"data")
        ct = tmp_path / "p.enc"
        encrypt_stream(src, ct, dek_b64)
        with pytest.raises(BackupError, match="nonce mismatch"):
            restore_object(ct, tmp_path / "out", dek_b64, "0" * 32)

    def test_invalid_key_length(self, tmp_path):
        src = tmp_path / "p"
        src.write_bytes(b"data")
        with pytest.raises(BackupError, match="invalid data key"):
            encrypt_stream(src, tmp_path / "x", base64.b64encode(b"short").decode())

    def test_restore_streams_without_loading_whole_file(self, tmp_path, dek_b64, monkeypatch):
        """Regression: restore_object used Path.read_bytes() + a list of
        every decrypted segment + b"".join — ~3x the file in RAM, OOM-killed
        on 2 GiB boxes. It must stream segment by segment."""
        src = tmp_path / "plain"
        src.write_bytes(secrets.token_bytes(1024 * 1024))
        ct = tmp_path / "plain.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)

        original_read_bytes = Path.read_bytes

        def _forbidden(self, *args, **kwargs):
            raise AssertionError("restore_object must not load the whole file into memory")

        monkeypatch.setattr(Path, "read_bytes", _forbidden)
        try:
            restore_object(ct, tmp_path / "out", dek_b64, nonce_hex)
        finally:
            monkeypatch.setattr(Path, "read_bytes", original_read_bytes)
        assert (tmp_path / "out").read_bytes() == src.read_bytes()

    def test_truncated_ciphertext_fails_and_leaves_no_partial_output(self, tmp_path, dek_b64):
        src = tmp_path / "plain"
        src.write_bytes(b"x" * 1024)
        ct = tmp_path / "plain.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)
        ct.write_bytes(ct.read_bytes()[:-10])  # chop the tail of the segment
        with pytest.raises(BackupError, match="truncated"):
            restore_object(ct, tmp_path / "out", dek_b64, nonce_hex)
        assert not (tmp_path / "out").exists()

    def test_large_file_over_2gb(self, tmp_path, dek_b64):
        """AES-GCM caps at 2 GiB; segmented SIV must not."""
        src = tmp_path / "big"
        # Write 2.1 GiB in 64 MiB chunks
        chunk = b"\x00" * (64 * 1024 * 1024)
        with open(src, "wb") as f:
            for _ in range(33):  # 33 × 64 MiB ≈ 2.1 GiB
                f.write(chunk)
        ct = tmp_path / "big.enc"
        nonce_hex = encrypt_stream(src, ct, dek_b64)

        blob = ct.read_bytes()
        seg_count = int.from_bytes(blob[16:20], "big")
        assert seg_count == 66  # 33 × 64 MiB / 32 MiB per segment

        restored = tmp_path / "out"
        restore_object(ct, restored, dek_b64, nonce_hex)
        assert restored.stat().st_size == src.stat().st_size


# ── SQLite hot copy ─────────────────────────────────────────────────


class TestSqliteHotCopy:
    def test_snapshot_is_valid_db(self, tmp_path):
        src = tmp_path / "live.db"
        conn = sqlite3.connect(str(src))
        conn.execute("CREATE TABLE t (x INTEGER)")
        conn.execute("INSERT INTO t VALUES (1),(2),(3)")
        conn.commit()

        dst = tmp_path / "snapshot.db"
        _sqlite_hot_copy(src, dst)

        # Snapshot must be openable and contain the data
        check = sqlite3.connect(str(dst))
        rows = check.execute("SELECT * FROM t ORDER BY x").fetchall()
        check.close()
        assert rows == [(1,), (2,), (3,)]
        conn.close()


# ── Tiered archive builder ──────────────────────────────────────────


class TestBuildTierTar:
    def test_basic_tier(self, tmp_path):
        hermes = tmp_path / "hermes"
        (hermes / "sessions" / "abc").mkdir(parents=True)
        (hermes / "sessions" / "abc" / "thread.jsonl").write_text("line1\nline2\n")
        (hermes / "mnemosyne_data").mkdir(parents=True)
        (hermes / "mnemosyne_data" / "mem.db").write_bytes(b"not-a-real-db")
        (hermes / "skills" / "my-skill").mkdir(parents=True)
        (hermes / "skills" / "my-skill" / "SKILL.md").write_text("# Skill")

        tar_path = tmp_path / "out.tar"
        count, _ = _build_tier_tar(
            hermes,
            ["sessions", "skills", "mnemosyne_data"],
            [],
            tar_path,
        )
        assert count == 3
        with tarfile.open(tar_path, "r") as tf:
            names = tf.getnames()
        assert any("thread.jsonl" in n for n in names)
        assert any("SKILL.md" in n for n in names)

    def test_excludes_respected(self, tmp_path):
        hermes = tmp_path / "hermes"
        (hermes / "sessions" / "abc").mkdir(parents=True)
        (hermes / "sessions" / "abc" / "thread.jsonl").write_text("data")
        (hermes / "attachments").mkdir(parents=True)
        (hermes / "attachments" / "file.pdf").write_bytes(b"%PDF")

        tar_path = tmp_path / "out.tar"
        count, _ = _build_tier_tar(
            hermes,
            ["sessions", "attachments"],
            ["attachments"],
            tar_path,
        )
        assert count == 1  # only the session file
        with tarfile.open(tar_path, "r") as tf:
            names = tf.getnames()
        assert not any("attachments" in n for n in names)

    def test_sqlite_hot_copy_in_tier(self, tmp_path):
        """A .db file inside a tier must be hot-copied, not raw-copied."""
        hermes = tmp_path / "hermes"
        db_dir = hermes / "mnemosyne_data"
        db_dir.mkdir(parents=True)
        db_path = db_dir / "mem.db"
        conn = sqlite3.connect(str(db_path))
        conn.execute("CREATE TABLE m (id INTEGER)")
        conn.execute("INSERT INTO m VALUES (42)")
        conn.commit()
        conn.close()  # close so the file is stable for hot-copy

        tar_path = tmp_path / "out.tar"
        count, _ = _build_tier_tar(hermes, ["mnemosyne_data"], [], tar_path)
        assert count == 1

        # Extract and verify the DB is valid
        with tarfile.open(tar_path, "r") as tf:
            member = tf.extractfile("mnemosyne_data/mem.db")
            extracted = tmp_path / "extracted.db"
            extracted.write_bytes(member.read())
        check = sqlite3.connect(str(extracted))
        assert check.execute("SELECT id FROM m").fetchone() == (42,)
        check.close()


# ── build_tiered_archive ────────────────────────────────────────────


class TestBuildTieredArchive:
    def test_produces_one_tar_per_tier(self, tmp_path, monkeypatch):
        fake_home = tmp_path / "home"
        (fake_home / ".hermes" / "sessions").mkdir(parents=True)
        (fake_home / ".hermes" / "sessions" / "s1").mkdir()
        (fake_home / ".hermes" / "sessions" / "s1" / "t.jsonl").write_text("x")
        (fake_home / ".hermes" / "skills").mkdir()
        (fake_home / ".hermes" / "skills" / "s").mkdir()
        (fake_home / ".hermes" / "skills" / "s" / "SKILL.md").write_text("# S")
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        workdir = tmp_path / "work"
        tiers = {
            "core": {"paths": ["skills"], "exclude": []},
            "sessions": {"paths": ["sessions"], "exclude": []},
        }
        results = build_tiered_archive(workdir, tiers)
        assert len(results) == 2
        names = {r["tier"] for r in results}
        assert names == {"core", "sessions"}
        for r in results:
            assert r["path"].exists()
            assert r["size"] > 0
            assert r["files"] > 0

    def test_empty_tier_skipped(self, tmp_path, monkeypatch):
        fake_home = tmp_path / "home"
        (fake_home / ".hermes" / "sessions").mkdir(parents=True)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: fake_home))

        results = build_tiered_archive(
            tmp_path / "work",
            {"empty": {"paths": ["nonexistent"], "exclude": []}},
        )
        assert results == []


# ── execute_backup tiered upload dispatch ───────────────────────────
#
# Regression: PR #27 shipped a per-tier mothership_api fallback that set
# strategy but never set upload_url, so _upload_api crashed with
# KeyError('upload_url') before any network call. Tiers have no valid API
# fallback (the endpoint stores at the base key and would clobber other
# tiers), so a missing presigned URL must fail closed.


class _FakeClient:
    def __init__(self):
        self.server_url = "https://mothership.test"
        self.device_token = "tok"


def _tiered_config(tmp_path) -> Config:
    cfg = Config()
    cfg.backup.workdir = str(tmp_path / "work")
    cfg.backup.tiers = {
        "core": {"paths": ["skills"], "exclude": []},
        "sessions": {"paths": ["sessions"], "exclude": []},
    }
    return cfg


def _tiered_home(tmp_path) -> None:
    (tmp_path / "home" / ".hermes" / "sessions" / "s1").mkdir(parents=True)
    (tmp_path / "home" / ".hermes" / "sessions" / "s1" / "t.jsonl").write_text("x")
    (tmp_path / "home" / ".hermes" / "skills" / "s").mkdir(parents=True)
    (tmp_path / "home" / ".hermes" / "skills" / "s" / "SKILL.md").write_text("# S")


class TestExecuteBackupTiered:
    def test_puts_each_tier_to_its_presigned_url(self, tmp_path, monkeypatch, dek_b64):
        _tiered_home(tmp_path)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
        cfg = _tiered_config(tmp_path)

        base = "ilai-backups/1/2026/12/01/job.tar.gz.enc"
        urls = {
            f"{base}.{t}": f"https://cos.test/put/{t}" for t in ("core", "sessions")
        }
        upload = {
            "strategy": "presigned_put",
            "object_key": base,
            "tier_uploads": [
                {"object_key": k, "url": v} for k, v in urls.items()
            ],
        }
        encryption = {"plaintext_data_key": dek_b64, "wrapped_data_key": "wrapp"}

        calls = []

        def fake_presigned(u, path):
            calls.append((u["object_key"], u["url"]))

        monkeypatch.setattr("sentinel.backup._upload_presigned", fake_presigned)

        payload = execute_backup(_FakeClient(), cfg, {"id": "job"}, upload, encryption)
        assert payload["status"] == "success"
        assert {c[0] for c in calls} == set(urls)
        for key, url in calls:
            assert url == urls[key]
        tiers = {t["tier"] for t in payload["tiers"]}
        assert tiers == {"core", "sessions"}

    def test_missing_tier_url_fails_closed(self, tmp_path, monkeypatch, dek_b64):
        """A tier without a presigned URL must raise, not hit the API path."""
        _tiered_home(tmp_path)
        monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
        cfg = _tiered_config(tmp_path)

        base = "ilai-backups/1/2026/12/01/job.tar.gz.enc"
        # Only 'core' gets a URL; 'sessions' is missing.
        upload = {
            "strategy": "presigned_put",
            "object_key": base,
            "tier_uploads": [
                {"object_key": f"{base}.core", "url": "https://cos.test/put/core"},
            ],
        }
        encryption = {"plaintext_data_key": dek_b64, "wrapped_data_key": "wrapp"}

        def must_not_run(*a, **k):
            raise AssertionError("API fallback must not be used for tiers")

        monkeypatch.setattr("sentinel.backup._upload_api", must_not_run)
        # Stub the presigned PUT too so 'core' (which has a URL) never makes
        # a real network call before 'sessions' trips the missing-URL check.
        monkeypatch.setattr("sentinel.backup._upload_presigned", lambda u, p: None)

        with pytest.raises(BackupError, match="no presigned URL for tier"):
            execute_backup(_FakeClient(), cfg, {"id": "job"}, upload, encryption)


# ── build_archive excludes (legacy monolithic path) ────────────────────


class TestBuildArchiveExcludes:
    def test_toolchains_and_snapshots_excluded_live_state_kept(self, tmp_path, monkeypatch):
        """Re-downloadable toolchains must not bloat the archive.

        Regression: poseidon's archive was 4.09 GB (tools/ + installs/
        environments + .git packs + state-snapshots) and every presigned
        PUT to Seeweb COS failed with HTTP 503. Live state.db files and
        skills must still be backed up.
        """
        home = tmp_path / "home"
        hermes = home / ".hermes"
        # Bulk that must be excluded.
        (hermes / "tools" / "chromium-1254").mkdir(parents=True)
        (hermes / "tools" / "chromium-1254" / "chrome").write_bytes(b"bin" * 100)
        (hermes / "installs" / "abc" / "environments").mkdir(parents=True)
        (hermes / "installs" / "abc" / "environments" / "venv").write_bytes(b"venv")
        (hermes / "hermes-agent" / ".git" / "objects" / "pack").mkdir(parents=True)
        (hermes / "hermes-agent" / ".git" / "objects" / "pack" / "pack-1.pack").write_bytes(b"pack")
        (hermes / "state-snapshots" / "20260101").mkdir(parents=True)
        (hermes / "state-snapshots" / "20260101" / "state.db").write_bytes(b"snapshot")
        (hermes / "profiles" / "p1" / "state-snapshots").mkdir(parents=True)
        (hermes / "profiles" / "p1" / "state-snapshots" / "state.db").write_bytes(b"snapshot")
        # Recovery state that must be kept.
        (hermes / "skills" / "s").mkdir(parents=True)
        (hermes / "skills" / "s" / "SKILL.md").write_text("# Skill")
        (hermes / "state.db").write_bytes(b"live-db")
        (hermes / "profiles" / "p1").mkdir(parents=True, exist_ok=True)
        (hermes / "profiles" / "p1" / "state.db").write_bytes(b"profile-live-db")
        sentinel_state = home / ".local" / "share" / "ilai-sentinel"
        sentinel_state.mkdir(parents=True)
        (sentinel_state / "device.token").write_text("tok")

        monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
        archive_path, _size = build_archive(tmp_path / "work")

        with tarfile.open(archive_path, "r:gz") as tf:
            names = tf.getnames()
        assert ".hermes/state.db" in names
        assert ".hermes/profiles/p1/state.db" in names
        assert ".hermes/skills/s/SKILL.md" in names
        assert ".local/share/ilai-sentinel/device.token" in names
        assert not any("/tools/" in n for n in names), names
        assert not any("/installs/" in n for n in names), names
        assert not any("/.git/" in n for n in names), names
        assert not any("state-snapshots" in n for n in names), names


# ── Helpers ─────────────────────────────────────────────────────────


class TestHelpers:
    def test_files_counted(self, tmp_path):
        a = tmp_path / "a.tar.gz"
        with tarfile.open(a, "w:gz") as tar:
            for name in ("x.txt", "y.txt"):
                info = tarfile.TarInfo(name)
                info.size = 1
                tar.addfile(info, io.BytesIO(b"x"))
        assert _count_files(a) == 2

    def test_sha256_matches_hashlib(self, tmp_path):
        p = tmp_path / "f"
        p.write_bytes(b"abc123")
        assert _sha256(p) == hashlib.sha256(b"abc123").hexdigest()
