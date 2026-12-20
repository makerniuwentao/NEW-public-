# -*- coding: utf-8 -*-
"""NEW lab 实验运行器（代码门禁打包器）。

2026-12-19 终审加固：所谓双门禁=代码回归(eval_harness)+风控红线，
第二道是第一道的子集复核，不含统计验证；统计验证（回测/影子
n>=30 且 CI 下限>0）另行裁决，报告分开标注。补丁改既有测试文件
默认拦截，须 --allow-test-changes 显式标记并入账。

只在 lab/workspace/<实验名>/ 隔离克隆 production+tests 执行实验；
禁止直接修改 production/。双门禁 = eval_harness 全过 + 风控红线全过，
双过才在 lab/releases/<实验名>/ 生成可审核升级包（diff + 报告），
人工审核后才允许合入 production。结果写入 lab/experience_ledger.json。

用法：
  python3 lab/experiment_runner.py --name exp1 --hypothesis "假设描述"
  python3 lab/experiment_runner.py --name exp1 --patch /path/to/change.patch

patch 为统一 diff，路径须为 a/production/... b/production/... 或
a/tests/... b/tests/...；触碰克隆目录外路径一律拒绝。
退出码：双门禁通过 0；未通过 2；用法/安全错误 1。
"""
from __future__ import annotations

import argparse
import difflib
import json
import re
import shutil
import subprocess
import uuid
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LAB_DIR.parent
WORKSPACE = LAB_DIR / "workspace"
RELEASES = LAB_DIR / "releases"
LEDGER = LAB_DIR / "experience_ledger.json"
BJ = timezone(timedelta(hours=8))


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
    if patch and not hypothesis.strip():
        raise ValueError("带 patch 的实验必须填写 --hypothesis（可证伪假设）")
    run_id = datetime.now(BJ).strftime("%Y%m%d%H%M%S") + "-" + uuid.uuid4().hex[:6]
    snap = _snapshot()
    clone = _clone(f"{name}-{run_id}")
    touched = _apply_patch(clone, Path(patch), allow_test_changes) if patch else []
    proc = subprocess.run(
        [sys.executable, str(LAB_DIR / "eval_harness.py"),
         "--target", str(clone / "production"),
         "--tests", str(clone / "tests"), "--json"],
        capture_output=True, text=True, timeout=600, cwd=str(clone))
    try:
        harness = json.loads(proc.stdout)
    except Exception:
        harness = {"ok": False, "checks": [],
                   "error": (proc.stdout + proc.stderr)[-2000:]}
    checks = harness.get("checks", [])
    redlines = [c for c in checks if c["name"].startswith("redline_")]
    gate1 = bool(harness.get("ok"))
    gate2 = bool(redlines) and all(c["ok"] for c in redlines)
    diff_text, changed = _diff_vs_baseline(clone, snap)
    unexpected = sorted(set(changed) - set(touched))
    test_changes = sorted(c for c in changed
                          if c.startswith("tests/") and c in snap)
    passed = (gate1 and gate2 and not unexpected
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
            "- 统计验证：未由本门禁评估（回测/影子 n>=30 且 CI 下限>0 另行裁决，"
            "代码门禁通过 != 假设成立）",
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

    entry = {"time": _now(), "name": name, "run_id": run_id,
             "hypothesis": hypothesis,
             "patch": patch or "", "touched": touched, "changed": changed,
             "gate_harness": gate1, "gate_redlines": gate2,
             "gate_code": gate1 and gate2,
             "statistical_validation": "not_evaluated_by_this_gate",
             "allow_test_changes": allow_test_changes,
             "test_changes": test_changes, "unexpected_changed": unexpected,
             "passed": passed,
             "checks": [{"name": c["name"], "ok": c["ok"]} for c in checks],
             "release": release_path,
             "workspace": str(clone.relative_to(PROJECT_ROOT))}
    _append_ledger(entry)
    return entry


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="NEW lab 实验运行器（双门禁）")
    ap.add_argument("--name", required=True, help="实验名")
    ap.add_argument("--hypothesis", default="", help="可证伪假设描述")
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
                            "statistical_validation":
                                "not_evaluated_by_this_gate"})
        except Exception as lexc:  # 账本本身损坏时保留原文件，仅报错
            print(f"[LEDGER] {lexc}")
        return 1
    print(f"实验 {entry['name']}: harness={'PASS' if entry['gate_harness'] else 'FAIL'} "
          f"redlines={'PASS' if entry['gate_redlines'] else 'FAIL'} "
          f"changed={entry['changed'] or '无'}")
    if entry["passed"]:
        print(f"双门禁通过，升级包已生成: {entry['release']}（待人工审核）")
        return 0
    print("代码门禁未通过，已拦截：不生成升级包，production 未被修改。")
    return 2


if __name__ == "__main__":
    raise SystemExit(main())