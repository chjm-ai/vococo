"""下载快照到期、恢复、清除以及受鉴权和会话约束的卡片操作。"""
import sqlite3

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
import pytest

from vococo import config
from vococo.core import storage_maintenance
from vococo.gateway.adapters.web import WebAdapter
from vococo.memory import _db, artifact_retention as retention, session_store as store

_DAY = 86400
_NOW = 1_800_000_000
_HTML = b"<!doctype html><p>preview</p>"


def _artifact(name, *, ago=30, content=b"keep these bytes", finish=True, delivery=True):
    key = config.resolve_session_key("web", "retention")
    turn = store.start_turn(key, "保留聊天和用户上传文件")
    entry = store.append_artifact(key, turn, name, "测试文件", content)
    if finish:
        store.finish_turn(turn, "保留回复")
    with _db.conn() as db:
        db.execute("UPDATE turns SET ts=?,files=? WHERE id=?",
                   (_NOW - 120 * _DAY, '[{"name":"用户上传.zip","file":"1_0.zip"}]', turn))
        db.execute("UPDATE artifact_retention SET delivered_at=? WHERE artifact_id=?",
                   (_NOW - ago * _DAY if delivery else None, entry["id"]))
    return key, turn, entry["id"]


def _state(record):
    key, turn, artifact_id = record
    return next(item.get("retention") for item in store.turn_artifacts(key, turn) if item["id"] == artifact_id)


def _enabled():
    (config.DATA_DIR / config.ARTIFACT_RETENTION_FILE).touch()


def test_enabling_retention_requires_instance_config_approval(isolated):
    from vococo.core import permissions
    from vococo.tools import danger

    marker = config.DATA_DIR / config.ARTIFACT_RETENTION_FILE
    expected = ("escalate", danger.PERMISSION_CONFIG_REASON, True)
    assert danger.PERMISSION_CONFIG_REASON in permissions.KEEP_ASKING
    assert danger.classify("Write", {"file_path": str(marker)}, str(isolated)) == expected
    assert danger.classify("Bash", {"command": f"touch {marker}"}, str(isolated)) == expected


def test_daily_expiry_only_touches_eligible_finished_deliveries(isolated):
    old = [_artifact("OLD.ZIP"), _artifact("legacy.docx", delivery=False), _artifact("Makefile")]
    fresh, running, media = _artifact("new.py", ago=29), _artifact("active.sql", finish=False), _artifact("clip.mp4")
    pinned, restarting = _artifact("keep.md"), _artifact("recovery.html")
    store.update_artifact_retention(pinned[0], pinned[2], "pin")
    with _db.conn() as db:
        db.execute("UPDATE turns SET restart_recovery=4 WHERE id=?", (restarting[1],))
        db.execute("UPDATE turns SET restart_recovery=2 WHERE id=?", (old[-1][1],))
    assert "artifact_retention" not in storage_maintenance.maintain(config.DATA_DIR, now=_NOW)
    assert all(_state(item) == "active" for item in old)
    _enabled()
    row = storage_maintenance.maintain(config.DATA_DIR, now=_NOW)["artifact_retention"]
    assert row["expired"] == 3 and row["purged"] == 0
    assert all(_state(item) == "expired" for item in old)
    assert [_state(item) for item in (fresh, running, restarting, media, pinned)] == [
        "active", "active", "active", None, "pinned"]
    assert _db.conn().execute("SELECT count(*) FROM turns WHERE files LIKE '%用户上传.zip%'").fetchone()[0] == 8


def test_grace_purge_retains_card_and_clone_cannot_bring_content_back(isolated):
    key, turn, artifact_id = record = _artifact("demo.html", content=_HTML)
    _enabled()
    assert store.turn_html_previews(key, turn)
    retention.maintain(config.DATA_DIR, _NOW)
    assert not store.turn_html_previews(key, turn) and store.artifact_content(key, artifact_id) is None
    assert retention.maintain(config.DATA_DIR, _NOW + 14 * _DAY - 1)["purged"] == 0
    assert _db.conn().execute("SELECT content FROM artifacts WHERE id=?", (artifact_id,)).fetchone() == (_HTML,)
    row = retention.maintain(config.DATA_DIR, _NOW + 14 * _DAY)
    assert row["purged"] == 1 and row["purged_bytes"] == len(_HTML) and _state(record) == "purged"
    assert _db.conn().execute("SELECT content FROM artifacts WHERE id=?", (artifact_id,)).fetchone() == (b"",)
    with pytest.raises(ValueError):
        store.update_artifact_retention(key, artifact_id, "restore")
    target = config.resolve_session_key("web", "retention-clone")
    store.duplicate_session(key, target, "副本")
    row = store.load_history(target)[0]
    assert row["assistant"] == "保留回复" and row["artifacts"][0]["retention"] == "purged"
    assert store.artifact_content(target, row["artifacts"][0]["id"]) is None
    store.delete_session(key)
    assert not _db.conn().execute("SELECT 1 FROM artifact_retention WHERE artifact_id=?", (artifact_id,)).fetchone()


def test_purge_budget_and_transaction_rollback(isolated, monkeypatch):
    left = _artifact("a.txt", content=b"abc")
    right = _artifact("b.py", content=b"abc")
    _enabled()
    retention.maintain(config.DATA_DIR, _NOW)
    monkeypatch.setattr(retention, "_PURGE_BUDGET", 4)
    when = _NOW + 14 * _DAY
    assert retention.maintain(config.DATA_DIR, when)["purged"] == 1
    assert (_state(left), _state(right)) == ("purged", "expired")

    def fail(*args):
        raise sqlite3.OperationalError("fixture")

    monkeypatch.setattr(retention, "_expire", fail)
    report = storage_maintenance.maintain(config.DATA_DIR, now=when)
    assert report["artifact_retention"] == {"errors": 1} and _state(right) == "expired"
    assert _db.conn().execute("SELECT content FROM artifacts WHERE id=?", (right[2],)).fetchone() == (b"abc",)


@pytest.mark.anyio
async def test_expired_download_and_restore_with_authenticated_session_binding(isolated, monkeypatch):
    key, turn, artifact_id = record = _artifact("demo.html", content=_HTML)
    _enabled()
    retention.maintain(config.DATA_DIR, _NOW)
    adapter = WebAdapter()
    app = web.Application()
    base = "/artifacts/{artifact_id}"
    app.router.add_get(base + "/download", adapter._handle_artifact_download)
    app.router.add_post(base + "/retention", adapter._handle_artifact_retention)
    download = base.format(artifact_id=artifact_id) + "/download?conv=retention"
    action = base.format(artifact_id=artifact_id) + "/retention"
    monkeypatch.setattr(config, "WEB_AUTH_TOKEN", "fixture-auth")
    headers = {"X-Auth-Token": "fixture-auth"}
    restore = {"conv": "retention", "action": "restore"}
    async with TestClient(TestServer(app)) as client:
        assert (await client.get(download)).status == 401
        assert (await client.post(action, json=restore)).status == 401
        assert (await client.get(download, headers=headers)).status == 410
        assert (await client.head(download, headers=headers)).status == 410
        assert (await client.get(download.replace("=retention", "=other"), headers=headers)).status == 404
        assert (await client.post(action, headers=headers, json={**restore, "conv": "other"})).status == 404
        assert (await client.post(action, headers=headers, json={**restore, "action": "pin"})).status == 409
        response = await client.post(action, headers=headers, json=restore)
        assert response.status == 200 and (await response.json())["retention"] == "pinned"
        assert await (await client.get(download, headers=headers)).read() == _HTML
        assert (await client.head(download, headers=headers)).status == 200
    assert store.turn_html_previews(key, turn)[0]["artifact"]["retention"] == "pinned"
    assert retention.maintain(config.DATA_DIR, _NOW + 50 * _DAY)["expired"] == 0
    assert _state(record) == "pinned"
