import os
import time
from datetime import date

from services.ingestion.utils.staging import (
    STAGING_DIRNAME,
    STAGING_MAX_AGE_SECONDS,
    stage_path,
    sweep_staging,
)


def test_stage_path_in_ingest_dir_with_date_prefix(tmp_path):
    p = stage_path(tmp_path, "my photo.jpg")
    assert p.parent == tmp_path / STAGING_DIRNAME
    assert p.name == f"{date.today().isoformat()}_my_photo.jpg"
    assert p.parent.is_dir()


def test_stage_path_avoids_collisions(tmp_path):
    first = stage_path(tmp_path, "a.pdf")
    first.write_bytes(b"x")
    second = stage_path(tmp_path, "a.pdf")
    assert second != first
    assert second.name.endswith("_a_1.pdf")


def test_sweep_removes_only_old_files(tmp_path):
    d = tmp_path / STAGING_DIRNAME
    d.mkdir()
    old = d / "old.jpg"
    new = d / "new.jpg"
    old.write_bytes(b"o")
    new.write_bytes(b"n")
    past = time.time() - STAGING_MAX_AGE_SECONDS - 60
    os.utime(old, (past, past))

    assert sweep_staging(d) == 1
    assert not old.exists()
    assert new.exists()


def test_stage_path_sweeps_old_files(tmp_path):
    d = tmp_path / STAGING_DIRNAME
    d.mkdir()
    old = d / "stale.png"
    old.write_bytes(b"o")
    past = time.time() - STAGING_MAX_AGE_SECONDS - 60
    os.utime(old, (past, past))

    stage_path(tmp_path, "fresh.png")
    assert not old.exists()


def test_sweep_missing_dir_is_noop(tmp_path):
    assert sweep_staging(tmp_path / "nope") == 0
