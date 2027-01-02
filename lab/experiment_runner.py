# -*- coding: utf-8 -*-
"""ASSAY lab 实验运行器（代码门禁打包器）。

SG1 统计筛选独立于代码回归(eval_harness)和风控红线子集复核。
代码门禁本身不做统计验证，其 statistical_validation 恒为
not_evaluated_by_this_gate；统计验证由 SG1 统计筛选(stats_status)独立完成，
二者分开标注、任一未过都不生成升级包，下游不得把代码门通过读成统计验证通过。
读取 reports/stats_status.json 并对照影子输入、假设 ID 和全文核验。补丁改既有测试文件
默认拦截，须 --allow-test-changes 显式标记并入账。

只在 lab/workspace/<实验名>/ 隔离克隆 production+tests 执行实验；
禁止直接修改 production/。双门禁 = eval_harness 全过 + 风控红线全过，
统计筛选和代码双门均通过才在 lab/releases/ 生成可审核升级包（diff + 报告），
人工审核后才允许合入 production。结果写入 lab/experience_ledger.json。

用法：
  python3 lab/experiment_runner.py --name exp1 --hypothesis "R-1 假设描述" [--patch 文件]

patch 为统一 diff，路径须为 a/production/... b/production/... 或
a/tests/... b/tests/...；触碰克隆目录外路径一律拒绝。
退出码：统计筛选及代码双门通过 0；未通过 2；用法/安全错误 1。
"""
from __future__ import annotations

import argparse
import difflib
import json
import os
import re
import shutil
import subprocess
import uuid
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

if __package__:
    from . import stats_status
elif str(Path(__file__).resolve().parent) in sys.path:
    import stats_status
else:
    # 兼容按文件路径加载运行器的回归测试。
    from lab import stats_status

LAB_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LAB_DIR.parent
WORKSPACE = LAB_DIR / "workspace"
RELEASES = LAB_DIR / "releases"
LEDGER = LAB_DIR / "experience_ledger.json"
BJ = timezone(timedelta(hours=8))

# C-33 F-03/F-05（2026-12-23）：gate2 必须验四红线齐全（集合相等、无重复），
# ok 严格 is True（NaN/Inf/1/"true" 等真值一律不算通过），且验子进程 returncode。
EXPECTED_REDLINES = frozenset({
    "redline_no_ledger", "redline_max_hold_zero",
    "redline_kill_switch_priority", "redline_zero_third_party",
})

# 代码门禁(eval_harness)只做代码回归+风控红线, 不做统计验证:
# 其 statistical_validation 恒为 not_evaluated_by_this_gate (与 eval_harness
# 输出一致)。统计验证是 SG1(stats_status)的独立结论, 账本/报告分开标注。
CODE_GATE_STATISTICAL_VALIDATION = "not_evaluated_by_this_gate"


def _reject_json_constant(value):
    raise ValueError(f"harness JSON 含非法常量 {value}（NaN/Infinity 拒绝）")


def _evaluate_gates(harness, returncode) -> tuple[bool, bool, list[str]]:
    """双门禁严格判定，fail-closed。返回 (gate1, gate2, 失败原因)。"""
    reasons = []
    if returncode != 0:
        reasons.append(f"eval_harness returncode={returncode} != 0")
    if not isinstance(harness, dict):
        return False, False, reasons + ["harness 输出不是 dict"]
    checks = harness.get("checks")
    if not isinstance(checks, list) or not checks:
        return False, False, reasons + ["harness checks 缺失/为空"]
    norm = []
    for c in checks:
        if not isinstance(c, dict) or not isinstance(c.get("name"), str):
            reasons.append("checks 含非 dict/无 name 项")
            continue
        norm.append(c)
        if c.get("ok") is not True and c.get("ok") is not False:
            reasons.append(f"{c['name']} ok 非严格布尔: {c.get('ok')!r}")
    names = [c["name"] for c in norm]
    if len(names) != len(set(names)):
        reasons.append("checks 名称重复")
    gate1 = (returncode == 0 and harness.get("ok") is True
             and len(norm) == len(checks)
             and all(c.get("ok") is True for c in norm) and not reasons)
    redlines = [c for c in norm if c["name"].startswith("redline_")]
    red_names = [c["name"] for c in redlines]
    if set(red_names) != EXPECTED_REDLINES or len(red_names) != len(EXPECTED_REDLINES):
        reasons.append(
            f"红线集合不齐全: got={sorted(red_names)} "
            f"expected={sorted(EXPECTED_REDLINES)}")
    # DS审查采纳: gate2 另须结构完整(无丢弃项/无重复/ok全严格布尔),
    # 防账本 gate_redlines=True 误导下游只读该字段的消费方
    structural_ok = (len(norm) == len(checks)
                     and len(names) == len(set(names))
                     and all(c.get("ok") is True or c.get("ok") is False
                             for c in norm))
    gate2 = (returncode == 0 and structural_ok
             and set(red_names) == EXPECTED_REDLINES
             and len(red_names) == len(EXPECTED_REDLINES)
             and all(c.get("ok") is True for c in redlines))
    return gate1, gate2, reasons


def _now() -> str:
    return datetime.now(BJ).strftime("%Y-%m-%d %H:%M:%S")


def _safe_name(name: str) -> str:
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", name or ""):
        raise ValueError(f"实验名不合法（仅字母数字_-，<=64）: {name!r}")
    return name


def _assert_inside(path: Path, parent: Path) -> Path:
    path = path.resolve()
    parent = parent.resolve()
    if path != parent and parent not in path.parents:
        raise ValueError(f"路径越界，拒绝写入: {path} 不在 {parent} 内")
    return path


def _clone(name: str) -> Path:
    dest = _assert_inside(WORKSPACE / name, WORKSPACE)
    if dest.exists():
        shutil.rmtree(dest)
    dest.mkdir(parents=True)
    for sub in ("production", "tests"):
        shutil.copytree(PROJECT_ROOT / sub, dest / sub,
                        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # tests 中有引用 lab 顶层模块（backtest_runner/self_iterate 等）的用例，
    # 克隆须镜像项目布局补 lab/*.py（只复制顶层模块，不复制 data/workspace/
    # releases，避免递归与数据污染）；patch 仍只能触碰 production/ 与 tests/。
    (dest / "lab").mkdir()
    for py in LAB_DIR.glob("*.py"):
        shutil.copy2(py, dest / "lab" / py.name)
    # lab 子包（如 execution/）同样镜像，否则引用子包的 tests 在克隆里导入失败；
    # 只复制含 __init__.py 的子目录，data*/workspace/releases 无 __init__ 不会被带入。
    for sub in LAB_DIR.iterdir():
        if sub.is_dir() and (sub / "__init__.py").exists():
            shutil.copytree(sub, dest / "lab" / sub.name,
                            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    # tests 也引用 lab/distill 等无 __init__ 子目录的模块（如 hypo_pipeline），
    # 只镜像其中的 *.py，不带数据文件，避免克隆里导入失败误判门禁。
    for sub in LAB_DIR.iterdir():
        if (sub.is_dir() and sub.name not in
                ("data", "workspace", "releases", "__pycache__")
                and not sub.name.startswith("data_")):
            pys = list(sub.glob("*.py"))
            if pys:
                (dest / "lab" / sub.name).mkdir(exist_ok=True)
                for py in pys:
                    shutil.copy2(py, dest / "lab" / sub.name / py.name)
            # public_site 的静态索引 json（stock_index 等）是 app 运行期只读
            # 数据，克隆缺失会让 test_stock_search 误红；只镜像该目录 json，
            # 不带 product.db 等状态文件。
            if sub.name == "public_site":
                (dest / "lab" / sub.name).mkdir(exist_ok=True)
                for js in sub.glob("*.json"):
                    shutil.copy2(js, dest / "lab" / sub.name / js.name)
                # wiring 测试读 sync 脚本原文，缺失会误红门禁
                for sh in sub.glob("*.sh"):
                    shutil.copy2(sh, dest / "lab" / sub.name / sh.name)
    # tests 引用 lab 顶层状态文件（ai_quota/gpu_quota/unlock_guard/
    # video_distill 等 json/jsonl）：复制小文件隔离写入，缺失误红门禁。
    for pat in ("*.json", "*.jsonl"):
        for f in LAB_DIR.glob(pat):
            shutil.copy2(f, dest / "lab" / f.name)
    # sector_youzi 导入期读大矩阵/日线（79M+116M）：只读软链不复制，
    # 门禁本就以本机权限跑补丁代码，软链不扩大实际权限面。
    for rel in ("data_extra/matrix_cache.npz",
                "data_extra/industry_map.json",
                "data_tushare/daily"):
        src = LAB_DIR / rel
        if src.exists():
            dst = dest / "lab" / rel
            dst.parent.mkdir(parents=True, exist_ok=True)
            if not dst.exists():
                # 相对软链(DS审采纳):克隆目录整体搬移不断链
                dst.symlink_to(os.path.relpath(src, dst.parent))
    return dest


def _validate_patch(patch_text: str, allow_test_changes: bool = False) -> list[str]:
    """校验 patch 只触碰 production/ 或 tests/ 内的相对路径。"""
    touched = []
    for line in patch_text.splitlines():
        if line.startswith(("--- ", "+++ ")):
            raw = line[4:].strip().split("\t")[0]
            if raw == "/dev/null":
                continue
            rel = re.sub(r"^[ab]/", "", raw)
            if rel.startswith("/") or ".." in Path(rel).parts:
                raise ValueError(f"patch 路径越界，拒绝: {raw}")
            if not (rel.startswith("production/") or rel.startswith("tests/")):
                raise ValueError(f"patch 只能触碰 production/ 或 tests/: {raw}")
            touched.append(rel)
    if not allow_test_changes:
        blocked = [r for r in set(touched)
                   if r.startswith("tests/") and (PROJECT_ROOT / r).exists()]
        if blocked:
            raise ValueError(
                "TEST_CHANGE_BLOCKED 补丁改既有测试文件被拦截（防弱化测试过门）: "
                f"{sorted(blocked)}；确需改测试加 --allow-test-changes 并在报告标记")
    if not touched:
        raise ValueError("patch 中未找到文件路径")
    return sorted(set(touched))


def _apply_patch(clone: Path, patch_path: Path, allow_test_changes: bool = False) -> list[str]:
    text = patch_path.read_text(encoding="utf-8", errors="replace")
    touched = _validate_patch(text, allow_test_changes)
    proc = subprocess.run(["patch", "-p1", "--forward", "--no-backup-if-mismatch", "-d", str(clone)],
                          input=text, capture_output=True, text=True, timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"patch 应用失败: {proc.stdout} {proc.stderr}")
    return touched


def _snapshot() -> dict:
    """克隆时冻结基线内容，diff 不受运行期状态文件改写污染（M3）。"""
    snap = {}
    for sub in ("production", "tests"):
        base = PROJECT_ROOT / sub
        for f in base.rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
                snap[f"{sub}/{f.relative_to(base)}"] = f.read_bytes()
    return snap


def _diff_vs_baseline(clone: Path, snap: dict | None = None) -> tuple[str, list[str]]:
    if snap is None:
        snap = _snapshot()
    chunks, changed = [], []
    clone_files = {}
    for sub in ("production", "tests"):
        for f in (clone / sub).rglob("*"):
            if f.is_file() and "__pycache__" not in f.parts and f.suffix != ".pyc":
                clone_files[f"{sub}/{f.relative_to(clone / sub)}"] = f.read_bytes()
    for rel in sorted(set(snap) | set(clone_files)):
        a_b, b_b = snap.get(rel), clone_files.get(rel)
        if a_b != b_b:
            changed.append(rel)
            a = (a_b or b"").decode("utf-8", "replace").splitlines(keepends=True)
            b = (b_b or b"").decode("utf-8", "replace").splitlines(keepends=True)
            chunks.extend(difflib.unified_diff(
                a, b, fromfile=f"a/{rel}", tofile=f"b/{rel}"))
    return "".join(chunks), changed


def _append_ledger(entry: dict) -> None:
    data = {"experiments": []}
    if LEDGER.exists():
        try:
            data = json.loads(LEDGER.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(
                f"账本损坏，fail-closed 保留原文件不覆写: {LEDGER} ({exc})") from exc
    data.setdefault("experiments", []).append(entry)
    tmp = LEDGER.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    tmp.replace(LEDGER)  # 原子替换，防并发/截断抹历史（H3）


def run_experiment(name: str, hypothesis: str = "", patch: str | None = None,
                   allow_test_changes: bool = False) -> dict:
    name = _safe_name(name)
    run_id = datetime.now(BJ).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
    stats = stats_status.verify(hypothesis, LAB_DIR / "reports")
    entry = {"time": _now(), "name": name, "run_id": run_id,
             "hypothesis": hypothesis, "patch": patch or "",
             "allow_test_changes": allow_test_changes,
             "gate_harness": None, "gate_redlines": None, "gate_code": None,
             "harness_returncode": None, "checks": [], "changed": [], "touched": [],
             "unexpected_changed": [], "test_changes": [],
             "gate_stats": False, "stats_status": stats["stats_status"],
             "statistical_validation": stats,
             "code_gate_statistical_validation": CODE_GATE_STATISTICAL_VALIDATION,
             "gate_reasons": stats["reasons"],
             "passed": False, "release": None, "workspace": None}
    if stats["passed"] is not True:
        _append_ledger(entry)
        return entry

    snap = _snapshot()
    clone = _clone(f"{name}-{run_id}")
    touched = _apply_patch(clone, Path(patch), allow_test_changes) if patch else []
    proc = subprocess.run(
        [sys.executable, str(LAB_DIR / "eval_harness.py"),
         "--target", str(clone / "production"),
         "--tests", str(clone / "tests"), "--json"],
        capture_output=True, text=True, timeout=600, cwd=str(clone))
    try:
        harness = json.loads(proc.stdout, parse_constant=_reject_json_constant)
    except Exception:
        harness = {"ok": False, "checks": [],
                   "error": (proc.stdout + proc.stderr)[-2000:]}
    gate1, gate2, gate_reasons = _evaluate_gates(harness, proc.returncode)
    # 规范化 checks 供报告/账本：ok 只认严格 True，防 NaN 写入账本 JSON
    _raw_checks = harness.get("checks") if isinstance(harness, dict) else None
    checks = [{"name": c.get("name", "?"), "ok": c.get("ok") is True,
               "detail": str(c.get("detail", ""))}
              for c in _raw_checks if isinstance(c, dict)] \
        if isinstance(_raw_checks, list) else []
    diff_text, changed = _diff_vs_baseline(clone, snap)
    unexpected = sorted(set(changed) - set(touched))
    test_changes = sorted(c for c in changed
                          if c.startswith("tests/") and c in snap)
    # harness 可耗时数分钟。打包前须再次核对同一份裁决及当前统计输入。
    latest = stats_status.verify(hypothesis, LAB_DIR / "reports")
    if latest != stats and latest["passed"] is True:
        latest = dict(latest, passed=False, reasons=["stats_changed_during_run"])
    gate_reasons.extend(latest["reasons"])
    passed = (latest["passed"] is True and gate1 and gate2 and not unexpected
              and (allow_test_changes or not test_changes))

    release_path = None
    if passed:
        release = _assert_inside(RELEASES / f"{name}-{run_id}", RELEASES)
        if release.exists():
            shutil.rmtree(release)
        release.mkdir(parents=True)
        (release / "change.patch").write_text(diff_text, encoding="utf-8")
        (release / "harness.json").write_text(
            json.dumps(harness, ensure_ascii=False, indent=2), encoding="utf-8")
        report = [
            f"# 实验升级包：{name}", "",
            f"- 时间：{_now()}（北京时间）",
            f"- 假设：{hypothesis or '（未填写）'}",
            f"- 代码门禁：eval_harness={'PASS' if gate1 else 'FAIL'}，"
            f"风控红线复核={'PASS' if gate2 else 'FAIL'}",
            f"- 代码门禁的统计验证：{CODE_GATE_STATISTICAL_VALIDATION}"
            "（eval_harness 只做代码回归+红线，统计验证由 SG1 独立完成）",
            f"- SG1：通过筛选，待核验。stats_status={latest['stats_status']}，"
            f"n={latest['n']}，n_effective={latest['n_effective']}，"
            f"p={latest['p_value']}，{latest['correction_method']}="
            f"{latest['p_adjusted']}，power={latest['power']}",
            f"- 假设哈希：{latest['hypothesis_hash']}，统计输入：{latest['source_sha256']}",
            f"- 改既有测试：{test_changes or '无'}"
            f"（allow_test_changes={allow_test_changes}）",
            f"- 未声明变更：{unexpected or '无'}",
            f"- run_id：{run_id}",
            f"- 变更文件：{changed or '无（基线复跑）'}",
            "", "## 门禁明细", "",
        ]
        report += [f"- [{'PASS' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}"
                   for c in checks]
        report += ["", "## 审核说明", "",
                   "本包仅供人工审核。审核通过前禁止合入 production/；",
                   "合入时只应用 change.patch，并复跑 eval_harness。"]
        (release / "REPORT.md").write_text("\n".join(report) + "\n", encoding="utf-8")
        release_path = str(release.relative_to(PROJECT_ROOT))

    entry.update({
        "time": _now(), "touched": touched, "changed": changed,
        "gate_harness": gate1, "gate_redlines": gate2,
        "gate_reasons": gate_reasons, "harness_returncode": proc.returncode,
        "gate_code": gate1 and gate2,
        "gate_stats": latest["passed"], "stats_status": latest["stats_status"],
        "statistical_validation": latest,
        "code_gate_statistical_validation": CODE_GATE_STATISTICAL_VALIDATION,
        "test_changes": test_changes, "unexpected_changed": unexpected,
        "passed": passed,
        "checks": [{"name": c["name"], "ok": c["ok"]} for c in checks],
        "release": release_path, "workspace": str(clone.relative_to(PROJECT_ROOT)),
    })
    _append_ledger(entry)
    return entry


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ASSAY lab 实验运行器（SG1 + 代码双门禁）")
    ap.add_argument("--name", required=True, help="实验名")
    ap.add_argument("--hypothesis", default="", help="假设 ID、空格和完整假设描述")
    ap.add_argument("--patch", default=None, help="统一 diff 文件路径")
    ap.add_argument("--allow-test-changes", action="store_true",
                    help="显式允许补丁改既有测试（入账标记，人工重点审核）")
    args = ap.parse_args(argv)
    try:
        entry = run_experiment(args.name, args.hypothesis, args.patch,
                               args.allow_test_changes)
    except (ValueError, RuntimeError, OSError,
            subprocess.TimeoutExpired) as exc:
        print(f"[REJECT] {exc}")
        try:
            _append_ledger({"time": _now(), "name": args.name,
                            "hypothesis": args.hypothesis, "passed": False,
                            "rejected": str(exc),
                            "allow_test_changes": args.allow_test_changes,
                            "gate_stats": False, "release": None,
                            "code_gate_statistical_validation":
                                CODE_GATE_STATISTICAL_VALIDATION,
                            "statistical_validation": "unverified"})
        except Exception as lexc:  # 账本本身损坏时保留原文件，仅报错
            print(f"[LEDGER] {lexc}")
        return 1
    if not entry["gate_stats"]:
        print(f"SG1 阻断，未验证：{', '.join(entry['gate_reasons'])}，不生成升级包。")
        return 2
    print(f"实验 {entry['name']}: harness={'PASS' if entry['gate_harness'] else 'FAIL'} "
          f"redlines={'PASS' if entry['gate_redlines'] else 'FAIL'} "
          f"changed={entry['changed'] or '无'}")
    if entry["passed"]:
        print(f"SG1 筛选及代码双门通过，升级包已生成: {entry['release']}（待人工核验）")
        return 0
    print("代码门禁未通过，已拦截：不生成升级包，production 未被修改。")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())