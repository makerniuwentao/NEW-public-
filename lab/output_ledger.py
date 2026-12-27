#!/usr/bin/env python3
"""假设消化产出账(2026-12-20): 存量分层+影子指标+花费同页唯一数据源。

口径(页上同步写清, 禁口径包装):
- 已回测裁决 = 初步通过+判死(有明确回测结论); 无法补充/证据不足单列,
  不算已消化产出。初步通过多为相对少亏/近似口径, 只进影子, 非已证正期望。
- 影子胜率/Alpha: 已平 n<30 不下结论, 显示暂缺不估算填充。
- 花费: 积分以 points_status 锚点估算(以网页为准); DS 余额取本地
  auto_iterate 账本最后记录并标注数据时间, 过期如实标旧, 不冒充最新。
- 每日快照幂等追加 output_ledger_history.jsonl, 同日重跑覆盖当日行,
  delta 对比上一日快照。数据源缺失记 missing, 数字留 null。
"""
import collections
import glob
import json
import os
from datetime import datetime, timedelta, timezone

BJ = timezone(timedelta(hours=8))
ROOT = os.path.join(os.path.dirname(__file__), "..")
OUT = os.path.join(ROOT, "lab/reports/output_ledger.json")
HIST = os.path.join(ROOT, "lab/reports/output_ledger_history.jsonl")


def _load(path):
    try:
        with open(os.path.join(ROOT, path), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def ds_spend():
    rows = []
    for f in sorted(glob.glob(os.path.join(ROOT, "lab/reports/auto_*.jsonl"))):
        for line in open(f, encoding="utf-8"):
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
    bal = [(r.get("time"), r.get("ds_balance_after")) for r in rows
           if r.get("ds_balance_after") is not None]
    if not bal:
        return None
    first_t, first_b = bal[0]
    last_t, last_b = bal[-1]
    out = {"balance_cny": last_b, "balance_at": last_t,
           "spent_since_first_record_cny": round(first_b - last_b, 2),
           "first_record_at": first_t,
           "note": "本地auto_iterate账本余额差; 服务器轮次未回流本地时数据偏旧,"
                   "以DS平台余额为准, 不冒充最新"}
    # 2026-12-23 UX全修(v74): 账本值是最后一次舰队消费后的记录,另接
    # DeepSeek 平台 API 实时核验(只读 balance 端点)。fail-soft:调不通
    # 就只用账本值,页面如实标注非实时,绝不拿旧值冒充最新。
    try:
        import subprocess
        import sys
        cli = os.path.expanduser(
            "~/workspace/custom-connectors/custom.deepseek/bin/deepseek.py")
        if os.path.exists(cli):
            r = subprocess.run([sys.executable, cli, "balance"],
                               capture_output=True, text=True, timeout=25)
            for b in (json.loads(r.stdout).get("balance_infos") or []):
                if b.get("currency") == "CNY":
                    live = float(b.get("total_balance"))
                    out["balance_live_cny"] = live
                    out["balance_live_at"] = datetime.now(BJ).strftime(
                        "%Y-%m-%d %H:%M")
                    out["spent_vs_live_cny"] = round(first_b - live, 2)
    except Exception:
        pass
    return out


def build(now=None):
    now = now or datetime.now(BJ)
    missing = []
    hypo = _load("lab/public_site/hypo_results.json") or _load(
        "lab/reports/hypo_results.json")
    shadow = _load("lab/public_site/shadow_status.json")
    points = _load("lab/public_site/points_status.json") or _load(
        "lab/reports/points_status.json")
    if not hypo:
        missing.append("hypo_results")
    if not shadow:
        missing.append("shadow_status")
    if not points:
        missing.append("points_status")
    verdicts = collections.Counter(
        v.get("verdict") for v in (hypo or {}).get("results", {}).values())
    total = sum(verdicts.values())
    passed, killed = verdicts.get("初步通过", 0), verdicts.get("判死", 0)
    insufficient = verdicts.get("无法补充", 0) + verdicts.get("证据不足", 0)
    sh = shadow or {}
    closed = sh.get("trades_closed") or 0
    base = sh.get("baseline") or {}
    enough = closed >= 30
    d = {
        "schema": "output_ledger/v1",
        "updated_at": now.strftime("%Y-%m-%d %H:%M"),
        "date": now.strftime("%Y-%m-%d"),
        "missing": missing,
        "hypotheses": {
            "total": total, "backtested_verdict": passed + killed,
            "prelim_pass": passed, "killed": killed,
            "insufficient": insufficient,
            "cannot_supplement": verdicts.get("无法补充", 0),
            "evidence_short": verdicts.get("证据不足", 0),
            "enrolled_shadow": sh.get("enrolled_hypotheses"),
            "source_updated_at": (hypo or {}).get("updated_at"),
            "note": "初步通过多为相对少亏/近似口径只进影子,非已证正期望;"
                    "进影子登记数与初步通过数不一致为已知对账差异,如实并列不掩盖",
        },
        "shadow": {
            "events": sh.get("events"), "open": sh.get("trades_open"),
            "closed": closed, "pending": len(sh.get("pending") or []),
            "trade_days": sh.get("trade_days"),
            "first_date": sh.get("first_date"), "last_date": sh.get("last_date"),
            "strategy_shadow": sh.get("strategy_shadow"),
            "win_rate": base.get("win_rate") if enough else None,
            "alpha_mean_ret": base.get("mean_ret") if enough else None,
            "conclusion": ("已平样本达30可看胜率/Alpha" if enough else
                           f"已平{closed}/30样本不足,不下结论,胜率/Alpha暂缺不估算"),
            "source_updated_at": sh.get("updated_at"),
        },
        "spend": {
            "points": None if not points else {
                "expiring_est": points.get("expiring_est"),
                "total_est": points.get("total_est"),
                "spent_since_anchor": points.get("spent_since_anchor"),
                "expiry": points.get("expiry"),
                "protected_374_untouched": points.get("protected_untouched"),
                "anchor": points.get("anchor"),
                "source_updated_at": points.get("updated_at"),
                "note": "估算口径以网页余额为准;374平台分不动",
            },
            "deepseek": ds_spend(),
        },
    }
    if d["spend"]["deepseek"] is None:
        missing.append("deepseek_balance")
    # 每日快照幂等 + delta
    snap = {"date": d["date"], "total": total, "prelim_pass": passed,
            "killed": killed, "insufficient": insufficient,
            "shadow_closed": closed, "shadow_events": sh.get("events")}
    hist = []
    if os.path.exists(HIST):
        for line in open(HIST, encoding="utf-8"):
            try:
                hist.append(json.loads(line))
            except Exception:
                pass
    prev = next((h for h in reversed(hist) if h.get("date") != d["date"]), None)
    hist = [h for h in hist if h.get("date") != d["date"]] + [snap]
    with open(HIST, "w", encoding="utf-8") as f:
        for h in hist[-90:]:
            f.write(json.dumps(h, ensure_ascii=False) + "\n")
    d["delta_vs_prev"] = None if not prev else {
        "prev_date": prev.get("date"),
        **{k: (snap[k] - prev[k]) if isinstance(prev.get(k), (int, float))
           and isinstance(snap.get(k), (int, float)) else None
           for k in snap if k != "date"}}
    d["history_tail"] = hist[-7:]
    with open(OUT, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False, indent=1)
    return d


if __name__ == "__main__":
    print(json.dumps(build(), ensure_ascii=False)[:600])