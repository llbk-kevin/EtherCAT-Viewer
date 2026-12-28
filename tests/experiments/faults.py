"""只对仓库的模型与专用子进程做故障注入。绝不枚举、禁用或连接真实网卡。"""
from pathlib import Path
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from uuid import uuid4


ROOT = Path(__file__).resolve().parents[2]
# 明确列出用例。名称发生变化时 pytest 必须报错，不能筛选到空集合后仍显示成功。
SUITES = {
    "loss": (
        "native_service::test_unhealthy_service_does_not_refresh_native_lease_even_when_outputs_locked",
        "native_runtime::test_automatic_lease_renewal_ceases_when_the_pipe_does_not_progress",
        "worker_multibus::test_spawn_worker_cleans_up_when_backend_parent_exits",
        "protection_order::test_delayed_presence_from_a_read_only_page_cannot_cancel_lost_retry",
        "protection_order::test_loss_bypasses_full_normal_queue",
    ),
    "recovery": (
        "protection_order::test_recovery_survives_a_transient_windows_inventory_failure",
        "protection_order::test_adapter_retries_are_bounded_and_obey_auto_reconnect",
        "worker_multibus::test_two_workers_have_independent_epochs_outputs_and_faults",
        "bridge_integrity::test_bridge_waits_for_new_source_scope_and_does_not_fill_from_old_ai",
        "bridge_integrity::test_strict_legacy_gap_closes_only_its_control_connection",
    ),
    "overload": (
        "typed_bridge::test_slow_readonly_extended_session_leaves_same_card_peer_receiving_new_source_cycles",
        "bridge::test_slow_sender_timeout_revokes_only_its_card",
        "diagnostics_contracts::test_slow_and_failed_disk_bounds_pending_and_does_not_block_log_or_list",
        "diagnostics_contracts::test_csv_formats_on_writer_and_drains_accepted_samples_after_overflow",
        "protection_order::test_exhausted_protection_queue_blocks_new_authorization",
    ),
}


def run(group):
    root = ROOT / "logs/experiments" / ("faults-" + uuid4().hex)
    root.mkdir(parents=True)
    records = {}
    for name in (*SUITES, "native") if group == "all" else (group,):
        xml = root / f"{name}.xml"
        if name == "native":
            ctest = Path(sys.executable).with_name("ctest.exe")
            cmd = [str(ctest) if ctest.exists() else "ctest", "--test-dir", "build/native",
                   "-C", "Release", "--no-tests=error", "--timeout", "120", "--output-on-failure",
                   "--output-junit", str(xml)]
        else:
            selectors = ["tests/test_" + case.replace("::", ".py::") for case in SUITES[name]]
            cmd = [sys.executable, "-B", "-X", "utf8", "-m", "pytest", "-p", "no:cacheprovider",
                   "--tb=short", "-q", "--junitxml", str(xml), *selectors]
        start = time.monotonic()
        data = records[name] = {"passed": False}
        try:
            with (root / f"{name}.txt").open("xb") as log:
                result = subprocess.run(cmd, cwd=ROOT, stdout=log, stderr=subprocess.STDOUT, timeout=300)
            data["exit_code"] = result.returncode
            tests = list(ET.parse(xml).iter("testcase"))
            failed = [item.get("name") for item in tests if any(
                item.find(k) is not None for k in ("failure", "error", "skipped"))]
            data.update(tests=len(tests), failed_or_skipped=failed)
            data["passed"] = bool(tests and not failed and not result.returncode)
        except (OSError, subprocess.TimeoutExpired, ET.ParseError) as exc:
            data["error"] = str(exc)
        data["elapsed_s"] = round(time.monotonic()-start, 3)
    return dict(kind="offline_faults", schema=1, evidence=str(root), groups=records,
                passed=all(r["passed"] for r in records.values()))
