"""用临时账本验证图片副本的筛选、移入回收区和二次核验。"""
from contextlib import closing
import hashlib
import json
import os
import sqlite3

import pytest

from vococo.core import image_copy_cleanup as cleanup, storage_maintenance

_NOW = 1_800_000_000
_DAY = 86400
_IMAGE = b"library-image"


@pytest.fixture
def instance(tmp_path):
    for folder in ("images", "library/images"):
        (tmp_path / folder).mkdir(parents=True)
    with closing(sqlite3.connect(tmp_path / "state.db")) as db, db:
        db.execute("CREATE TABLE turns(images TEXT)")
    with closing(sqlite3.connect(tmp_path / "library.db")) as db, db:
        db.execute("CREATE TABLE library_items(storage_key TEXT, kind TEXT, inactive INT)")
        key = hashlib.sha256(_IMAGE).hexdigest() + ".png"
        db.execute("INSERT INTO library_items VALUES (?, 'image', 0)", (key,))
    original = tmp_path / "library/images" / key
    original.write_bytes(_IMAGE)
    return tmp_path, original


def _copy(data, number, *, content=_IMAGE, days=30):
    path = data / "images" / f"gen_20261101_120000_{number:06x}.png"
    path.write_bytes(content)
    os.utime(path, (_NOW - days * _DAY, _NOW - days * _DAY))
    return path


def _reference(data, encoded):
    with closing(sqlite3.connect(data / "state.db")) as db, db:
        db.execute("INSERT INTO turns VALUES (?)", (encoded,))


def test_default_off_and_preview_does_not_write(instance):
    data, _ = instance
    image = _copy(data, 1)
    assert cleanup.sweep(data, now=_NOW)["quarantined"] == 1
    assert "image_copies" not in storage_maintenance.maintain(data, now=_NOW)
    assert cleanup.sweep(data, now=_NOW, apply=True)["quarantined"] == 0
    assert image.exists() and not (data / cleanup._TRASH).exists()


def test_only_verified_unreferenced_old_generated_copies_are_quarantined(instance):
    data, original = instance
    (data / cleanup._MARKER).touch()
    eligible = _copy(data, 1)
    referenced = _copy(data, 2)
    _reference(data, json.dumps([referenced.name]))
    kept = [referenced, _copy(data, 3, days=29), _copy(data, 4, content=b"x" * len(_IMAGE))]
    kept.append(_copy(data, 5).rename(data / "images/12_0.png"))
    kept.append(_copy(data, 6).rename(data / "images" / ("ai_" + "a" * 32 + ".png")))
    hardlink = _copy(data, 7)
    os.link(hardlink, data / "linked")
    symlink = data / "images/gen_20261101_120000_000008.png"
    symlink.symlink_to(original)
    row = storage_maintenance.maintain(data, now=_NOW)["image_copies"]
    assert row["quarantined"] == 1 and row["purged"] == row["errors"] == 0
    backup, = (data / cleanup._TRASH).glob(f"*/{eligible.name}")
    assert not eligible.exists() and backup.read_bytes() == original.read_bytes() == _IMAGE
    assert all(path.exists() for path in [*kept, hardlink, symlink])


@pytest.mark.parametrize("change", [None, "corrupt", "deleted", "unregistered", "referenced"])
def test_purge_at_fourteen_days_requires_still_valid_original_and_no_reference(instance, change):
    data, original = instance
    (data / cleanup._MARKER).touch()
    image = _copy(data, 1)
    cleanup.sweep(data, now=_NOW, apply=True)
    trash = data / cleanup._TRASH
    backup, = trash.glob(f"*/{image.name}")
    moment = _NOW + 14 * _DAY
    assert cleanup.sweep(data, now=moment - 1, apply=True)["purged"] == 0
    if change == "corrupt":
        original.write_bytes(b"x" * len(_IMAGE))
    elif change == "deleted":
        original.unlink()
    elif change == "unregistered":
        with closing(sqlite3.connect(data / "library.db")) as db, db:
            db.execute("UPDATE library_items SET inactive=1")
    elif change == "referenced":
        _reference(data, json.dumps([image.name]))
    row = cleanup.sweep(data, now=moment, apply=True)
    assert row["purged"] == (change is None) and row["errors"] == (change is not None)
    assert backup.exists() == (change is not None)
    if change is None:
        assert not list(trash.iterdir()) and original.read_bytes() == _IMAGE


def test_bad_reference_blocks_all_moves_and_keeps_receipt(instance):
    data, _ = instance
    (data / cleanup._MARKER).touch()
    image = _copy(data, 1)
    _reference(data, "malformed")
    report = storage_maintenance.maintain(data, now=_NOW)
    assert report["image_copies"]["errors"] == 1 and report["errors"]
    assert image.exists() and not list((data / cleanup._TRASH).iterdir())


def test_symbolic_quarantine_is_rejected(instance):
    data, _ = instance
    (data / cleanup._MARKER).touch()
    image = _copy(data, 1)
    outside = data / "outside"
    outside.mkdir()
    (data / cleanup._TRASH).symlink_to(outside, target_is_directory=True)
    report = storage_maintenance.maintain(data, now=_NOW)
    assert report["image_copies"]["errors"] == 1
    assert image.exists() and not list(outside.iterdir())


def test_purge_continues_after_empty_images_directory_is_removed(instance):
    data, _ = instance
    (data / cleanup._MARKER).touch()
    _copy(data, 1)
    assert cleanup.sweep(data, now=_NOW, apply=True)["quarantined"] == 1
    (data / "images").rmdir()
    assert cleanup.sweep(data, now=_NOW + 14 * _DAY, apply=True)["purged"] == 1


def test_receipt_failure_preserves_quarantine_counts_for_alert(instance, monkeypatch):
    data, _ = instance
    (data / cleanup._MARKER).touch()
    image = _copy(data, 1)

    def fail_write(*args):
        raise OSError("回执写入空间不足")

    monkeypatch.setattr(storage_maintenance, "write_report", fail_write)
    row = storage_maintenance.maintain(data, now=_NOW)["image_copies"]
    assert row["quarantined"] == 1 and row["report_failed"] is True
    assert not image.exists()


def test_wait_stopped_requires_disabled_marker_and_preserves_backup(instance):
    data, _ = instance
    marker = data / cleanup._MARKER
    marker.touch()
    image = _copy(data, 1)
    cleanup.sweep(data, now=_NOW, apply=True)
    with pytest.raises(ValueError, match="先移开"):
        cleanup.wait_until_stopped(data)
    marker.rename(data / "disabled")
    cleanup.wait_until_stopped(data)
    assert cleanup.sweep(data, now=_NOW + 14 * _DAY, apply=True)["purged"] == 0
    backup, = (data / cleanup._TRASH).glob(f"*/{image.name}")
    backup.rename(image)
    assert image.read_bytes() == _IMAGE


@pytest.mark.anyio
async def test_notification_only_on_change_or_failure_and_respects_proactive_setting(monkeypatch):
    from unittest.mock import AsyncMock

    from vococo import config
    from vococo.core import alerts, repository_cleanup
    from vococo.gateway.adapters.web_push import PUSH

    notify, alert = AsyncMock(), AsyncMock()
    monkeypatch.setattr(PUSH, "notify", notify)
    monkeypatch.setattr(alerts, "alert", alert)
    monkeypatch.setattr(config, "PUSH_ON_PROACTIVE", False)
    await repository_cleanup._notify_image_copies({"image_copies": {"quarantined": 1}})
    notify.assert_not_awaited()
    monkeypatch.setattr(config, "PUSH_ON_PROACTIVE", True)
    await repository_cleanup._notify_image_copies({"image_copies": {"purged": 0}})
    notify.assert_not_awaited()
    await repository_cleanup._notify_image_copies({"image_copies": {"purged": 1}})
    notify.assert_awaited_once()
    await repository_cleanup._notify_image_copies({"image_copies": {"quarantined": 1, "report_failed": True}})
    alert.assert_awaited_once()
    assert "回执写入失败" in alert.await_args.args[2]
