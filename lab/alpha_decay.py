#!/usr/bin/env python3
"""Alpha 半衰期监测骨架（lab only，零第三方依赖）。

输入：某假设/因子的效应时间序列 [(date, effect), ...]，effect 可为
滚动窗口 Δ(pp)、IC、或分层多空收益。输出：滚动均值曲线、指数衰减
拟合的半衰期估计、状态标记（alive / decaying / downgraded）。

降级规则（可调）：最近窗口效应均值 < 峰值窗口均值 * downgrade_ratio
（默认 0.5）或最近窗口均值 <= 0 且样本足够 → downgraded。
半衰期：对正效应段做 log(effect) 对时间的最小二乘，斜率<0 时
half_life = ln2/|slope|（单位=序列步长，调用方注明是日/折/月）。
效应非正或斜率>=0 时半衰期为 None 并注明原因，不硬凑数字。
"""
from __future__ import annotations

import math


def rolling_mean(series: list[tuple[str, float]], window: int) -> list[tuple[str, float]]:
    """仅完整窗口点（前 window-1 点样本不足，不进 peak/半衰期）。"""
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be int >= 1")
    vals = [v for _, v in series]
    return [(series[i][0], sum(vals[i - window + 1:i + 1]) / window)
            for i in range(window - 1, len(series))]


def estimate_half_life(series: list[tuple[str, float]]) -> dict:
    """对正效应点做 log 线性拟合。返回 half_life_steps 或 None+原因。"""
    if any(not isinstance(v, (int, float)) or isinstance(v, bool)
           or not math.isfinite(v) for _, v in series):
        return {"half_life_steps": None, "reason": "non_finite_input"}
    # 取最长连续正段，避免跨符号反转拟合
    best, cur = [], []
    for i, (_, v) in enumerate(series):
        cur = cur + [(i, math.log(v))] if v > 0 else []
        if len(cur) > len(best):
            best = cur
    pts = best
    if len(pts) < 4:
        return {"half_life_steps": None, "reason": "positive_points<4"}
    n = len(pts)
    mx = sum(p[0] for p in pts) / n
    my = sum(p[1] for p in pts) / n
    sxx = sum((p[0] - mx) ** 2 for p in pts)
    if sxx == 0:
        return {"half_life_steps": None, "reason": "degenerate_time"}
    slope = sum((p[0] - mx) * (p[1] - my) for p in pts) / sxx
    if slope >= 0:
        return {"half_life_steps": None, "reason": "no_decay_slope>=0",
                "slope_per_step": round(slope, 8)}
    return {"half_life_steps": round(math.log(2) / abs(slope), 2),
            "slope_per_step": round(slope, 8), "n_positive": n}


def monitor(name: str, series: list[tuple[str, float]], window: int = 3,
            downgrade_ratio: float = 0.5, step_unit: str = "折") -> dict:
    """效应衰减监测。series 按时间升序。"""
    if isinstance(window, bool) or not isinstance(window, int) or window < 1:
        raise ValueError("window must be int >= 1")
    if not (0 < downgrade_ratio < 0.8):
        raise ValueError("downgrade_ratio must be in (0, 0.8) to keep decaying state reachable")
    if any(not isinstance(v, (int, float)) or isinstance(v, bool)
           or not math.isfinite(v) for _, v in series):
        return {"name": name, "status": "insufficient_data",
                "n_points": len(series), "reason": "non_finite_input"}
    if len(series) < window + 1:
        return {"name": name, "status": "insufficient_data",
                "n_points": len(series)}
    curve = rolling_mean(series, window)
    peak = max(v for _, v in curve)
    recent = curve[-1][1]
    hl = estimate_half_life(curve)
    if recent <= 0:
        status = "downgraded"
    elif peak > 0 and recent < peak * downgrade_ratio:
        status = "downgraded"
    elif peak > 0 and recent < peak * 0.8:
        status = "decaying"
    else:
        status = "alive"
    return {
        "name": name,
        "status": status,
        "window": window,
        "step_unit": step_unit,
        "peak_rolling_effect": round(peak, 4),
        "recent_rolling_effect": round(recent, 4),
        "recent_vs_peak": round(recent / peak, 3) if peak > 0 else None,
        "half_life": hl,
        "curve": [(d, round(v, 4)) for d, v in curve],
        "action": ("自动标记降级: 移出候选池, 仅影子组合继续观察"
                   if status == "downgraded" else
                   "效应衰减中: 提高复验频率, 不扩仓" if status == "decaying"
                   else "效应维持: 正常复验节奏"),
    }


if __name__ == "__main__":
    # 示例: 过热过滤 8 折 Δ(pp)（entry_filter_eval 实测折值）
    folds = [0.642, 0.052, 0.303, 0.815, 0.321, -1.165, 0.589, 0.007]
    series = [(f"fold{i+1}", v) for i, v in enumerate(folds)]
    import json
    print(json.dumps(monitor("overheat_filter", series), ensure_ascii=False, indent=1))