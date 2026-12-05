"""pairwise-installer-download 六项修复的行为回归测试。

与仓库自带 ``tests/test_installer.py``（15 个 ``f(1) is not None`` 契约）互补：
这里直接驱动领域 API，并用真实本地 HTTP Range 服务器验证六条修复方针的
关键不变量。纯标准库 + pytest。
"""
from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

import desktop.installer as m


# --------------------------------------------------------------------------- #
# 0. 契约：15 个入口 f(1) 都返回全绿、可序列化的结构化报告
# --------------------------------------------------------------------------- #

@pytest.mark.parametrize("name", m.ENTRY_POINTS)
def test_all_entries_return_green_report_on_one(name):
    r = getattr(m, name)(1)
    assert isinstance(r, dict)
    assert r["ok"] is True
    assert r["all_requirements_met"] is True, (name, r.get("failed_checks"))
    assert r["failed_checks"] == []
    json.dumps(m.jsonable(r), ensure_ascii=False)


@pytest.mark.parametrize("name", list(m.FIX_ENTRY.values()))
@pytest.mark.parametrize("dirty", m.DIRTY_INPUTS)
def test_six_entries_survive_dirty_inputs_green(name, dirty):
    r = getattr(m, name)(dirty)
    assert isinstance(r, dict) and r["ok"] is True
    assert r["all_requirements_met"] is True, (name, repr(dirty), r.get("failed_checks"))
    assert not r.get("input_fallback"), r.get("input_error")
    json.dumps(m.jsonable(r), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# 1. 下载按断点续传：90% 断网 -> 跨调用重新点击 -> 只取剩余 10%
# --------------------------------------------------------------------------- #

def test_resume_across_separate_clicks_uses_range_checkpoint(tmp_path):
    dl = tmp_path / "Downloads"
    content = m.demo_content(m.RESUME_TOTAL, seed=11)
    spec = m.release_spec(m.NEW_VERSION, content)
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.0)

    t1 = m.ScriptedTransport(
        {spec["url"]: content}, block_size=m.BLOCK_64K,
        faults_by_fetch={1: m.Fault(m.RESUME_AT, code="connection_reset")})
    r1 = m.run_download(spec, settings, t1, sleeper=m._noop_sleep, max_attempts=1)
    assert r1["status"] == "failed"
    assert r1["error"]["code"] == "connection_reset"
    assert r1["error"]["retryable"] is True

    part, state_path = m.state_paths(dl, spec)
    assert part.exists() and part.stat().st_size == m.RESUME_AT
    state = m.read_json_safe(state_path)
    assert state["committed_offset"] == m.RESUME_AT

    # 用户重新点击：新传输、同一目录 -> 对账后续传
    t2 = m.ScriptedTransport({spec["url"]: content}, block_size=m.BLOCK_64K)
    r2 = m.run_download(spec, settings, t2, sleeper=m._noop_sleep, max_attempts=3)
    assert r2["status"] == "completed"
    assert r2["resume_offsets"] == [m.RESUME_AT]
    assert t2.range_requests == [[spec["url"], m.RESUME_AT, m.RESUME_TOTAL - 1]]
    assert r2["bytes_written_total"] == m.RESUME_REMAIN
    assert r2["hash_verified"] is True
    assert m.sha256_file(r2["final_path"]) == spec["sha256"]
    assert Path(r2["final_path"]).name == spec["versioned_filename"]
    assert not state_path.exists()  # 落地后状态侧车清理


def test_resume_scene_report_invariants():
    r = m.ins_resume(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n = r["fixed"], r["naive"]
    assert f["disconnect_percent"] == 90.0
    assert f["resume_range_exact"] is True
    assert f["bytes_saved_by_resume"] == m.RESUME_AT
    assert f["landed_sha256"] == f["source_sha256"]
    assert n["restarted_from_zero"] is True
    assert n["redownloaded_bytes"] == m.RESUME_TOTAL


# --------------------------------------------------------------------------- #
# 2. 完成按哈希校验：损坏 -> 拦截/隔离 -> 自动重下 -> 通过才落地
# --------------------------------------------------------------------------- #

def test_hash_mismatch_quarantines_and_redownloads(tmp_path):
    dl = tmp_path / "Downloads"
    blob = m.build_package_blob(m.demo_content(m.HASH_PAYLOAD_SIZE, seed=22),
                                m.NEW_VERSION)
    spec = m.release_spec(m.NEW_VERSION, blob)
    header_len = int.from_bytes(blob[4:8], "little")
    flip_off = 8 + header_len + 1000
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.0)
    transport = m.ScriptedTransport(
        {spec["url"]: blob}, block_size=m.BLOCK_64K,
        corruptions_by_fetch={1: [(flip_off, 0xFF)]})
    r = m.run_download(spec, settings, transport, sleeper=m._noop_sleep,
                       max_attempts=2)
    assert r["status"] == "completed"
    assert [c["ok"] for c in r["hash_checks"]] == [False, True]
    assert len(r["quarantined"]) == 1 and Path(r["quarantined"][0]).exists()
    assert m.sha256_file(r["quarantined"][0]) != spec["sha256"]
    assert r["landed_sha256"] == spec["sha256"]
    # 落地包可被安装器正确解析
    parsed = m.parse_package_blob(Path(r["final_path"]).read_bytes())
    assert parsed["header"]["version"] == m.NEW_VERSION
    # 坏包直接解析会结构化报 package_corrupt
    corrupt = bytearray(blob)
    corrupt[flip_off] ^= 0xFF
    with pytest.raises(m.InstallerError) as exc:
        m.parse_package_blob(bytes(corrupt))
    assert exc.value.code == "package_corrupt"


def test_hash_scene_report_explains_cause():
    r = m.ins_hash_check(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    assert r["fixed"]["first_round_detected_mismatch"] is True
    assert r["fixed"]["corrupt_package_quarantined"] is True
    assert "哈希校验失败" in r["fixed"]["user_facing_reason"]
    assert r["naive"]["installer_error_code"] == "package_corrupt"
    assert r["naive"]["user_reason_explained"] is False


# --------------------------------------------------------------------------- #
# 3. 取消按临时清理：数百 MiB 暂存整目录删除 + 真实连接对端 EOF
# --------------------------------------------------------------------------- #

def test_temp_cleanup_purges_staging_and_closes_socket(tmp_path):
    staging = m.InstallStaging(tmp_path / "temp-root", "task-cancel").stage_demo()
    assert staging.apparent_bytes() >= 300 * 1024 ** 2
    assert len(staging.list_paths()) >= 8

    registry = m.ConnectionRegistry()
    handle, peer, _close = m.socketpair_with_registry(registry, "task-cancel")
    peer.settimeout(2.0)
    token = m.CancelToken()
    token.cancel()
    closed = registry.close_task("task-cancel")
    assert len(closed) == 1 and handle.closed is True
    assert peer.recv(1) == b""  # 对端立刻收到 EOF
    peer.close()

    report = staging.purge()
    assert report["removed"] is True
    assert not staging.dir.exists()
    assert report["removed_path_count"] >= 8
    assert report["reclaimed_bytes"] >= 300 * 1024 ** 2
    assert "MiB" in report["reclaimed_human"]


def test_temp_cleanup_scene_green_with_naive_leftover_contrast():
    r = m.ins_temp_cleanup(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n = r["fixed"], r["naive"]
    assert f["removed_path_count"] >= 8
    assert f["reclaimed_bytes"] >= 300 * 1024 ** 2
    assert f["peer_eof"] is True and f["connections_closed"] >= 1
    assert f["resumable_download_part_preserved"] is True
    assert n["temp_dir_still_exists"] is True
    assert n["leftover_bytes"] >= 300 * 1024 ** 2
    assert n["peer_still_blocked"] is True


# --------------------------------------------------------------------------- #
# 4. 命名按版本区分：版本化文件名 / 冲突链 / 同版本复用 / fail 策略 / 旧覆盖
# --------------------------------------------------------------------------- #

def test_versioned_names_and_conflict_chain(tmp_path):
    dl = tmp_path / "dl"
    dl.mkdir()
    name = m.versioned_package_name(m.PRODUCT, m.NEW_VERSION)
    assert name == "DesktopApp-Setup-1.2.0.exe"
    parsed = m.parse_versioned_name(name)
    assert parsed["product"] == "DesktopApp" and parsed["version"] == "1.2.0"
    assert m.versioned_package_name(m.PRODUCT, m.OLD_VERSION) != name

    settings = m.InstallerSettings(download_dir=dl)
    # 首次冲突 -> (1)
    occupant_a = b"occupant-a"
    (dl / name).write_bytes(occupant_a)
    blob_a = m.demo_content(12345, seed=31)
    part_a = tmp_path / "a.part"
    part_a.write_bytes(blob_a)
    land_a = m.land_versioned(part_a, dl, m.release_spec(m.NEW_VERSION, blob_a), settings)
    assert land_a["final_name"] == "DesktopApp-Setup-1.2.0 (1).exe"
    assert land_a["conflict_avoided"] is True and land_a["overwrote_existing"] is False
    assert (dl / name).read_bytes() == occupant_a
    # 第二次冲突 -> (2)，且 (1) 占位者不变
    name_1 = "DesktopApp-Setup-1.2.0 (1).exe"
    occupant_b = b"occupant-b"
    (dl / name_1).write_bytes(occupant_b)
    blob_b = m.demo_content(23456, seed=32)
    part_b = tmp_path / "b.part"
    part_b.write_bytes(blob_b)
    land_b = m.land_versioned(part_b, dl, m.release_spec(m.NEW_VERSION, blob_b), settings)
    assert land_b["final_name"] == "DesktopApp-Setup-1.2.0 (2).exe"
    assert (dl / name_1).read_bytes() == occupant_b
    assert (dl / name).read_bytes() == occupant_a

    # fail 策略结构化报错
    with pytest.raises(m.InstallerError) as exc:
        m.resolve_landing(dl, name, m.CONFLICT_FAIL)
    assert exc.value.code == "name_conflict"

    # 同版本已存在且哈希一致 -> 复用，不发请求
    dl3 = tmp_path / "reuse"
    dl3.mkdir()
    reuse_blob = m.demo_content(50000, seed=33)
    spec = m.release_spec(m.NEW_VERSION, reuse_blob)
    (dl3 / name).write_bytes(reuse_blob)
    t = m.ScriptedTransport({})
    r = m.run_download(spec, m.InstallerSettings(download_dir=dl3), t)
    assert r["status"] == "completed" and r["reused_existing_verified"] is True
    assert t.range_requests == []


def test_naive_same_name_overwrite_corrupts_inuse_reader(tmp_path):
    import os
    dl = tmp_path / "naive"
    old = m.demo_content(3 * m.BLOCK_64K, seed=41)
    new = m.demo_content(4 * m.BLOCK_64K, seed=42)
    target = dl / m.SERVER_BASENAME
    target.parent.mkdir()
    target.write_bytes(old)
    fd = os.open(str(target), os.O_RDONLY)
    try:
        os.read(fd, 16)
        m.naive_save_basename(dl, m.SERVER_BASENAME, new)
        os.lseek(fd, 0, os.SEEK_SET)
        seen = b""
        while len(seen) < len(new):
            block = os.read(fd, len(new) - len(seen))
            if not block:
                break
            seen += block
        assert seen == new  # 正在安装的旧句柄读到的已是被覆盖的新内容
    finally:
        os.close(fd)
    assert m.sha256_file(target) == m.sha256_bytes(new)


def test_version_scene_report_green():
    r = m.ins_version_name(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    f, n = r["fixed"], r["naive"]
    assert f["new_versioned_name"] == m.versioned_package_name(m.PRODUCT, m.NEW_VERSION)
    assert f["in_use_old_shared_package"]["content_unchanged"] is True
    assert f["first_landing_single_conflict"]["final_name"].endswith("(1).exe")
    assert f["second_landing_chain_conflict"]["final_name"].endswith("(2).exe")
    assert f["same_version_verified_reuse"]["requests_made"] == 0
    assert f["fail_policy"]["code"] == "name_conflict"
    assert n["old_user_file_lost"] is True
    assert n["in_use_reader_sees_new_bytes"] is True


# --------------------------------------------------------------------------- #
# 5. 路径按安装器读取：切换下载目录后每次下载都跟随设置文件
# --------------------------------------------------------------------------- #

def test_path_read_follows_settings_switches(tmp_path):
    config = tmp_path / "config"
    store = m.SettingsStore(config / m.SETTINGS_FILENAME)
    d1, d2, d3 = tmp_path / "d1", tmp_path / "d2", tmp_path / "d3"
    for d in (d1, d2, d3):
        d.mkdir()
    store.save(m.InstallerSettings(download_dir=d1, backoff_base_seconds=0.0))

    c1 = m.demo_content(2 * m.BLOCK_64K, seed=51)
    c2 = m.demo_content(3 * m.BLOCK_64K, seed=52)
    c3 = m.demo_content(2 * m.BLOCK_64K, seed=53)
    specs = [m.release_spec(m.OLD_VERSION, c1),
             m.release_spec(m.NEW_VERSION, c2),
             m.release_spec(m.PATCH_VERSION, c3)]
    dirs = [d1, d2, d3]
    landed = []
    for i, (spec, content, target_dir) in enumerate(zip(specs, [c1, c2, c3], dirs)):
        if i > 0:
            s = store.load()
            s.download_dir = target_dir
            store.save(s)
        transport = m.ScriptedTransport({spec["url"]: content},
                                         block_size=m.BLOCK_64K)
        r = m.download_via_settings_store(store, spec, transport,
                                           sleeper=m._noop_sleep, max_attempts=1)
        assert r["status"] == "completed" and r["hash_verified"] is True
        assert Path(r["final_path"]).parent == target_dir
        assert r["settings_reads"][0]["download_dir"] == str(target_dir)
        landed.append(Path(r["final_path"]))
    assert all(p.exists() for p in landed)
    assert not (d1 / specs[1]["versioned_filename"]).exists()
    assert (d2 / specs[1]["versioned_filename"]).exists()


def test_path_scene_report_green():
    r = m.ins_path_read(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    reads = r["fixed"]["settings_read_dirs"]
    assert len(reads) == 3
    assert [Path(p).name for p in reads] == ["Downloads-old", "Downloads-new", "Downloads-final"]
    assert len(r["fixed"]["landed_locations"]) == 3
    assert r["naive"]["stale_path"] is True


# --------------------------------------------------------------------------- #
# 6. 失败按可重试：指数退避续传 + 耗尽后用户重试恢复 + 404 快速失败
# --------------------------------------------------------------------------- #

def test_retry_main_recovers_with_checkpoint_ranges(tmp_path):
    dl = tmp_path / "dl"
    backoffs: list[float] = []
    content = m.demo_content(m.RETRY_TOTAL, seed=61)
    spec = m.release_spec(m.NEW_VERSION, content)
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.25)
    transport = m.ScriptedTransport(
        {spec["url"]: content}, block_size=m.BLOCK_64K,
        faults_by_fetch={1: m.Fault(m.RETRY_F1_AT, code="connection_reset"),
                         2: m.Fault(m.RETRY_F2_REL, code="timeout")})
    r = m.run_download(spec, settings, transport, sleeper=backoffs.append,
                       max_attempts=4)
    assert r["status"] == "completed"
    assert r["attempts"] == 3 and r["retry_count"] == 2
    assert [row["code"] for row in r["attempt_log"]] == ["connection_reset", "timeout"]
    assert r["resume_offsets"] == [0, m.RETRY_F1_AT, m.RETRY_F2_AT]
    assert r["range_requests"] == [
        [spec["url"], 0, m.RETRY_TOTAL - 1],
        [spec["url"], m.RETRY_F1_AT, m.RETRY_TOTAL - 1],
        [spec["url"], m.RETRY_F2_AT, m.RETRY_TOTAL - 1]]
    assert r["backoffs"] == [0.25, 0.5]
    assert backoffs == [0.25, 0.5]
    assert r["hash_verified"] is True


def test_exhausted_then_user_retry_resumes(tmp_path):
    dl = tmp_path / "ex"
    content = m.demo_content(3 * m.BLOCK_64K, seed=62)
    spec = m.release_spec(m.PATCH_VERSION, content)
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.0)
    fault = m.Fault(4096, code="connection_reset")
    t_fail = m.ScriptedTransport(
        {spec["url"]: content}, block_size=m.BLOCK_64K,
        faults_by_fetch={1: fault, 2: fault, 3: fault})
    r_fail = m.run_download(spec, settings, t_fail, sleeper=m._noop_sleep,
                             max_attempts=3)
    assert r_fail["status"] == "failed"
    assert r_fail["attempts"] == 3
    assert r_fail["error"]["retryable"] is True
    assert r_fail["persisted_offset"] == 12288
    assert r_fail["part_size"] == 12288
    assert r_fail["retry_action"]["entry"] == "ins_retry"

    t_ok = m.ScriptedTransport({spec["url"]: content}, block_size=m.BLOCK_64K)
    r_ok = m.run_download(spec, settings, t_ok, sleeper=m._noop_sleep, max_attempts=3)
    assert r_ok["status"] == "completed"
    assert r_ok["resume_offsets"] == [12288]
    assert t_ok.range_requests == [[spec["url"], 12288, 3 * m.BLOCK_64K - 1]]
    assert r_ok["hash_verified"] is True


def test_nonretryable_404_fails_fast_but_keeps_retry_action(tmp_path):
    dl = tmp_path / "nf"
    content = m.demo_content(m.BLOCK_64K, seed=63)
    spec = m.release_spec("2.0.0", content)
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.0)
    t = m.ScriptedTransport(
        {spec["url"]: content},
        faults_by_fetch={1: m.Fault(0, code="not_found", retryable=False)})
    r = m.run_download(spec, settings, t, sleeper=m._noop_sleep, max_attempts=3)
    assert r["status"] == "failed" and r["attempts"] == 1
    assert r["error"]["code"] == "not_found"
    assert r["error"]["retryable"] is False
    assert r["retry_action"]


def test_retry_scene_report_green():
    r = m.ins_retry(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    main = r["fixed"]["main_recovery"]
    assert main["status"] == "completed" and main["attempts"] == 3
    assert r["fixed"]["exhausted_then_user_retry"]["user_retry"]["status"] == "completed"
    assert r["naive"]["auto_retries"] == 0
    assert r["naive"]["retry_button_visible"] is False


# --------------------------------------------------------------------------- #
# 7. load：重启对账（未检查点尾巴截断、损坏状态跳过、任务 A 恢复）
# --------------------------------------------------------------------------- #

def test_load_persisted_reconcile_and_resume(tmp_path):
    root = tmp_path
    store = m.SettingsStore(root / "config" / m.SETTINGS_FILENAME)
    dl = root / "Downloads"
    store.save(m.InstallerSettings(download_dir=dl))
    cache = dl / m.CACHE_DIRNAME
    cache.mkdir(parents=True)

    content_a = m.demo_content(m.RESUME_TOTAL, seed=71)
    spec_a = m.release_spec(m.NEW_VERSION, content_a)
    part_a, state_a_path = m.state_paths(dl, spec_a)
    part_a.write_bytes(content_a[:m.RESUME_AT])
    state_a = m.new_state(spec_a, now=m.DEMO_NOW)
    state_a.update(committed_offset=m.RESUME_AT, status="paused")
    m.write_json_atomic(state_a_path, state_a)

    content_b = m.demo_content(8 * m.BLOCK_64K, seed=72)
    spec_b = m.release_spec(m.OLD_VERSION, content_b)
    part_b, state_b_path = m.state_paths(dl, spec_b)
    part_b.write_bytes(content_b[:7 * m.BLOCK_64K])
    state_b = m.new_state(spec_b, now=m.DEMO_NOW)
    state_b.update(committed_offset=6 * m.BLOCK_64K, status="downloading")
    m.write_json_atomic(state_b_path, state_b)
    (cache / "DesktopApp-1.0.9.state.json").write_text("{bad", encoding="utf-8")

    restored, skipped = m.load_persisted_tasks(dl)
    assert len(restored) == 2 and len(skipped) == 1
    by_ver = {t["version"]: t for t in restored}
    assert by_ver[m.NEW_VERSION]["percent"] == 90.0
    assert by_ver[m.OLD_VERSION]["reconcile"]["truncated_uncommitted"] == m.BLOCK_64K
    assert by_ver[m.OLD_VERSION]["resume_offset"] == 6 * m.BLOCK_64K

    t = m.ScriptedTransport({spec_a["url"]: content_a}, block_size=m.BLOCK_64K)
    r = m.download_via_settings_store(store, spec_a, t, sleeper=m._noop_sleep)
    assert r["status"] == "completed" and r["hash_verified"] is True
    assert t.range_requests == [[spec_a["url"], m.RESUME_AT, m.RESUME_TOTAL - 1]]


def test_load_entry_report_green():
    r = m.load_installer(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    assert r["fixed"]["restored_count"] == 2
    assert r["fixed"]["skipped_documents"]


# --------------------------------------------------------------------------- #
# 8. 生命周期入口产物
# --------------------------------------------------------------------------- #

def test_render_dashboard_exact_summary():
    view = m.render_installer_view(m.demo_dashboard_rows())
    assert len(view["rows"]) == 5
    assert view["summary"] == {
        "total": 5, "downloading": 1, "installing": 1, "completed": 1,
        "queued": 1, "failed": 1, "retryable_failed": 1, "active": 2,
        "total_speed_bps": 40000.0}
    downloading = next(r for r in view["rows"] if r["status"] == "downloading")
    assert "90.0%" in downloading["progress_text"] and "589824/655360" in downloading["progress_text"]
    failed = next(r for r in view["rows"] if r["status"] == "failed")
    assert failed["retryable"] is True and "重试" in failed["action_text"]


def test_validate_batteries_are_structured():
    r = m.validate_installer(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    fixed = r["fixed"]
    assert fixed["valid_config"]["naming"] == "versioned"
    assert len(fixed["bad_config_cases"]) >= 6
    assert len(fixed["bad_spec_cases"]) >= 6
    assert all(row["error_codes"] for row in fixed["bad_config_cases"])
    assert all(row["error_codes"] for row in fixed["bad_spec_cases"])
    # 直接 API：合法/非法
    cfg, errors = m.validate_settings({"max_retries": 2, "naming": "versioned"})
    assert cfg is not None and errors == []
    _cfg, errors = m.validate_settings({"max_retries": 99})
    assert errors and errors[0]["code"] == "out_of_range"
    assert m.validate_spec({})[0]["code"] == "missing"


def test_build_timeline_and_audit_rows():
    b = m.build_installer(1)
    assert b["timeline_length"] == 8
    assert [s["step"] for s in b["timeline"]] == list(range(8))
    assert all(s["status"] == "ok" for s in b["timeline"])
    assert b["all_requirements_met"] is True

    a = m.audit_installer(1)
    assert a["row_count"] == 6
    assert all(row["checks_passed"] == row["checks_total"]
               and row["has_fixed"] and row["has_naive"] for row in a["rows"])
    assert len(a["journal_events"]) == 7


def test_determinism_stable_across_calls():
    d1 = m.determinism_installer(1)
    d2 = m.determinism_installer(1)
    assert d1["stable"] is True
    assert d1["fingerprints"] == d2["fingerprints"]
    assert d1["entry_fingerprints"] == d2["entry_fingerprints"]
    assert all(len(fp) == 64 for fp in d1["fingerprints"])


def test_replay_summary_all_invariants():
    r = m.replay_installer(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    assert all(r["summary"].values()), [k for k, v in r["summary"].items() if not v]
    assert r["event_count"] >= 9


def test_fallback_cases_all_safe():
    r = m.fallback_installer(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    assert r["case_count"] >= 25
    assert all(c["safe"] for c in r["cases"])


def test_metrics_quantifies_both_paths():
    r = m.metrics_installer(1)
    assert r["all_requirements_met"] is True, r["failed_checks"]
    fm, nm = r["fixed"]["metrics"], r["naive"]["metrics"]
    assert fm["resume_bytes_saved"] == m.RESUME_AT
    assert fm["temp_bytes_reclaimed_on_cancel"] >= 300 * 1024 ** 2
    assert fm["same_name_overwrites"] == 0
    assert fm["conflict_avoidances"] == 2
    assert fm["path_switches_followed"] == 3
    assert fm["retry_auto_recoveries"] == 2
    assert nm["temp_leftover_bytes_on_cancel"] >= 300 * 1024 ** 2
    assert nm["same_name_overwrites"] == 1
    assert nm["auto_retries_on_failure"] == 0


# --------------------------------------------------------------------------- #
# 9. 真实本地 HTTP Range 服务器端到端
# --------------------------------------------------------------------------- #

class _RangeHandler(BaseHTTPRequestHandler):
    source: bytes = b""
    range_log: list[str | None] = []

    def log_message(self, *args):  # 静默
        pass

    def do_GET(self):  # noqa: N802
        rng = self.headers.get("Range")
        data = self.source
        total = len(data)
        self.range_log.append(rng)
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1].split("-")
            start = int(spec[0])
            end = int(spec[1]) if spec[1] else total - 1
            end = min(end, total - 1)
            if start >= total or start > end:
                self.send_error(416)
                return
            payload = data[start:end + 1]
            self.send_response(206)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Range", f"bytes {start}-{end}/{total}")
            self.send_header("Content-Length", str(len(payload)))
            self.end_headers()
            self.wfile.write(payload)
        else:
            self.send_response(200)
            self.send_header("Content-Type", "application/octet-stream")
            self.send_header("Accept-Ranges", "bytes")
            self.send_header("Content-Length", str(total))
            self.end_headers()
            self.wfile.write(data)


@pytest.fixture()
def range_server(tmp_path):
    payload = m.demo_content(m.RESUME_TOTAL, seed=2024)
    _RangeHandler.source = payload
    _RangeHandler.range_log = []
    server = ThreadingHTTPServer(("127.0.0.1", 0), _RangeHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        yield base, _RangeHandler.range_log, payload
    finally:
        server.shutdown()
        server.server_close()


def test_http_transport_range_fetch(range_server):
    base, _log, payload = range_server
    tr = m.HttpRangeTransport(timeout=10)
    info = tr.probe(base + "/pkg.bin")
    assert info["total_size"] == len(payload)
    assert info["supports_range"] is True
    out = bytearray()
    info = tr.fetch_range(base + "/pkg.bin", 100, 200, out.extend)
    assert info["bytes"] == 101 and bytes(out) == payload[100:201]


def test_http_end_to_end_resume_from_checkpoint(range_server, tmp_path):
    base, range_log, payload = range_server
    url = base + "/DesktopAppSetup.exe"
    spec = m.release_spec(m.NEW_VERSION, payload, url=url)
    dl = tmp_path / "dl"
    settings = m.InstallerSettings(download_dir=dl, backoff_base_seconds=0.0)

    # 预置 90% 检查点（模拟上次下载中断）
    part, state_path = m.state_paths(dl, spec)
    part.parent.mkdir(parents=True, exist_ok=True)
    part.write_bytes(payload[:m.RESUME_AT])
    state = m.new_state(spec)
    state.update(committed_offset=m.RESUME_AT, status="paused")
    m.write_json_atomic(state_path, state)

    tr = m.HttpRangeTransport(timeout=15)
    r = m.run_download(spec, settings, tr, sleeper=m._noop_sleep, max_attempts=2)
    assert r["status"] == "completed", r.get("error")
    assert r["hash_verified"] is True
    assert m.sha256_file(r["final_path"]) == m.sha256_bytes(payload)
    assert any(h and h.startswith("bytes=") and f"{m.RESUME_AT}-" in h
               for h in range_log), range_log
    assert Path(r["final_path"]).name == spec["versioned_filename"]


def test_http_end_to_end_fresh_download(range_server, tmp_path):
    base, range_log, payload = range_server
    url = base + "/fresh.exe"
    spec = m.release_spec(m.PATCH_VERSION, payload, product=m.PRODUCT, url=url)
    dl = tmp_path / "fresh-dl"
    tr = m.HttpRangeTransport(timeout=15)
    r = m.run_download(spec, m.InstallerSettings(download_dir=dl), tr,
                       sleeper=m._noop_sleep, max_attempts=2)
    assert r["status"] == "completed", r.get("error")
    assert r["hash_verified"] is True
    assert m.sha256_file(r["final_path"]) == m.sha256_bytes(payload)
    assert any(h == "bytes=0-0" or (h and h.startswith("bytes=0-")) for h in range_log)
