"""完整快照缺席状态必须参与同一个可恢复事务；历史/部分备份不得推断删除。"""
import hashlib
import json
import sqlite3
import zipfile
from pathlib import Path
from unittest.mock import patch

import pytest

from app.modules import backup
from tests.test_backup import HISTORY_TABLE, make_paths

TOKEN = "data/guangya_token.json"
GENERATION = "data/guangya_token.json.generation"


def generation_file(paths):
    return paths.token_file.with_name(".guangya_token.json.generation")


def seed(root, value, *, token=None, env=True):
    paths = make_paths(root)
    paths.ensure_writable_dirs()
    with sqlite3.connect(paths.database_path) as conn:
        conn.execute(HISTORY_TABLE)
        conn.execute("CREATE TABLE sample(value TEXT)")
        conn.execute("INSERT INTO sample VALUES (?)", (value,))
    if env:
        paths.env_file.write_text(f"SNAPSHOT='{value}'\n")
    if token is not None:
        paths.token_file.write_text(json.dumps({"access_token": token}))
    return paths


def state(paths):
    with sqlite3.connect(paths.database_path) as conn:
        value = conn.execute("SELECT value FROM sample").fetchone()[0]
    return value, paths.env_file.read_text(), json.loads(paths.token_file.read_text())["access_token"] if paths.token_file.exists() else None


def rewrite_manifest(archive, update):
    with zipfile.ZipFile(archive) as source:
        payloads = {name: source.read(name) for name in source.namelist()}
    manifest = json.loads(payloads["manifest.json"])
    update(manifest)
    payloads["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w") as target:
        for name, payload in payloads.items():
            target.writestr(name, payload)


@pytest.mark.parametrize("entry", ["manifest.json", "database/mediaflux.db"])
def test_corrupt_compressed_entry_reports_failure_and_preserves_installation(tmp_path, capsys, entry):
    from app.cli import main

    archive = backup.create_backup(seed(tmp_path / "archived", "old"))
    live = seed(tmp_path / "live", "current", token="keep")
    before = state(live)
    # 模拟传输后压缩数据损坏，但目录和文件头仍可正常读取。
    with zipfile.ZipFile(archive) as zipped:
        info = zipped.getinfo(entry)
        assert info.compress_type == zipfile.ZIP_DEFLATED
    with archive.open("r+b") as stream:
        stream.seek(info.header_offset + 30 + len(entry) + len(info.extra))
        stream.write(b"\xff")

    with patch("app.runtime_paths.get_runtime_paths", return_value=live):
        for command in ("verify", "restore"):
            assert main(["backup", command, str(archive)]) == 2
            message = capsys.readouterr().err
            assert "MediaFlux backup failed" in message and "ZIP" in message
            assert state(live) == before
            assert backup.recover_pending_restore(live) is False


@pytest.mark.parametrize("invalid_layout", ["empty", "foreign", "incomplete", "view"])
def test_unrecognized_database_cannot_replace_good_backup_or_live_installation(tmp_path, invalid_layout):
    source = seed(tmp_path / "source", "archived")
    target = seed(tmp_path / "target", "live", token="keep")
    archive = backup.create_backup(source)
    valid_archive = archive.read_bytes()

    source.database_path.unlink()
    with sqlite3.connect(source.database_path) as conn:
        if invalid_layout == "foreign":
            conn.execute("CREATE TABLE movies(id INTEGER PRIMARY KEY)")
        elif invalid_layout == "incomplete":
            conn.execute("CREATE TABLE organize_log(id INTEGER PRIMARY KEY)")
        elif invalid_layout == "view":
            conn.execute(
                "CREATE VIEW organize_log AS SELECT 1 id, '' source, '' original_path, "
                "'' new_path, '' status, '' created_at"
            )
    with pytest.raises(backup.BackupError, match="整理日志结构"):
        backup.create_backup(source, output=archive)
    assert archive.read_bytes() == valid_archive

    # 旧程序可以生成哈希与版本均正确、数据库却缺失业务表的完整备份。
    with zipfile.ZipFile(archive) as reader:
        payloads = {name: reader.read(name) for name in reader.namelist()}
    payload = source.database_path.read_bytes()
    manifest = json.loads(payloads["manifest.json"])
    entry = next(item for item in manifest["entries"] if item["name"] == "database/mediaflux.db")
    entry.update(size=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    payloads[entry["name"]] = payload
    payloads["manifest.json"] = json.dumps(manifest).encode()
    with zipfile.ZipFile(archive, "w") as writer:
        for name, data in payloads.items():
            writer.writestr(name, data)

    live_files = (target.database_path, target.env_file, target.token_file)
    original = [path.read_bytes() for path in live_files]
    with pytest.raises(backup.BackupError, match="整理日志结构"):
        backup.verify_backup(archive)
    with pytest.raises(backup.BackupError, match="整理日志结构"):
        backup.restore_backup(target, archive)
    assert [path.read_bytes() for path in live_files] == original
    assert not backup.recover_pending_restore(target)


@pytest.mark.parametrize("invalid_env", [b"X=\xff", b"not an assignment"])
def test_unreadable_config_preserves_verified_rotating_backup(tmp_path, invalid_env):
    source = seed(tmp_path / "source", "archived")
    target = seed(tmp_path / "target", "live")
    archive = backup.create_backup(source, output=tmp_path / "nightly.zip")
    previous = archive.read_bytes()
    source.env_file.write_bytes(invalid_env)
    with pytest.raises(backup.BackupError, match="user.env"):
        backup.create_backup(source, output=archive)
    assert archive.read_bytes() == previous
    assert backup.verify_backup(archive).payload["scope"] == "full"
    backup.restore_backup(target, archive)
    assert state(target) == ("archived", "SNAPSHOT='archived'\n", None)


def test_corrupt_token_is_rejected_before_rotation_and_restore(tmp_path):
    source = seed(tmp_path / "source", "archived", token="good")
    target = seed(tmp_path / "target", "live", token="current")
    archive = backup.create_backup(source, output=tmp_path / "nightly.zip")
    previous = archive.read_bytes()
    truncated = b'{"access_token":'
    source.token_file.write_bytes(truncated)
    with pytest.raises(backup.BackupError, match="guangya_token.json"):
        backup.create_backup(source, output=archive)
    assert archive.read_bytes() == previous

    # 旧版本可能已经发布了带正确条目哈希的损坏凭据。
    with zipfile.ZipFile(archive) as reader:
        parts = {name: reader.read(name) for name in reader.namelist()}
    manifest = json.loads(parts["manifest.json"])
    entry = next(item for item in manifest["entries"] if item["name"] == TOKEN)
    entry.update(size=len(truncated), sha256=hashlib.sha256(truncated).hexdigest())
    parts.update({TOKEN: truncated, "manifest.json": json.dumps(manifest).encode()})
    with zipfile.ZipFile(archive, "w") as writer:
        for name, payload in parts.items():
            writer.writestr(name, payload)
    with pytest.raises(backup.BackupError, match="guangya_token.json"):
        backup.verify_backup(archive)
    with pytest.raises(backup.BackupError, match="guangya_token.json"):
        backup.restore_backup(target, archive)
    assert state(target) == ("live", "SNAPSHOT='live'\n", "current")


@pytest.mark.parametrize("source_generation", [None, "8"])
def test_full_snapshot_restores_logged_out_state_and_leaves_other_files_alone(tmp_path, source_generation):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="later-token")
    unrelated = target.token_file.with_name("unmanaged.json")
    generation = generation_file(target)
    unrelated.write_text("keep")
    generation.write_text("17")
    if source_generation is not None:
        generation_file(source).write_text(source_generation)
    archive = backup.create_backup(source)
    manifest = backup.verify_backup(archive).payload
    assert manifest["format_version"] == 3 and manifest["scope"] == "full"
    assert manifest["absent_entries"] == ([TOKEN, GENERATION] if source_generation is None else [TOKEN])
    backup.restore_backup(target, archive)
    assert state(target) == ("new", "SNAPSHOT='new'\n", None)
    assert unrelated.read_text() == "keep"
    assert (generation.read_text() if generation.exists() else None) == source_generation
    assert not backup.recover_pending_restore(target)


def test_full_snapshot_with_token_replaces_target_token(tmp_path):
    source = seed(tmp_path / "source", "new", token="archived-token")
    target = seed(tmp_path / "target", "old", token="later-token")
    generation_file(target).write_text("17")
    archive = backup.create_backup(source)
    assert backup.verify_backup(archive).payload["absent_entries"] == []
    backup.restore_backup(target, archive)
    assert state(target) == ("new", "SNAPSHOT='new'\n", "archived-token")
    assert generation_file(target).read_text() == "0"


def test_generation_must_be_valid_and_is_a_protected_backup_output(tmp_path):
    source = seed(tmp_path / "source", "new", token="archived-token")
    generation = generation_file(source)
    generation.write_text("3")
    archive = backup.create_backup(source)
    original_archive = archive.read_bytes()
    alias = tmp_path / "generation-alias"
    alias.hardlink_to(generation)
    for output in (generation, alias):
        with pytest.raises(backup.BackupError, match="不能覆盖"):
            backup.create_backup(source, output=output)
        assert generation.read_text() == "3"
    alias.unlink()
    generation.write_text("-1")
    with pytest.raises(backup.BackupError, match="登录世代文件无效"):
        backup.create_backup(source, output=archive)
    assert archive.read_bytes() == original_archive


@pytest.mark.parametrize("include_settings", [True, False])
def test_partial_snapshot_never_deletes_existing_config_or_token(tmp_path, include_settings):
    source = seed(tmp_path / "source", "new", env=not include_settings)
    target = seed(tmp_path / "target", "old", token="keep-token")
    generation_file(source).write_text("5")
    generation_file(target).write_text("5")
    archive = backup.create_backup(source, include_settings=include_settings)
    manifest = backup.verify_backup(archive).payload
    assert manifest["scope"] == "partial" and manifest["absent_entries"] == []
    backup.restore_backup(target, archive)
    assert state(target) == ("new", "SNAPSHOT='old'\n", "keep-token")
    assert int(generation_file(target).read_text()) > 5


@pytest.mark.parametrize("version", [1, 2])
def test_legacy_archive_missing_token_preserves_existing_absence_semantics(tmp_path, version):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="keep-token")
    archive = backup.create_backup(source)

    def legacy(manifest):
        manifest["format_version"] = version
        manifest["absent_entries"].remove(GENERATION)
        if version == 1:
            del manifest["scope"], manifest["absent_entries"]

    rewrite_manifest(archive, legacy)
    assert backup.verify_backup(archive).payload["format_version"] == version
    backup.restore_backup(target, archive)
    assert state(target) == ("new", "SNAPSHOT='new'\n", "keep-token" if version == 1 else None)
    assert int(generation_file(target).read_text()) > 0


def test_interrupted_login_snapshot_restores_previous_token_and_generation(tmp_path):
    source = seed(tmp_path / "source", "new", token="archived-token")
    target = seed(tmp_path / "target", "old", token="original-token")
    generation_file(source).write_text("3")
    generation_file(target).write_text("17")
    archive = backup.create_backup(source)
    replace = backup.os.replace

    def interrupt_after_generation(src, dst):
        replace(src, dst)
        if Path(dst) == generation_file(target):
            raise KeyboardInterrupt("fixture after generation publication")

    with patch.object(backup.os, "replace", side_effect=interrupt_after_generation), pytest.raises(KeyboardInterrupt):
        backup.restore_backup(target, archive)
    assert generation_file(target).read_text() == "3"
    assert backup.recover_pending_restore(target)
    assert state(target) == ("old", "SNAPSHOT='old'\n", "original-token")
    assert generation_file(target).read_text() == "17"
    assert not backup.recover_pending_restore(target)


@pytest.mark.parametrize("changes", [
    {"absent_entries": []},
    {"absent_entries": [TOKEN, TOKEN]},
    {"absent_entries": ["config/user.env"]},
    {"absent_entries": ["data/unmanaged.json"]},
    {"scope": "partial"},
    {"scope": "unknown"},
    {"format_version": 1},
])
def test_ambiguous_absence_is_rejected_without_mutating_target(tmp_path, changes):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="keep-token")
    archive = backup.create_backup(source)
    rewrite_manifest(archive, lambda manifest: manifest.update(changes))
    with pytest.raises(backup.BackupError):
        backup.verify_backup(archive)
    with pytest.raises(backup.BackupError):
        backup.restore_backup(target, archive)
    assert state(target) == ("old", "SNAPSHOT='old'\n", "keep-token")


@pytest.mark.parametrize("failure", [OSError, KeyboardInterrupt])
def test_deleted_token_is_restored_by_failure_rollback_or_prepared_recovery(tmp_path, failure):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    replace = backup.os.replace

    def interrupt_after_token_rename(src, dst):
        result = replace(src, dst)
        if Path(src) == target.token_file:
            raise failure("fixture interruption after token removal")
        return result

    with (
        patch.object(backup.os, "replace", side_effect=interrupt_after_token_rename),
        pytest.raises(backup.BackupError if failure is OSError else KeyboardInterrupt),
    ):
        backup.restore_backup(target, archive)
    if failure is KeyboardInterrupt:
        assert not target.token_file.exists()
        assert backup.recover_pending_restore(target)
    assert state(target) == ("old", "SNAPSHOT='old'\n", "original-token")
    assert not backup.recover_pending_restore(target)


def test_backup_never_publishes_a_partially_restored_instance(tmp_path):
    source = seed(tmp_path / "source", "new", token="new-token")
    target = seed(tmp_path / "target", "old", token="old-token")
    archive = backup.create_backup(source)
    previous = backup.create_backup(target)
    previous_bytes = previous.read_bytes()
    replace = backup.os.replace

    def interrupt_after_config(src, dst):
        replace(src, dst)
        if Path(dst) == target.env_file:
            raise KeyboardInterrupt

    with patch.object(backup.os, "replace", side_effect=interrupt_after_config), pytest.raises(KeyboardInterrupt):
        backup.restore_backup(target, archive)
    assert state(target) == ("old", "SNAPSHOT='new'\n", "old-token")

    with pytest.raises(backup.BackupError, match="恢复"):
        backup.create_backup(target, output=previous)
    assert previous.read_bytes() == previous_bytes
    assert backup.recover_pending_restore(target)
    backup.create_backup(target, output=previous)
    backup.restore_backup(source, previous)
    assert state(source) == ("old", "SNAPSHOT='old'\n", "old-token")


def test_committed_recovery_keeps_absence_and_cleans_saved_token(tmp_path):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    with (
        patch.object(backup, "_recover_committed", side_effect=KeyboardInterrupt("fixture cleanup interruption")),
        pytest.raises(KeyboardInterrupt),
    ):
        backup.restore_backup(target, archive)
    journal = backup._read_restore_journal(target)
    assert journal is not None
    token_entry = next(entry for entry in journal["entries"] if entry["name"] == TOKEN)
    assert journal["version"] == 2 and journal["phase"] == "committed"
    assert token_entry["new"] is None and token_entry["had_target"] is True
    assert journal is not None
    _temporary, saved_token = backup._restore_artifacts(target.token_file, journal["transaction_id"])
    assert json.loads(saved_token.read_text()) == {"access_token": "original-token"}
    assert backup.recover_pending_restore(target)
    assert state(target) == ("new", "SNAPSHOT='new'\n", None)
    assert not saved_token.exists() and not backup.recover_pending_restore(target)


def test_interrupted_rollback_of_absence_is_idempotent(tmp_path):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    write_journal = backup._write_restore_journal

    def stop_before_commit(paths, journal):
        if journal["phase"] == "committed":
            raise KeyboardInterrupt("fixture before commit")
        write_journal(paths, journal)

    with (
        patch.object(backup, "_write_restore_journal", side_effect=stop_before_commit),
        pytest.raises(KeyboardInterrupt),
    ):
        backup.restore_backup(target, archive)
    replace = backup.os.replace

    def interrupt_rollback(src, dst):
        result = replace(src, dst)
        if Path(dst) == target.token_file:
            raise KeyboardInterrupt("fixture rollback interruption")
        return result

    with (
        patch.object(backup.os, "replace", side_effect=interrupt_rollback),
        pytest.raises(KeyboardInterrupt),
    ):
        backup.recover_pending_restore(target)
    assert backup.recover_pending_restore(target)
    assert state(target) == ("old", "SNAPSHOT='old'\n", "original-token")


@pytest.mark.parametrize("boundary", ["first-journal-rename", "archive-stream", "before-prepare"])
def test_abrupt_restore_staging_is_reclaimed_on_offline_retry(tmp_path, boundary):
    import os
    import subprocess
    import sys

    from tests.test_backup import _LIFECYCLE_EXEC_BOOTSTRAP

    target_root = tmp_path / "target"
    target = seed(target_root, "old", token="original-token")
    archive = backup.create_backup(seed(tmp_path / "source", "new", token="archived-token"))
    temp = tmp_path / "temporary"
    temp.mkdir()
    neighbor = target.database_path.parent / "retained-by-operator.tmp"
    neighbor.write_bytes(b"keep")
    crash = _LIFECYCLE_EXEC_BOOTSTRAP + r'''
from app.cli import main
from app.modules import backup
from app.runtime_paths import get_runtime_paths
paths = get_runtime_paths()
boundary = sys.argv[3]
publish = backup._write_restore_journal
replace = backup.os.replace
stream = backup._copy_stream
def stop_before_prepare(paths, journal):
    if boundary == "before-prepare" and journal["phase"] == "prepared":
        os._exit(37)
    return publish(paths, journal)
def stop_at_rename(source, target, *args, **kwargs):
    if boundary == "first-journal-rename" and Path(target) == backup._restore_journal_path(paths):
        os._exit(37)
    return replace(source, target, *args, **kwargs)
def stop_during_stream(source, target):
    if boundary == "archive-stream" and ".mediaflux.db.restore." in str(target.name):
        target.write(source.read(128))
        target.flush()
        os._exit(37)
    return stream(source, target)
backup._write_restore_journal = stop_before_prepare
backup.os.replace = stop_at_rename
backup._copy_stream = stop_during_stream
raise SystemExit(main(["backup", "restore", sys.argv[2]]))
'''
    retry = _LIFECYCLE_EXEC_BOOTSTRAP + r'''
from app.cli import main
raise SystemExit(main(["backup", "restore", sys.argv[2]]))
'''
    for script, expected in ((crash, 37), (retry, 0)):
        proc = subprocess.run(
            [sys.executable, "-B", "-c", script, str(target_root), str(archive), boundary],
            cwd=Path(__file__).resolve().parents[1], env={**os.environ, "TMPDIR": str(temp)},
            capture_output=True, text=True, timeout=15, check=False,
        )
        assert proc.returncode == expected, proc.stdout + proc.stderr
        if expected == 37:
            assert state(target) == ("old", "SNAPSHOT='old'\n", "original-token")

    assert state(target) == ("new", "SNAPSHOT='new'\n", "archived-token")
    assert neighbor.read_bytes() == b"keep"
    assert list(target_root.rglob("*.restore.*")) == []
    assert list(target.data_dir.glob("*.journal.json*")) == []
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize("version", [1, 2])
def test_pending_legacy_journal_still_recovers(tmp_path, version):
    source = seed(tmp_path / "source", "new", token="archived-token")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    with (
        patch.object(backup, "_recover_committed", side_effect=KeyboardInterrupt("fixture legacy pending")),
        pytest.raises(KeyboardInterrupt),
    ):
        backup.restore_backup(target, archive)
    journal_path = backup._restore_journal_path(target)
    journal = json.loads(journal_path.read_text())
    journal["version"] = version
    journal["entries"] = [entry for entry in journal["entries"] if entry["name"] != GENERATION]
    generation_file(target).unlink()
    journal_path.write_text(json.dumps(journal))
    assert backup.recover_pending_restore(target)
    assert state(target) == ("new", "SNAPSHOT='new'\n", "archived-token")
    assert not generation_file(target).exists()


@pytest.mark.parametrize("phase", ["prepared", "committed"])
def test_cold_process_recovers_token_deletion_journal(tmp_path, phase):
    import subprocess
    import sys

    from tests.test_backup import _LIFECYCLE_EXEC_BOOTSTRAP

    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    write_journal = backup._write_restore_journal

    def before_commit(paths, journal):
        if journal["phase"] == "committed":
            raise KeyboardInterrupt("fixture before commit marker")
        write_journal(paths, journal)

    fault = (
        patch.object(backup, "_write_restore_journal", side_effect=before_commit)
        if phase == "prepared" else
        patch.object(backup, "_recover_committed", side_effect=KeyboardInterrupt("fixture after commit marker"))
    )
    with fault, pytest.raises(KeyboardInterrupt):
        backup.restore_backup(target, archive)
    assert not target.token_file.exists()
    read_restore_journal_result = backup._read_restore_journal(target)
    assert read_restore_journal_result is not None
    assert read_restore_journal_result["phase"] == phase

    # exec 后无父进程模块/锁/内存状态；先安装既有测试的 Inet/DNS 阻断再导入应用。
    script = _LIFECYCLE_EXEC_BOOTSTRAP + '''
from app.runtime_paths import get_runtime_paths
from app.modules.backup import recover_pending_restore
paths = get_runtime_paths()
assert recover_pending_restore(paths)
assert not recover_pending_restore(paths)
print("COLD_DELETION_RECOVERED", flush=True)
'''
    completed = subprocess.run(
        [sys.executable, "-c", script, str(tmp_path / "target")],
        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=15, check=False,
    )
    assert completed.returncode == 0, completed.stdout + completed.stderr
    assert "EXEC_GUARD_VERIFIED" in completed.stdout
    assert "COLD_DELETION_RECOVERED" in completed.stdout
    expected = ("old", "SNAPSHOT='old'\n", "original-token") if phase == "prepared" else ("new", "SNAPSHOT='new'\n", None)
    assert state(target) == expected


def test_v1_journal_cannot_claim_token_deletion(tmp_path):
    source = seed(tmp_path / "source", "new")
    target = seed(tmp_path / "target", "old", token="original-token")
    archive = backup.create_backup(source)
    with (
        patch.object(backup, "_recover_committed", side_effect=KeyboardInterrupt("fixture pending")),
        pytest.raises(KeyboardInterrupt),
    ):
        backup.restore_backup(target, archive)
    path = backup._restore_journal_path(target)
    journal = json.loads(path.read_text())
    journal["version"] = 1
    path.write_text(json.dumps(journal))
    with pytest.raises(backup.BackupError, match="文件指纹无效"):
        backup.recover_pending_restore(target)
    assert path.exists()


@pytest.mark.parametrize("keep_db", [True, False])
def test_rotating_partial_backup_preserves_unique_payloads(tmp_path, keep_db):
    source = seed(tmp_path / "source", "sample", env=not keep_db, token="saved")
    held = tmp_path / "held.db"
    if not keep_db:
        source.database_path.rename(held)
    archive = backup.create_backup(source, output=tmp_path / "daily.zip")
    previous = archive.read_bytes()
    if not keep_db:
        held.rename(source.database_path)
        source.env_file.unlink()
    source.token_file.unlink()
    with pytest.raises(backup.BackupError, match="已保留原包"):
        backup.create_backup(source, output=archive)
    assert archive.read_bytes() == previous
    assert backup.verify_backup(archive).payload["scope"] == "partial"


def test_partial_rotation_preserves_last_restorable_backup(tmp_path):
    from app.cli import main

    source = seed(tmp_path / "source", "before", token="token")
    archive = backup.create_backup(source, output=tmp_path / "daily.zip")
    previous = archive.read_bytes()
    source.database_path.unlink()
    with patch("app.runtime_paths.get_runtime_paths", return_value=source):
        assert main(["backup", "create", "--output", str(archive)]) == 2
        assert archive.read_bytes() == previous
        partial = tmp_path / "settings.zip"
        assert main(["backup", "create", "--output", str(partial)]) == 0
        assert main(["backup", "restore", str(partial)]) == 2
        assert main(["backup", "restore", str(archive)]) == 0
    assert state(source) == ("before", "SNAPSHOT='before'\n", "token")


@pytest.mark.parametrize("at_commit", [False, True])
def test_restore_exit_code_follows_persisted_commit(tmp_path, at_commit):
    from app.cli import main

    target = seed(tmp_path / "target", "old", token="old-token")
    archive = backup.create_backup(seed(tmp_path / "source", "new", token="new-token"))
    write = backup._write_restore_journal
    unlink = backup._unlink_matching
    triggered = False

    def write_journal(paths, journal):
        nonlocal triggered
        if not at_commit and journal["phase"] == "committed":
            triggered = True
            raise OSError("commit not published")
        write(paths, journal)

    def cleanup(path, expected):
        nonlocal triggered
        if at_commit and not triggered and path.exists():
            triggered = True
            raise OSError("temporary cleanup failure")
        unlink(path, expected)

    with (
        patch("app.runtime_paths.get_runtime_paths", return_value=target),
        patch.object(backup, "_write_restore_journal", side_effect=write_journal),
        patch.object(backup, "_unlink_matching", side_effect=cleanup),
    ):
        assert main(["backup", "restore", str(archive)]) == (0 if at_commit else 2)
    marker = "new" if at_commit else "old"
    assert triggered
    assert state(target) == (marker, f"SNAPSHOT='{marker}'\n", f"{marker}-token")
    assert not backup.recover_pending_restore(target)
