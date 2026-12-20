#!/usr/bin/env python3
"""因子库骨架（lab only，零第三方依赖）。

登记文献因子（来源/证据强度/适用周期/与 Cin 2.6 天持有匹配度），
并对缓存日线可算因子做截面 IC 与五分层收益评估。

口径：因子在 t 日收盘后可知；前向收益 = t+1 开盘买入、t+1+horizon
收盘卖出（T+1 可执行口径，horizon 默认 2，对应约 2.6 天持有）。
IC 为逐日截面 Spearman 秩相关的时间序列均值；分层为逐日五分位
等权组合前向收益均值。未扣费用、未做涨跌停不可成交修正，
结论仅作假设筛选，进 production 须走双门禁+影子组合。
"""
from __future__ import annotations

import json
import logging
import math
from dataclasses import dataclass, field
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
DATA_DIR = LAB_DIR / "data"


@dataclass
class Factor:
    name: str
    cn: str
    source: str            # 文献/机制来源
    evidence: str          # 强/中/弱/已衰减
    horizon: str           # 适用周期
    match_2p6d: str        # 与 Cin 平均持有 2.6 天的匹配度 高/中/低
    computable: bool       # 当前缓存日线可算
    direction: int = 1     # 预期 IC 符号（+1 高因子值→高收益）
    note: str = ""


REGISTRY: list[Factor] = [
    Factor("mom20", "20日动量", "Jegadeesh&Titman1993; A股月频动量弱、周频反转占优", "中", "周-月", "低", True, 1,
           "A股短周期动量常翻转为反转，须本地验证符号"),
    Factor("rev5", "5日反转", "DeBondt&Thaler1985; A股短期反转证据较强", "中-强", "3-10日", "高", True, -1,
           "近5日涨幅高→后续弱，与过热过滤同源"),
    Factor("gain1", "信号日涨幅(过热)", "本系统验证: 突破代理Δ+0.325pp, 对齐口径Δ+0.132pp CI跨零", "中(本地)", "1-3日", "高", True, -1,
           "已降级假设, 影子组合裁决中"),
    Factor("vol20", "20日波动率", "低波动异象 Ang et al.2006; A股彩票偏好", "中", "周-月", "中", True, -1),
    Factor("vol_ratio", "量比(5日/20日)", "量能确认类回测博客为主, 学术证据弱", "弱", "1-5日", "高", True, 1,
           "仅作假设, 不得单独作入场依据"),
    Factor("overnight_gap", "隔夜跳空", "朱红兵&张兵2022: A股隔夜为成本项", "强", "1日", "高", True, -1,
           "高开追入次日承压; t日跳空为已知量"),
    Factor("limit_prox", "距涨停距离", "Chen et al.2017 NBER: 涨停次日反转", "中-强", "1-5日", "高", True, -1,
           "越接近涨停后续越弱(方向取负)"),
    Factor("ma60_dev", "距MA60偏离", "趋势过滤 Moskowitz et al.2012 外推", "中(外推)", "周-月", "中", True, 1),
    Factor("amihud", "非流动性(Amihud代理)", "Amihud2002; 换手/流动性溢价", "中", "周-月", "低", True, 1,
           "缓存无成交额时以 |ret|/volume 代理, 量纲粗糙"),
    Factor("limit_up_premium", "涨停次日溢价", "Chen et al.2019: T收→T+1开+2.44%, 开盘后-0.30%", "强", "1日", "中", False, -1,
           "溢价在开盘前, 追入者拿不到; 用作避坑过滤"),
    Factor("dragon_tiger", "龙虎榜机构席位", "披露吸引跟随盘后反转, 席位神话无证据", "中", "1-5日", "中", False, -1,
           "需事件库, 扶摇端点未核验"),
    Factor("margin_heat", "融资余额变化", "融资放大崩盘风险; 2.6日收益效应≈0.14%不够费", "中-强(风险侧)", "周", "中", False, -1,
           "风险过滤用, 非收益因子; 数据待接"),
    Factor("northbound", "北向资金", "2017-19有效, 2018穿透监管后衰减, 2024日频取消", "已衰减", "周-季", "低", False, 1,
           "先验近零, 排队末位"),
    Factor("auction_gap", "竞价高开", "隔夜预测午后仅2.9bp/1%, 极端高开反转", "中", "1日", "高", False, -1,
           "免费数据先行, 竞价量比付费≈¥500/年待决策"),
    Factor("unlock_pressure", "限售解禁压力", "解禁供给冲击文献; 东财数据中心零key可接", "中", "周-月", "低", False, -1,
           "新资源队列第一位"),
]

BY_NAME = {f.name: f for f in REGISTRY}


# ---------- 因子计算（单股 bars -> {date: value}） ----------
def _rets(bars):
    return [None] + [bars[i]["close"] / bars[i - 1]["close"] - 1
                     if bars[i - 1]["close"] else None
                     for i in range(1, len(bars))]


def compute_series(name: str, bars: list[dict]) -> dict[str, float]:
    """返回 {date: factor_value}，只含可算日期。bars 按日期升序。"""
    closes = [b["close"] for b in bars]
    vols = [b.get("volume") or 0 for b in bars]
    rets = _rets(bars)
    out: dict[str, float] = {}
    for i, b in enumerate(bars):
        v = None
        if name == "mom20" and i >= 20 and closes[i - 20]:
            v = closes[i] / closes[i - 20] - 1
        elif name == "rev5" and i >= 5 and closes[i - 5]:
            v = closes[i] / closes[i - 5] - 1
        elif name == "gain1" and rets[i] is not None:
            v = rets[i]
        elif name == "vol20" and i >= 20:
            window = [r for r in rets[i - 19:i + 1] if r is not None]
            if len(window) >= 15:
                m = sum(window) / len(window)
                v = math.sqrt(sum((r - m) ** 2 for r in window) / len(window))
        elif name == "vol_ratio" and i >= 20:
            base = sum(vols[i - 19:i + 1]) / 20
            if base > 0:
                v = (sum(vols[i - 4:i + 1]) / 5) / base
        elif name == "overnight_gap" and i >= 1 and closes[i - 1]:
            v = b["open"] / closes[i - 1] - 1
        elif name == "limit_prox" and rets[i] is not None:
            v = rets[i]  # 以当日涨幅代理距涨停(主板10%/创业板20%未分板, 粗糙)
        elif name == "ma60_dev" and i >= 59:
            ma = sum(closes[i - 59:i + 1]) / 60
            if ma:
                v = closes[i] / ma - 1
        elif name == "amihud" and i >= 20:
            vals = [abs(rets[j]) / vols[j] for j in range(i - 19, i + 1)
                    if rets[j] is not None and vols[j] > 0]
            if len(vals) >= 15:
                v = sum(vals) / len(vals) * 1e8
        if v is not None and math.isfinite(v):
            out[b["date"]] = v
    return out


def load_cache(data_dir: Path = DATA_DIR, limit: int | None = None) -> dict[str, list[dict]]:
    if limit is not None and (isinstance(limit, bool) or not isinstance(limit, int) or limit < 0):
        raise ValueError("limit must be int >= 0 or None")
    if limit == 0:
        return {}
    cache = {}
    for p in sorted(Path(data_dir).glob("*.json")):
        if p.name == "manifest.json":
            continue
        try:
            d = json.loads(p.read_text())
        except Exception as e:  # 损坏文件显式告警，不静默缩小股票池
            logging.warning("load_cache skip %s: %s", p, e)
            continue
        bars = d.get("bars") if isinstance(d, dict) else None
        if bars:
            cache[d.get("code", p.stem)] = bars
        if limit is not None and len(cache) >= limit:
            break
    return cache


# ---------- IC / 分层评估 ----------
def _rank(vals: list[float]) -> list[float]:
    order = sorted(range(len(vals)), key=lambda i: vals[i])
    ranks = [0.0] * len(vals)
    i = 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and vals[order[j + 1]] == vals[order[i]]:
            j += 1
        avg = (i + j) / 2 + 1
        for k in range(i, j + 1):
            ranks[order[k]] = avg
        i = j + 1
    return ranks


def _corr(xs, ys):
    n = len(xs)
    if n < 3:
        return None
    mx, my = sum(xs) / n, sum(ys) / n
    sx = math.sqrt(sum((x - mx) ** 2 for x in xs))
    sy = math.sqrt(sum((y - my) ** 2 for y in ys))
    if sx == 0 or sy == 0:
        return None
    return sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / (sx * sy)


def evaluate(name: str, cache: dict[str, list[dict]], horizon: int = 2,
             min_cross: int = 30) -> dict:
    """截面 IC 时间序列 + 五分层前向收益。返回汇总 dict。

    ic_ir 经 Newey-West/HAC 调整（lag=horizon），修正重叠前向窗口
    造成的 IC 自相关高估；ic_ir_raw 为未调整值对照。"""
    if isinstance(horizon, bool) or not isinstance(horizon, int) or horizon < 0:
        raise ValueError("horizon must be int >= 0")
    # 每股: 因子序列 + 前向收益序列
    per_date: dict[str, list[tuple[float, float]]] = {}
    for code, bars in cache.items():
        fvals = compute_series(name, bars)
        if not fvals:
            continue
        idx = {b["date"]: i for i, b in enumerate(bars)}
        for date, fv in fvals.items():
            i = idx[date]
            j = i + 1 + horizon
            if i + 1 >= len(bars) or j >= len(bars):
                continue
            entry = bars[i + 1]["open"]
            if not entry:
                continue
            fwd = bars[j]["close"] / entry - 1
            per_date.setdefault(date, []).append((fv, fwd))

    ics, layers = [], [[] for _ in range(5)]
    dates_used = []
    for date in sorted(per_date):
        pairs = per_date[date]
        if len(pairs) < min_cross:
            continue
        xs = [p[0] for p in pairs]
        ys = [p[1] for p in pairs]
        ic = _corr(_rank(xs), _rank(ys))
        if ic is None:
            continue
        ics.append(ic)
        dates_used.append(date)
        ranked = sorted(pairs, key=lambda p: p[0])
        n = len(ranked)
        for q in range(5):
            seg = ranked[q * n // 5:(q + 1) * n // 5]
            if seg:
                layers[q].append(sum(s[1] for s in seg) / len(seg))

    if not ics:
        return {"factor": name, "error": "insufficient_cross_section"}
    mean_ic = sum(ics) / len(ics)
    sd_ic = math.sqrt(sum((x - mean_ic) ** 2 for x in ics) / max(len(ics) - 1, 1))
    # Newey-West 长程方差（Bartlett 核，lag=horizon 覆盖重叠窗口）
    dev = [x - mean_ic for x in ics]
    lrv = sum(d * d for d in dev) / len(dev)
    for lag in range(1, horizon + 1):
        if lag >= len(dev):
            break
        cov = sum(dev[t] * dev[t - lag] for t in range(lag, len(dev))) / len(dev)
        lrv += 2 * (1 - lag / (horizon + 1)) * cov
    sd_hac = math.sqrt(lrv) if lrv > 0 else None
    layer_means = [sum(l) / len(l) if l else None for l in layers]
    return {
        "factor": name,
        "horizon_days": horizon,
        "n_dates": len(ics),
        "date_range": [dates_used[0], dates_used[-1]],
        "mean_ic": round(mean_ic, 4),
        "ic_ir": round(mean_ic / sd_hac, 3) if sd_hac else None,
        "ic_ir_raw": round(mean_ic / sd_ic, 3) if sd_ic else None,
        "ic_hac_lag": horizon,
        "ic_positive_ratio": round(sum(1 for x in ics if x > 0) / len(ics), 3),
        "layer_fwd_ret_pct": [round(x * 100, 3) if x is not None else None
                              for x in layer_means],
        "long_short_pct": round((layer_means[4] - layer_means[0]) * 100, 3)
        if layer_means[0] is not None and layer_means[4] is not None else None,
        "expected_direction": BY_NAME[name].direction if name in BY_NAME else None,
        "caveat": "未扣费用/未修正涨跌停不可成交; 幸存者偏差池; ic_ir已HAC调整; 仅假设筛选",
    }


if __name__ == "__main__":
    import sys
    cache = load_cache()
    print(f"cache stocks: {len(cache)}")
    names = sys.argv[1:] or [f.name for f in REGISTRY if f.computable]
    for n in names:
        print(json.dumps(evaluate(n, cache), ensure_ascii=False))