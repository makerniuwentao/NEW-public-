# -*- coding: utf-8 -*-
"""ASSAY lab 滚动验证 + 入场口径对齐评估（轨道二）。

1) walk-forward：入场点按日期切折，每折训练 12 个月 / 测试 3 个月、
   步进 3 个月（测试段互不重叠）。参数组在同一批入场点成对比较；
   逐折报告测试段 Δ 与训练段 Δ（看假设在训练段是否成立、测试段是否
   延续），汇总胜折数与合并测试段 bootstrap CI。候选参数是预先指定
   的假设，不在任何折内调参。

2) 入场口径对齐：只读复刻 production/index.py 主扫描的选股链路中
   可用日线离线复现的部分：
   - 股票池：主板+创业板，排除科创板 688/北交所/ST/股价<2（与
     fetch_stock_list 一致；离线池为 lab 缓存样本而非全市场 2500 只）
   - 7 条规则策略（均量线突破/海龟/高紧旗形/涨停洗盘/上涨回调/
     RPS动量/多周期RPS）逐字复刻公式，各取 top5（TOP_N=5）
   - hits 计数 + 权重分排序、_tradable 过滤、妖股/排雷黑名单
     （近5日涨停≥2、振幅>12%、近20日单日跌>8%）
   - batch 取前 10（PUSH_TOPN），实盘池仅主板
   无法离线复现（见报告）：盘中未收盘 K 线时点、换手率分位过滤
   （腾讯缓存无 turn）、大盘防守熔断（regime 依赖盘中指数情绪，
   且 BREAKOUT_STRATEGIES 含全部 7 条规则，熔断即候选归零）、
   ML 影子/否决（默认 shadow 不进名单）、题材加分、交易纪律过滤
   （原依赖账本清仓记录，2026-12-19 账本已移除、恒为空）、竞价/尾盘/资金流等盘中模块、
   score_stock 可执行性与空仓决策（依赖账户与计划参数）。
   海龟的成交额>1亿用 close*volume*100（手）估算。

用法：
  python3 lab/walk_forward.py --json lab/reports/walk_forward.json
"""
from __future__ import annotations

import argparse
import json
import statistics as st
import sys
from datetime import date
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(LAB_DIR))
import backtest_runner as bt

CANDIDATE = {**bt.BASELINE, "t1_r": 1.0, "t2_r": 2.0}
COST = 0.30


# ── 成对交易计算 ────────────────────────────────────────────────────────
def compute_trades(bars_by_code, entry_points, param_sets, hold_cap=20,
                   exit_mode="hold"):
    """entry_points: [(code, i_sig, entry_date)]；返回每组 {key: trade}。"""
    out = []
    for params in param_sets:
        trades = {}
        for code, i, _d in entry_points:
            res = bt.simulate_exit(bars_by_code[code], i, params,
                                   hold_cap=hold_cap, code=code,
                                   exit_mode=exit_mode)
            if res:
                trades[f"{code}@{i}"] = {**res, "code": code}
        out.append(trades)
    return out


def _seg_metrics(trades, keys):
    rets = [trades[k]["ret"] - COST for k in keys if k in trades]
    if not rets:
        return {"n": 0}
    return {"n": len(rets), "mean_ret": round(st.mean(rets), 3),
            "median_ret": round(st.median(rets), 3),
            "win_rate": round(100 * sum(1 for r in rets if r > 0) / len(rets), 1)}


def _paired_diff(base, cand, keys):
    diffs = [cand[k]["ret"] - base[k]["ret"] for k in keys
             if k in base and k in cand]
    if not diffs:
        return {"mean": None, "ci95": None, "paired_n": 0, "diffs": []}
    return {"mean": round(st.mean(diffs), 3), "ci95": bt.boot_ci(diffs),
            "paired_n": len(diffs), "diffs": diffs}


def _add_months(d: date, months: int) -> date:
    y = d.year + (d.month - 1 + months) // 12
    m = (d.month - 1 + months) % 12 + 1
    return date(y, m, 1)


def walk_forward(bars_by_code, entry_points, param_sets,
                 train_months=12, test_months=3, step_months=3):
    """多折滚动：首折训练段从最早入场月起 12 个月，测试紧随其后。"""
    entry_points = sorted(entry_points, key=lambda x: x[2])
    trades = compute_trades(bars_by_code, entry_points, param_sets)
    key_date = {f"{c}@{i}": d for c, i, d in entry_points}
    if not entry_points:
        return {"folds": [], "pooled": []}
    first = date.fromisoformat(entry_points[0][2])
    last = date.fromisoformat(entry_points[-1][2])
    folds = []
    fold_start = date(first.year, first.month, 1)
    while True:
        train_beg = fold_start
        test_beg = _add_months(train_beg, train_months)
        test_end = _add_months(test_beg, test_months)
        if test_beg > last:
            break
        # 最后一折测试段可不足 3 个月（数据到头），如实标注实际区间
        # purge: 训练入场持有期(20交易日≈28日历日)跨入测试段者剔除
        from datetime import timedelta as _td
        purge_beg = (test_beg - _td(days=28)).isoformat()
        emb_end = (test_beg + _td(days=28)).isoformat()  # embargo
        train_keys = [k for k, d in key_date.items()
                      if train_beg.isoformat() <= d < purge_beg]
        test_keys = [k for k, d in key_date.items()
                     if emb_end <= d < test_end.isoformat()]
        fold = {"train_range": [train_beg.isoformat(), test_beg.isoformat()],
                "test_range": [test_beg.isoformat(),
                               min(test_end, _add_months(last, 1)).isoformat()],
                "train_entry_points": len(train_keys),
                "test_entry_points": len(test_keys), "results": []}
        for idx, params in enumerate(param_sets):
            row = {"params": {**bt.BASELINE, **params},
                   "train": _seg_metrics(trades[idx], train_keys),
                   "test": _seg_metrics(trades[idx], test_keys)}
            if idx > 0:
                tr = _paired_diff(trades[0], trades[idx], train_keys)
                te = _paired_diff(trades[0], trades[idx], test_keys)
                row["train_diff"] = {k: tr[k] for k in ("mean", "ci95", "paired_n")}
                row["test_diff"] = {k: te[k] for k in ("mean", "ci95", "paired_n")}
            fold["results"].append(row)
        folds.append(fold)
        fold_start = _add_months(fold_start, step_months)
    # 合并全部折测试段（互不重叠）成对 Δ
    pooled = []
    all_test_keys = []
    from datetime import timedelta as _td2
    for fold in folds:
        tb, te = fold["test_range"]
        emb = (date.fromisoformat(tb) + _td2(days=28)).isoformat()
        all_test_keys += [k for k, d in key_date.items() if emb <= d < te]
    for idx, params in enumerate(param_sets):
        row = {"params": {**bt.BASELINE, **params},
               "test": _seg_metrics(trades[idx], all_test_keys)}
        if idx > 0:
            d = _paired_diff(trades[0], trades[idx], all_test_keys)
            row["test_diff"] = {k: d[k] for k in ("mean", "ci95", "paired_n")}
            wins = sum(1 for f in folds
                       if (f["results"][idx].get("test_diff") or {}).get("mean")
                       is not None and f["results"][idx]["test_diff"]["mean"] > 0)
            row["win_folds"] = wins
            row["total_folds"] = len(folds)
        pooled.append(row)
    return {"folds": folds, "pooled": pooled, "exit_mode": "hold",
            "purge_embargo_days": 28,
            "entry_points": len(entry_points),
            "date_range": [entry_points[0][2], entry_points[-1][2]]}


def breakout_entry_points(bars_by_code, exclude_star=False):
    pts = []
    for code, bars in sorted(bars_by_code.items()):
        if exclude_star and code.startswith(("688", "689")):
            continue
        if len(bars) < 60:
            continue
        for i in bt.entries(bars):
            pts.append((code, i, bars[i + 1]["date"]))
    return sorted(pts, key=lambda x: x[2])


# ── 入场口径对齐：复刻 production 7 条规则策略 ─────────────────────────
def _ma(vals, n):
    return sum(vals[-n:]) / n if len(vals) >= n else None


class AlignedScanner:
    """逐日扫描：每只股票预计算数组，按 production 公式逐日判定。

    与 production 的差异（诚实标注）：信号日用收盘完整日线（production
    盘中扫描时最后一根 K 线未收盘）；成交额估算；无换手率过滤；
    无大盘熔断/题材/纪律过滤；股票池为缓存样本（RPS 分位基于样本
    而非全市场，TOP5 竞争强度远低于全市场 2500 只）。
    """

    STRATEGY_NAMES = ["均量线突破", "海龟交易法则", "高紧旗形突破",
                      "涨停洗盘", "上涨回调", "RPS动量突破", "多周期RPS突破"]
    WEIGHTS = [10, 8, 6, 4, 2, 1, 1]

    def __init__(self, bars_by_code):
        # production 股票池排除科创板/北交所；价格<2 在扫描日判定
        self.data = {}
        for code, bars in bars_by_code.items():
            if code.startswith(("688", "689", "4", "8", "920")):
                continue
            if len(bars) < 260:
                continue
            self.data[code] = {
                "bars": bars,
                "date_idx": {b["date"]: i for i, b in enumerate(bars)},
                "close": [float(b["close"]) for b in bars],
                "open": [float(b["open"]) for b in bars],
                "high": [float(b["high"]) for b in bars],
                "low": [float(b["low"]) for b in bars],
                "vol": [float(b.get("volume") or 0) for b in bars],
            }
        self.all_dates = sorted({b["date"] for d in self.data.values()
                                 for b in d["bars"]})

    def _rps(self, period, idx_of):
        pcts = {}
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is not None and i > period:
                pcts[code] = d["close"][i] / d["close"][i - period] - 1
        ordered = sorted(pcts.items(), key=lambda x: x[1])
        n = len(ordered)
        return {code: (j + 1) / n * 100 for j, (code, _p) in enumerate(ordered)} if n else {}

    def _strategy_picks(self, idx_of):
        """返回 {策略名: [code,...top5]}，公式逐字对应 production。"""
        picks = {}
        # ① 均量线突破：MA5上穿MA20 + 量>20日均量1.5倍
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 20:
                continue
            c, v = d["close"], d["vol"]
            ma5, ma20 = _ma(c[i - 4:i + 1], 5), _ma(c[i - 19:i + 1], 20)
            pma5, pma20 = _ma(c[i - 5:i], 5), _ma(c[i - 20:i], 20)
            vma20 = _ma(v[i - 20:i], 20)
            if None in (ma5, ma20, pma5, pma20, vma20) or vma20 <= 0:
                continue
            if pma5 < pma20 and ma5 > ma20 and v[i] > vma20 * 1.5:
                scored.append((code, v[i] / vma20))
        picks["均量线突破"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ② 海龟：突破前20日高点 + 成交额过亿(估算) + 阳线 + 真涨
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 21:
                continue
            high20 = max(d["high"][i - 20:i])
            amount = d["close"][i] * d["vol"][i] * 100  # 量为手，估算成交额
            if (d["close"][i] > high20 and amount > 1e8
                    and d["close"][i] > d["open"][i]
                    and d["close"][i] > d["close"][i - 1]):
                scored.append((code, amount))
        picks["海龟交易法则"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ③ 高紧旗形：40日涨幅>60% + 10日振幅<15% + 高位 + 缩量
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 40:
                continue
            h40 = max(d["high"][i - 39:i + 1]); l40 = min(d["low"][i - 39:i + 1])
            h10 = max(d["high"][i - 9:i + 1]); l10 = min(d["low"][i - 9:i + 1])
            if l40 == 0 or l10 == 0:
                continue
            vma20 = _ma(d["vol"][i - 20:i], 20)
            if (h40 / l40 > 1.6 and h10 / l10 < 1.15 and l10 >= h40 * 0.8
                    and vma20 and d["vol"][i] < vma20 * 0.6):
                scored.append((code, (h40 / l40) / (h10 / l10)))
        picks["高紧旗形突破"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ④ 涨停洗盘：昨涨停(≥9.5%，production 不分板块) + 今收阴放量 + 不破昨收
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 3:
                continue
            c, o, v, lo = d["close"], d["open"], d["vol"], d["low"]
            if (c[i - 1] >= c[i - 2] * 1.095 and c[i] < o[i]
                    and v[i] > v[i - 1] * 2 and lo[i] >= c[i - 1]):
                drop = max((c[i - 1] - c[i]) / c[i - 1], 0.001)
                scored.append((code, (v[i] / v[i - 1]) / drop))
        picks["涨停洗盘"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ⑤ 上涨回调：MA20>MA60 中放量急跌(≤-9.5%)
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 60:
                continue
            c, v = d["close"], d["vol"]
            pma20, pma60 = _ma(c[i - 20:i], 20), _ma(c[i - 60:i], 60)
            vma20 = _ma(v[i - 19:i + 1], 20)
            if None in (pma20, pma60, vma20) or vma20 <= 0:
                continue
            if pma20 > pma60 and c[i] <= c[i - 1] * 0.905 and v[i] > vma20 * 2:
                drop = (c[i - 1] - c[i]) / c[i - 1]
                scored.append((code, (v[i] / vma20) * drop))
        picks["上涨回调"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ⑥ RPS动量：120日RPS≥90 + 接近120日高点
        rps120 = self._rps(120, idx_of)
        scored = []
        for code, d in self.data.items():
            i = idx_of.get(code)
            if i is None or i < 60 or rps120.get(code, 0) < 90:
                continue
            high120 = max(d["high"][max(0, i - 119):i + 1])
            if d["close"][i] >= high120 * 0.90:
                scored.append((code, rps120[code]))
        picks["RPS动量突破"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        # ⑦ 多周期RPS：20/120/250 加权 + 三不碰
        rs, rm, rl = self._rps(20, idx_of), self._rps(120, idx_of), self._rps(250, idx_of)
        scored = []
        for code in self.data:
            if code not in rl:
                continue
            r_s, r_m, r_l = rs.get(code, 0), rm.get(code, 0), rl[code]
            if r_l < 50 or (r_s >= 95 and r_m < 70) or (r_s < 40 and r_m < 60):
                continue
            score = r_s * 0.20 + r_m * 0.50 + r_l * 0.30
            if r_l >= 70 and r_m >= 80 and 60 <= r_s <= 90:
                score += 10
            if r_s >= 95 and r_m < 80:
                score -= 20
            if r_s >= 95 and r_m >= 95 and r_l >= 95:
                score -= 10
            scored.append((code, score))
        picks["多周期RPS突破"] = [c for c, _s in sorted(scored, key=lambda x: -x[1])[:5]]
        return picks

    def _tradable(self, code, i):
        d = self.data[code]
        if i < 1 or d["vol"][i] <= 0 or d["close"][i] < 2.0:
            return False
        hi, lo, c = d["high"][i], d["low"][i], d["close"][i]
        if hi == lo:
            return False
        pct = (c / d["close"][i - 1] - 1) * 100
        limit = 20 if code.startswith(("300", "301")) else 10
        if abs(pct) >= limit - 0.3 and abs(hi - lo) < c * 0.005:
            return False
        return True

    def _blacklisted(self, code, i):
        """妖股/排雷黑名单中可离线复现部分（无换手率分位）。"""
        d = self.data[code]
        c = d["close"]
        lim = 20.0 if code.startswith(("300", "301")) else 10.0
        limitups = 0
        for j in range(max(1, i - 4), i + 1):  # production 循环排除最后一日
            if j < i and c[j - 1] > 0 and (c[j] / c[j - 1] - 1) * 100 >= lim - 0.5:
                limitups += 1
        if limitups >= 2:
            return True
        amp = (d["high"][i] - d["low"][i]) / c[i] * 100 if c[i] > 0 else 0
        if amp > 12:
            return True
        drop20 = min(((c[j] / c[j - 1] - 1) * 100
                      for j in range(max(1, i - 19), i + 1) if c[j - 1] > 0),
                     default=0.0)
        return abs(drop20) > 8

    def scan_day(self, day):
        """返回当日实盘池入场 [(code, i_sig)] 与诊断信息。"""
        idx_of = {code: d["date_idx"][day] for code, d in self.data.items()
                  if day in d["date_idx"]}
        picks = self._strategy_picks(idx_of)
        hits, strat_of = {}, {}
        for name in self.STRATEGY_NAMES:
            for code in picks.get(name, []):
                if self._tradable(code, idx_of[code]):
                    hits[code] = hits.get(code, 0) + 1
                    strat_of.setdefault(code, []).append(name)
        ranking = []
        for code, h in hits.items():
            score = sum(self.WEIGHTS[self.STRATEGY_NAMES.index(s)]
                        for s in strat_of[code])
            ranking.append((code, h, score))
        ranking.sort(key=lambda x: (x[1], x[2]), reverse=True)
        ranking = [r for r in ranking
                   if not self._blacklisted(r[0], idx_of[r[0]])]
        batch = ranking[:10]  # PUSH_TOPN
        real = [r for r in batch if not r[0].startswith(("300", "301"))]
        return ([(code, idx_of[code]) for code, _h, _s in real],
                {"candidates": len(ranking), "batch": len(batch),
                 "real_pool": len(real),
                 "picks": {k: len(v) for k, v in picks.items()}})

    def entry_points(self, min_history=260):
        """全区间逐日扫描生成入场点（次日开盘买，与回测口径一致）。"""
        pts, diag_days = [], 0
        total_cand = total_real = 0
        for day in self.all_dates:
            # 至少一只股票有足够历史才扫（RPS250 需要 251 根）
            if not any(d["date_idx"].get(day, -1) >= min_history
                       for d in self.data.values()):
                continue
            real, diag = self.scan_day(day)
            diag_days += 1
            total_cand += diag["candidates"]
            total_real += diag["real_pool"]
            for code, i in real:
                bars = self.data[code]["bars"]
                if i + 1 < len(bars):
                    pts.append((code, i, bars[i + 1]["date"]))
        pts.sort(key=lambda x: x[2])
        diag = {"scan_days": diag_days, "universe": len(self.data),
                "avg_candidates_per_day": round(total_cand / diag_days, 2) if diag_days else 0,
                "avg_real_pool_per_day": round(total_real / diag_days, 2) if diag_days else 0}
        return pts, diag


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ASSAY lab 滚动验证")
    ap.add_argument("--data-dir", default=str(bt.DATA_DIR))
    ap.add_argument("--json", default="")
    args = ap.parse_args(argv)
    bars = bt.load_cache(Path(args.data_dir))
    if not bars:
        print("错误：lab/data 无缓存")
        return 2
    grid = bt.default_grid()
    pts = breakout_entry_points(bars)
    wf = walk_forward(bars, pts, grid)
    print(f"突破代理口径 walk-forward：{len(bars)} 只，入场点 {len(pts)}，"
          f"{len(wf['folds'])} 折")
    for fold in wf["folds"]:
        base, cand = fold["results"][0], fold["results"][2]
        print(f"测试 {fold['test_range']} 基线 均{base['test'].get('mean_ret')}% "
              f"胜{base['test'].get('win_rate')}% n={base['test'].get('n')} | "
              f"候选 Δ{cand['test_diff']['mean']}% CI{cand['test_diff']['ci95']}")
    for row in wf["pooled"]:
        p = row["params"]
        print(f"合并测试 atr{p['atr_mult']} t1={p['t1_r']} t2={p['t2_r']} "
              f"trail{p['trail_pct']} 均{row['test'].get('mean_ret')}% "
              f"胜{row['test'].get('win_rate')}%"
              + (f" Δ{row['test_diff']['mean']}% CI{row['test_diff']['ci95']} "
                 f"胜折{row['win_folds']}/{row['total_folds']}"
                 if "test_diff" in row else ""))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(wf, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"报告已写 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())