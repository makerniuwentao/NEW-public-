# -*- coding: utf-8 -*-
"""NEW lab 代码回归门禁（第一道门禁，100% 离线）。

注意（2026-12-19 终审加固）：本门禁只验代码回归与风控红线字面量，
不做回测/样本量/置信区间等统计验证；统计验证由假设回测与影子
（n>=30 且 CI 下限>0）另行裁决，报告中分开标注，禁止冒充。

用法：
  python3 lab/eval_harness.py --target production
  python3 lab/eval_harness.py --target lab/workspace/<实验>/production \
      --tests lab/workspace/<实验>/tests --json

检查项：
  1. 全量编译检查（target 下所有 .py）
  2. 全量离线单测（unittest discover，PYTHONPATH=target）
  3. 多市场状态合成退出基准回归（趋势/震荡/急跌，真实断言）
  4. 四项风控红线扫描：
     - 投资账本已移除（2026-12-19 Cin 要求：index.py 无 TZZB/账本接口/断开告警）
     - max_hold=0（不限持仓数）
     - KILL_SWITCH 优先级（run() 中先于账户熔断与模式分发）
     - 零第三方依赖（AST 检查 import 均为标准库/本地模块；
       ths_sdk_* 为既有可选导入，不在包内、失败被捕获，单独标注）
退出码：全过 0，否则 1。--json 输出机器可读结果。
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import py_compile
import re
import subprocess
import sys
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LAB_DIR.parent
OPTIONAL_IMPORTS = {"ths_sdk_auction", "ths_sdk_quotes"}
BASELINE_FILE = LAB_DIR / "gate_baseline.json"


def count_tests(tests: Path) -> dict:
    """AST 统计每文件 test 方法数与断言数（assert* 调用 + assert 语句）。"""
    out = {}
    for f in sorted(Path(tests).glob("test_*.py")):
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            out[f.name] = {"methods": 0, "asserts": 0, "syntax_error": True}
            continue
        methods = sum(1 for n in ast.walk(tree)
                      if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))
                      and n.name.startswith("test"))
        asserts = sum(1 for n in ast.walk(tree)
                      if isinstance(n, ast.Assert)
                      or (isinstance(n, ast.Call)
                          and isinstance(n.func, ast.Attribute)
                          and n.func.attr.startswith("assert")))
        out[f.name] = {"methods": methods, "asserts": asserts}
    return out


def load_baseline() -> dict | None:
    try:
        return json.loads(BASELINE_FILE.read_text(encoding="utf-8"))
    except Exception:
        return None


def check_test_baseline(tests: Path) -> dict:
    """基线化：任一基线文件方法数/断言数减少（删测/弱化断言）即红灯。"""
    base = load_baseline()
    if not base or not base.get("files"):
        return {"name": "test_baseline", "ok": False,
                "detail": "门禁基线缺失 lab/gate_baseline.json（--update-baseline 显式生成）"}
    cur = count_tests(tests)
    weakened = []
    for name, b in base["files"].items():
        c = cur.get(name)
        if c is None:
            weakened.append(f"{name} 被删除")
        elif c["methods"] < b["methods"] or c["asserts"] < b["asserts"]:
            weakened.append(f"{name} 方法{b['methods']}->{c['methods']} "
                            f"断言{b['asserts']}->{c['asserts']}")
    tot_b = sum(v["methods"] for v in base["files"].values())
    tot_c = sum(v["methods"] for v in cur.values())
    return {"name": "test_baseline", "ok": not weakened,
            "detail": (f"基线{tot_b}方法，当前{tot_c}方法，无弱化" if not weakened
                       else "测试被弱化: " + "; ".join(weakened[:5])),
            "baseline_methods": tot_b, "current_methods": tot_c}


def resolve_target(raw: str) -> Path:
    p = Path(raw)
    if not p.is_absolute():
        cand = (PROJECT_ROOT / p)
        p = cand if cand.exists() else (Path.cwd() / raw)
    return p.resolve()


def check_compile(target: Path) -> dict:
    files = [f for f in sorted(target.rglob("*.py")) if "__pycache__" not in f.parts]
    if not files or not (target / "index.py").exists():
        return {"name": "compile", "ok": False,
                "detail": f"target 无 .py 或缺 index.py: {target}"}
    bad = []
    for f in files:
        if "__pycache__" in f.parts:
            continue
        try:
            compile(f.read_text(encoding="utf-8", errors="replace"),
                    str(f), "exec")  # 不写 __pycache__ 到 target
        except Exception as exc:  # noqa: BLE001
            bad.append(f"{f.relative_to(target)}: {exc}")
    return {"name": "compile", "ok": not bad,
            "detail": f"{len(files)} 个 .py 文件编译" + ("通过" if not bad else f"失败: {bad[:3]}")}


def check_unittests(target: Path, tests: Path) -> dict:
    if not tests.is_dir():
        return {"name": "unittests", "ok": False, "detail": f"测试目录不存在: {tests}"}
    env = dict(os.environ)
    env["PYTHONPATH"] = str(target)
    env["PYTHONSAFEPATH"] = "1"
    env.pop("THS_FUYAO_API_KEY", None)  # 离线：不依赖真实 key
    proc = subprocess.run(
        [sys.executable, "-m", "unittest", "discover", "-s", str(tests)],
        capture_output=True, text=True, timeout=300, env=env,
        cwd=str(Path(tests).resolve().parent))
    out = (proc.stderr or "") + (proc.stdout or "")
    m = re.search(r"Ran (\d+) tests?", out)
    ran = int(m.group(1)) if m else 0
    ms = re.search(r"skipped=(\d+)", out)
    skipped = int(ms.group(1)) if ms else 0
    base = load_baseline()
    # Ran 基线单独记录（AST 方法数含非 TestCase 辅助类，实测 Ran 略少）
    base_methods = (base.get("ran_baseline") or
                    sum(v["methods"] for v in base["files"].values())
                    if base and base.get("files") else None)
    ok = (proc.returncode == 0 and ran > 0 and skipped == 0
          and (base_methods is None or ran >= base_methods))
    tail = out.strip().splitlines()[-3:]
    return {"name": "unittests", "ok": ok, "ran": ran, "skipped": skipped,
            "baseline_methods": base_methods,
            "detail": (f"Ran {ran} skipped={skipped} 基线={base_methods} | "
                       + " | ".join(tail))}


def _bars(step: float, n: int = 30, base: float = 10.0):
    out = []
    for i in range(n):
        c = base + i * step
        out.append({"date": f"2026-11-{i + 1:02d}", "open": c - 0.01,
                    "high": c + 0.08, "low": c - 0.08, "close": c,
                    "volume": 10000})
    return out


def check_exit_benchmarks(target: Path) -> dict:
    """趋势/震荡/急跌合成基准：断言 stage 推进、不误触发、急跌止损。"""
    sys.path.insert(0, str(target))
    try:
        for mod in ("exit_plan", "NEW_exit", "NEW_exit.exit_engine"):
            sys.modules.pop(mod, None)
        import exit_plan
        from NEW_exit.exit_engine import evaluate

        cases = []

        def run_case(name, bars, px, expect_stage, expect_actions):
            d = evaluate({"symbol": "600000", "entry_price": 10,
                          "quantity": 900, "hold_days": 29}, bars, px)
            plan = exit_plan.build(10, px, 900, bars, hold_days=29)
            aligned = (abs(plan["t1"] - d["target1"]) <= 0.01
                       and abs(plan["t2"] - d["target2"]) <= 0.01
                       and plan["stage"] == d["stage"])
            ok = (d["stage"] == expect_stage and d["action"] in expect_actions
                  and aligned)
            cases.append({"case": name, "ok": ok, "action": d["action"],
                          "stage": d["stage"], "aligned": aligned})
            return ok

        trend = run_case("trend_up", _bars(0.02), 11.0, 2, {"REDUCE_2_3"})
        first = run_case("trend_first_target", _bars(0.02), 10.7, 1, {"REDUCE_1_3"})
        sideways = run_case("sideways", _bars(0.0), 10.05, 0, {"HOLD", "WATCH"})
        crash = run_case("crash", _bars(0.0), 9.0, 0, {"EXIT"})
        decide = exit_plan.decide(10, 9.0, 900, _bars(0.0), hold_days=29)
        decide_ok = decide.get("action") == "止损"
        cases.append({"case": "crash_decide_cn", "ok": decide_ok,
                      "action": decide.get("action"), "stage": decide.get("stage")})
        ok = all([trend, first, sideways, crash, decide_ok])
        return {"name": "exit_benchmarks", "ok": ok,
                "detail": "; ".join(
                    f"{c['case']}={c['action']}/stage{c['stage']}"
                    f"{'' if c['ok'] else ' FAIL'}" for c in cases),
                "cases": cases}
    except Exception as exc:  # noqa: BLE001
        return {"name": "exit_benchmarks", "ok": False, "detail": f"异常: {exc!r}"}
    finally:
        if str(target) in sys.path:
            sys.path.remove(str(target))


def check_redlines(target: Path) -> list[dict]:
    index_py = target / "index.py"
    src = index_py.read_text(encoding="utf-8", errors="replace") if index_py.exists() else ""
    out = []

    ledger_gone = ("TZZB" not in src and "tzzb.10jqka" not in src
                   and "投资账本已断开" not in src)
    out.append({"name": "redline_no_ledger", "ok": ledger_gone,
                "detail": "投资账本集成已移除（无 TZZB 凭据/接口/断开告警）"
                          if ledger_gone else "index.py 仍含投资账本集成残留"})

    max_hold_ok = ('ACCOUNTS["real"]["max_hold"] = 0' in src
                   and 'ACCOUNTS["sim"]["max_hold"] = 0' in src
                   and "max_hold <= 0" in src)
    out.append({"name": "redline_max_hold_zero", "ok": max_hold_ok,
                "detail": "real/sim max_hold=0 且 max_hold<=0 表示不限" if max_hold_ok else "max_hold=0 红线缺失"})

    run_src = ""
    mrun = re.search(r"\ndef run\(mode.*?(?=\ndef )", src, re.S)
    if mrun:
        run_src = mrun.group(0)
    pos_kill = run_src.find("if KILL_SWITCH:")
    pos_halt = run_src.find("if ACCOUNT_HALT:")
    pos_mode = run_src.find("if CONCISE_PERSONAL:")
    kill_ok = (pos_kill >= 0 and (pos_halt < 0 or pos_kill < pos_halt)
               and (pos_mode < 0 or pos_kill < pos_mode)
               and 'os.environ.get("KILL_SWITCH"' in src)
    out.append({"name": "redline_kill_switch_priority", "ok": kill_ok,
                "detail": "run() 中 KILL_SWITCH 先于 ACCOUNT_HALT 与模式分发" if kill_ok
                          else "KILL_SWITCH 优先级不成立"})

    local = {p.stem for p in target.rglob("*.py")} | {p.name for p in target.iterdir() if p.is_dir()}
    stdlib = getattr(sys, "stdlib_module_names", set())
    bad, optional_seen = [], set()
    for f in sorted(target.rglob("*.py")):
        if "__pycache__" in f.parts:
            continue
        try:
            tree = ast.parse(f.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            mods = []
            if isinstance(node, ast.Import):
                mods = [a.name.split(".")[0] for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                mods = [node.module.split(".")[0]]
            for mod in mods:
                if mod in OPTIONAL_IMPORTS:
                    optional_seen.add(mod)
                elif mod not in stdlib and mod not in local and mod != "__future__":
                    bad.append(f"{f.relative_to(target)}: {mod}")
    out.append({"name": "redline_zero_third_party", "ok": not bad,
                "detail": ("全部 import 为标准库/本地模块"
                           + (f"；可选导入 {sorted(optional_seen)} 不在包内、失败被捕获" if optional_seen else ""))
                          if not bad else f"第三方 import: {bad[:5]}"})
    return out


def run_harness(target: Path, tests: Path) -> dict:
    checks = [check_compile(target), check_test_baseline(tests),
              check_unittests(target, tests), check_exit_benchmarks(target)]
    checks.extend(check_redlines(target))
    from datetime import datetime, timedelta, timezone
    return {"target": str(target), "tests": str(tests),
            "ok": all(c["ok"] for c in checks), "checks": checks,
            "gate_type": "code_regression+redlines",
            "statistical_validation": "not_evaluated_by_this_gate",
            "timestamp": datetime.now(timezone(timedelta(hours=8))).isoformat(),
            "python": sys.version.split()[0],
            "gate_script_sha256": hashlib.sha256(
                Path(__file__).read_bytes()).hexdigest()}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="NEW lab 评估门禁")
    ap.add_argument("--target", default="production", help="production 或目录路径")
    ap.add_argument("--tests", default=None, help="测试目录（默认 <项目>/tests）")
    ap.add_argument("--json", action="store_true", help="机器可读 JSON 输出")
    ap.add_argument("--update-baseline", action="store_true",
                    help="显式重建测试基线（新增测试后人工执行，留痕）")
    args = ap.parse_args(argv)
    target = resolve_target(args.target)
    tests = Path(args.tests).resolve() if args.tests else PROJECT_ROOT / "tests"
    if args.update_baseline:
        from datetime import datetime, timedelta, timezone
        files = count_tests(tests)
        old = load_baseline() or {}
        BASELINE_FILE.write_text(json.dumps(
            {"generated_at": datetime.now(timezone(timedelta(hours=8))).isoformat(),
             "tests_dir": str(tests), "files": files,
             "ran_baseline": old.get("ran_baseline")},
            ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"基线已更新: {sum(v['methods'] for v in files.values())} 方法 "
              f"{sum(v['asserts'] for v in files.values())} 断言 -> {BASELINE_FILE}")
        return 0
    result = run_harness(target, tests)
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
    else:
        print(f"=== NEW eval_harness target={target} ===")
        for c in result["checks"]:
            print(f"[{'PASS' if c['ok'] else 'FAIL'}] {c['name']}: {c['detail']}")
        print(f"=== {'ALL PASS' if result['ok'] else 'FAILED'} "
              f"({sum(c['ok'] for c in result['checks'])}/{len(result['checks'])}) ===")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())