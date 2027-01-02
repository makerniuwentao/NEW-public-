# -*- coding: utf-8 -*-
"""ASSAY lab 真实回测运行器（L4 地基，参数化退出回测）。

与 production 的关系：production/exit_plan.py 的参数（2×ATR、1.5R/2.5R、
移动保护线 4.5%/4.0%）是硬编码常量。为不污染 production，本模块在 lab
内复刻同一套退出逻辑并参数化（atr_mult/t1_r/t2_r/trail_pct），入场口径
与 production/backtest_exits.entries 一致（20 日新高突破+量≥1.5×5 日均量，
次日开盘买）。基线参数下应与 production ladder 策略口径接近；差异：
本模块额外模拟涨跌停无法成交（开盘封死涨停买不进、封死跌停卖不出顺延），
且不含 distribution 出货预警（那是 combined 策略的一部分）。

回测口径：同一批入场点对所有参数组成对比较；按入场日期排序，前 60%
训练段选参、后 40% 测试段验证（禁止在测试段调参）；出场信号收盘判断、
次日开盘成交（T+1）；扣双边成本（默认 0.30%）；到期 hold_cap 日收盘强平。

数据：lab/data/<code>.json 缓存（不复权日线；东财 fqt=0 或腾讯 fqkline
空复权参数，两源已交叉核对 OHLCV 一致）或注入 bars dict。抓取限速，
遇 403/429 或连续断连立即停，不绕过封禁。

局限（如实标注）：股票池为当前存量票（幸存者偏差）；不复权价格在除权日
有跳空；涨跌停模拟为开盘价近似（盘中打开涨跌停的情形未模拟）；
滑点只含在固定成本里；样本量小的时候结论置信区间会很宽。

用法：
  python3 lab/backtest_runner.py --fetch 40 --years 3     # 东财抓小样本到 lab/data
  python3 lab/backtest_runner.py --fetch-tencent 100      # 腾讯限速扩样到共 100 只
  python3 lab/backtest_runner.py                          # 用缓存跑默认参数网格
  python3 lab/backtest_runner.py --json lab/reports/bt.json
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import statistics as st
import sys
import time
import urllib.parse
import urllib.request
from pathlib import Path

LAB_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = LAB_DIR.parent
DATA_DIR = LAB_DIR / "data"
sys.path.insert(0, str(PROJECT_ROOT / "production"))

BASELINE = {"atr_mult": 2.0, "t1_r": 1.5, "t2_r": 2.5, "trail_pct": 4.5}
# 生产口径单一事实源（Composer审计S1/S2修复）：lab默认必须与production一致，
# tpsl分级止盈仅作显式标注的研究对照，不得映射为线上期望。
PROD_SPEC = {"exit_mode": "hold", "hold_days": 20, "entry_mode": "next_open",
             "adjust": "fqt=0", "cost_pct": 0.30}


def check_adjust_consistency(rules, prod_adjust="fqt=0"):
    """strategy_stats等历史统计复权口径与生产不一致时返回问题列表（不静默用）。"""
    adj = str((rules or {}).get("adjust") or "")
    import re as _re
    m = _re.search(r"fqt=(\d)", adj)  # 取首个声明口径，文内提及生产口径不算
    if m and f"fqt={m.group(1)}" == prod_adjust:
        return []
    return [f"复权口径不一致: 统计 adjust={adj!r} vs 生产 {prod_adjust}，"
            "历史期望不得直接与生产特征/推送混用，须以fqt=0重算或降级标注"]
EM_KLINE = "https://push2his.eastmoney.com/api/qt/stock/kline/get"
# 2026-12-16 实测 web.ifzq.gtimg.cn 全返 501，proxy.finance.qq.com 镜像可用
TX_KLINE = "https://proxy.finance.qq.com/ifzqgtimg/appstock/app/fqkline/get"


# ── 数据层 ──────────────────────────────────────────────────────────────
def _secid(code: str) -> str:
    return ("1." if code.startswith(("6", "9", "5")) else "0.") + code


def board_limit_pct(code: str, date: str = None, is_st: bool = False) -> float:
    """涨跌停幅度%。ST 5%（科创板 ST 仍 20%）；创业板 2020-08-24 前 10%。"""
    if code.startswith(("688", "689")):
        return 20.0
    if is_st:
        return 5.0
    if code.startswith(("300", "301")):
        return 10.0 if (date and str(date)[:10] < "2020-08-24") else 20.0
    if code.startswith(("4", "8")):
        return 30.0
    return 10.0


def fetch_eastmoney_bars(code: str, beg: str = "20230101", timeout: int = 10):
    """东财不复权日线。返回 bars list；限流/封禁抛 RuntimeError 让调用方停。"""
    params = {"secid": _secid(code), "fields1": "f1,f2,f3,f4,f5,f6",
              "fields2": "f51,f52,f53,f54,f55,f56,f57,f58,f59,f60,f61",
              "klt": "101", "fqt": "0", "beg": beg, "end": "20500101",
              "lmt": "1000000"}
    url = EM_KLINE + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise RuntimeError(f"接口限流/封禁 HTTP {e.code}，停止抓取") from e
        raise
    bars = []
    for line in (data.get("data") or {}).get("klines") or []:
        f = line.split(",")
        if len(f) < 11:
            continue
        try:
            bars.append({"date": f[0], "open": float(f[1]), "close": float(f[2]),
                         "high": float(f[3]), "low": float(f[4]),
                         "volume": float(f[5]), "amount": float(f[6]),
                         "turn": float(f[10]) if f[10] else 0.0})
        except ValueError:
            continue
    return bars


def sample_codes(n: int, seed: int = 7) -> list:
    """从 production 内置股票池确定性抽样（剔除 ST/PT），等距抽取保分散。"""
    pool_path = PROJECT_ROOT / "production" / "stock_pool.json"
    data = json.loads(pool_path.read_text(encoding="utf-8"))
    stocks = [s for s in data.get("stocks", [])
              if len(s) >= 3 and "ST" not in s[1].upper()
              and not s[1].upper().startswith("PT")]
    rnd = random.Random(seed)
    rnd.shuffle(stocks)
    return [(s[0], s[1]) for s in stocks[:n]]


def fetch_and_cache(n: int = 40, years: float = 3, seed: int = 7,
                    data_dir: Path = DATA_DIR, delay: float = 0.35) -> dict:
    """抓小样本真实日线落缓存，写 manifest 记录来源/区间/规模。"""
    from datetime import date, timedelta
    beg = (date.today() - timedelta(days=int(365 * years))).strftime("%Y%m%d")
    data_dir.mkdir(parents=True, exist_ok=True)
    got, failed = [], []
    for code, name in sample_codes(n, seed):
        try:
            bars = fetch_eastmoney_bars(code, beg=beg)
        except RuntimeError:
            raise
        except Exception as exc:  # noqa: BLE001
            failed.append({"code": code, "error": repr(exc)[:120]})
            continue
        if len(bars) < 120:
            failed.append({"code": code, "error": f"bars={len(bars)} 不足120"})
            continue
        (data_dir / f"{code}.json").write_text(json.dumps(
            {"code": code, "name": name, "source": "eastmoney_fqt0",
             "beg": beg, "bars": bars}, ensure_ascii=False), encoding="utf-8")
        got.append({"code": code, "name": name, "bars": len(bars),
                    "first": bars[0]["date"], "last": bars[-1]["date"]})
        time.sleep(delay)
    manifest = {"source": "东方财富 push2his 日线 fqt=0 不复权（公开接口）",
                "fetched_beg": beg, "seed": seed, "requested": n,
                "ok": len(got), "failed": failed, "stocks": got}
    (data_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def _tx_symbol(code: str) -> str:
    if code.startswith(("6", "9", "5")):
        return "sh" + code
    if code.startswith(("4", "8")):
        return "bj" + code
    return "sz" + code


def fetch_tencent_bars(code: str, beg: str = "2023-12-17", end: str = "",
                       count: int = 800, timeout: int = 15, adjust: str = ""):
    """腾讯公开日线（fqkline 空复权参数=不复权，adjust="qfq" 为前复权，量为手）。

    已与东财 fqt=0 缓存交叉核对 OHLCV 一致。限流/封禁抛 RuntimeError
    让调用方停；不重试硬刷。
    """
    from datetime import date
    sym = _tx_symbol(code)
    param = f"{sym},day,{beg},{end or date.today().isoformat()},{count},{adjust}"
    url = TX_KLINE + "?" + urllib.parse.urlencode({"param": param})
    req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", errors="replace"))
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            raise RuntimeError(f"接口限流/封禁 HTTP {e.code}，停止抓取") from e
        raise
    node = ((data.get("data") or {}).get(sym) or {})
    rows = (node.get("qfqday") if adjust == "qfq" else node.get("day")) or []  # S2: 空复权只取day，防前复权混入
    bars = []
    for f in rows:
        if len(f) < 6:
            continue
        try:
            bars.append({"date": f[0], "open": float(f[1]),
                         "close": float(f[2]), "high": float(f[3]),
                         "low": float(f[4]), "volume": float(f[5]),
                         "amount": 0.0, "turn": 0.0})
        except (TypeError, ValueError):
            continue
    return bars


def _write_manifest(data_dir: Path, extra: dict) -> dict:
    """按当前缓存全量重写 manifest（来源分布/区间/成功失败），合并 extra。"""
    stocks, by_source = [], {}
    for p in sorted(data_dir.glob("*.json")):
        if p.name == "manifest.json":
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        bars = d.get("bars") or []
        if not bars:
            continue
        src = d.get("source") or "unknown"
        by_source[src] = by_source.get(src, 0) + 1
        stocks.append({"code": d.get("code") or p.stem,
                       "name": d.get("name") or "", "source": src,
                       "bars": len(bars), "first": bars[0]["date"],
                       "last": bars[-1]["date"]})
    manifest = {"source": "不复权日线（东财 push2his fqt=0 + 腾讯 fqkline 空复权）",
                "by_source": by_source, "ok": len(stocks), "stocks": stocks}
    manifest.update(extra)
    (data_dir / "manifest.json").write_text(
        json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return manifest


def fetch_star_codes(timeout: int = 15) -> list:
    """新浪公开名单接口取科创板 688 代码（production 股票池不含 688）。

    单次请求；失败返回空列表（扩样照常进行，只是无科创板样本）。
    """
    out, seen = [], set()
    for page in range(1, 10):  # 接口每页上限约 100，分页取全
        params = {"page": str(page), "num": "100", "sort": "symbol",
                  "asc": "1", "node": "kcb", "symbol": "", "_s_r_a": "page"}
        url = ("https://vip.stock.finance.sina.com.cn/quotes_service/api/"
               "json_v2.php/Market_Center.getHQNodeData?"
               + urllib.parse.urlencode(params))
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0",
            "Referer": "https://vip.stock.finance.sina.com.cn/"})
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                rows = json.loads(r.read().decode("utf-8", errors="replace"))
        except Exception:  # noqa: BLE001
            break
        if not rows:
            break
        for row in rows:
            code, name = str(row.get("code") or ""), str(row.get("name") or "")
            if (code.startswith("688") and code not in seen
                    and "ST" not in name.upper()):
                seen.add(code)
                out.append((code, name))
        if len(rows) < 100:
            break
        time.sleep(1.0)
    return out


# 分层抽样目标权重（按代码前三位；688 含 689）
BOARD_WEIGHTS = {"002": 14, "600": 14, "300": 14, "603": 12, "301": 10,
                 "000": 10, "601": 8, "688": 10, "001": 3, "003": 2,
                 "605": 3}


def _board_key(code: str) -> str:
    return "688" if code.startswith(("688", "689")) else code[:3]


def stratified_candidates(target: int, cached: set, seed: int = 7,
                          star_codes: list | None = None) -> list:
    """按板块配额缺口排序的候选名单（确定性洗牌，跳过已缓存）。"""
    pool_path = PROJECT_ROOT / "production" / "stock_pool.json"
    data = json.loads(pool_path.read_text(encoding="utf-8"))
    stocks = [(s[0], s[1]) for s in data.get("stocks", [])
              if len(s) >= 3 and "ST" not in s[1].upper()
              and not s[1].upper().startswith("PT")]
    seen = {c for c, _n in stocks}
    for code, name in (star_codes if star_codes is not None
                       else fetch_star_codes()):
        if code not in seen:
            stocks.append((code, name))
            seen.add(code)
    groups: dict = {}
    for code, name in stocks:
        if code not in cached:
            groups.setdefault(_board_key(code), []).append((code, name))
    rnd = random.Random(seed + 1000)
    for g in groups.values():
        rnd.shuffle(g)
    cached_counts: dict = {}
    for code in cached:
        cached_counts[_board_key(code)] = cached_counts.get(_board_key(code), 0) + 1
    total_w = sum(BOARD_WEIGHTS.values())
    deficit = {k: BOARD_WEIGHTS[k] / total_w * target - cached_counts.get(k, 0)
               for k in BOARD_WEIGHTS}
    order = []
    while groups:
        # 每步取"剩余配额缺口"最大的板块下一只，保证板块均衡补齐
        key = max(groups, key=lambda k: deficit.get(k, -999))
        if deficit.get(key, -999) <= -50 and len(order) >= target:
            break
        order.append(groups[key].pop())
        deficit[key] = deficit.get(key, 0) - 1
        if not groups[key]:
            del groups[key]
        if len(order) >= max(target * 2, target + 200):
            break
    return order


def expand_cache_tencent(target: int = 100, years: float = 3, seed: int = 7,
                         data_dir: Path = DATA_DIR, delay: float = 1.2,
                         pool_n: int = 220, max_consec_fail: int = 5) -> dict:
    """限速扩样：确定性抽样池里跳过已缓存，逐只抓腾讯日线直到 target。

    每只间隔 delay 秒；单只失败等 3 秒重试 1 次；连续失败达到
    max_consec_fail 或遇 403/429 立即停（疑似限流，不硬刷）。
    """
    from datetime import date, timedelta
    beg = (date.today() - timedelta(days=int(365 * years))).isoformat()
    data_dir.mkdir(parents=True, exist_ok=True)
    cached = {p.stem for p in data_dir.glob("*.json")
              if p.name != "manifest.json"}
    attempted, got, failed, consec_fail, stopped = 0, [], [], 0, ""
    star = fetch_star_codes()
    candidates = stratified_candidates(target, cached, seed, star_codes=star)
    for code, name in candidates:
        if len(cached) + len(got) >= target:
            break
        if code in cached:
            continue
        attempted += 1
        bars, last_exc = None, None
        for attempt in (1, 2):
            try:
                bars = fetch_tencent_bars(code, beg=beg)
                break
            except RuntimeError as exc:
                stopped = str(exc)
                break
            except Exception as exc:  # noqa: BLE001
                last_exc = exc
                if attempt == 1:
                    time.sleep(3.0)
        if stopped:
            failed.append({"code": code, "error": stopped})
            break
        if not bars or len(bars) < 120:
            consec_fail += 1
            failed.append({"code": code,
                           "error": (repr(last_exc)[:120] if last_exc
                                     else f"bars={len(bars or [])} 不足120")})
            if consec_fail >= max_consec_fail:
                stopped = f"连续失败 {consec_fail} 只，疑似限流，停止抓取"
                break
        else:
            consec_fail = 0
            (data_dir / f"{code}.json").write_text(json.dumps(
                {"code": code, "name": name, "source": "tencent_raw",
                 "beg": beg, "bars": bars}, ensure_ascii=False),
                encoding="utf-8")
            got.append({"code": code, "name": name, "bars": len(bars),
                        "first": bars[0]["date"], "last": bars[-1]["date"]})
        time.sleep(delay)
    board_counts: dict = {}
    for p in data_dir.glob("*.json"):
        if p.name != "manifest.json":
            k = _board_key(p.stem)
            board_counts[k] = board_counts.get(k, 0) + 1
    return _write_manifest(data_dir, {
        "seed": seed, "target": target, "fetched_beg": beg,
        "expand_attempted": attempted, "expand_ok": len(got),
        "expand_failed": failed, "stopped_reason": stopped,
        "delay_sec": delay, "board_counts": board_counts,
        "star_pool_size": len(star),
        "sampling": "分层抽样（板块配额缺口排序，含新浪名单科创板688）"})


def load_cache(data_dir: Path = DATA_DIR) -> dict:
    """读 lab/data 缓存：<code>.json 或 <code>.csv。返回 {code: bars}。"""
    out = {}
    if not Path(data_dir).is_dir():
        return out
    for p in sorted(Path(data_dir).glob("*.json")):
        if p.name == "manifest.json":
            continue
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
            bars = d.get("bars") if isinstance(d, dict) else d
            if bars:
                out[p.stem] = bars
        except Exception:
            continue
    for p in sorted(Path(data_dir).glob("*.csv")):
        try:
            with p.open(encoding="utf-8-sig", newline="") as f:
                bars = [{k: (row[k] if k == "date" else float(row[k] or 0))
                         for k in ("date", "open", "high", "low", "close", "volume")}
                        for row in csv.DictReader(f)]
            if bars:
                out[p.stem] = bars
        except Exception:
            continue
    return out


# ── 参数化退出模拟（lab 内复刻 exit_plan 逻辑，不改 production）──────────
def _atr(bars, n=14):
    if len(bars) < n + 1:
        return None
    tr = []
    for i in range(-n, 0):
        h, l, pc = float(bars[i]["high"]), float(bars[i]["low"]), float(bars[i - 1]["close"])
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(tr) / len(tr)


def _ma(bars, n):
    if len(bars) < n:
        return None
    return sum(float(b["close"]) for b in bars[-n:]) / n


def entries(bars):
    """与 production/backtest_exits.entries 相同口径。"""
    out = []
    for i in range(25, len(bars) - 2):
        c = float(bars[i]["close"])
        hi = max(float(x["high"]) for x in bars[i - 20:i])
        v = float(bars[i].get("volume") or 0)
        v5 = sum(float(x.get("volume") or 0) for x in bars[i - 5:i]) / 5
        if c > hi and v5 > 0 and v >= 1.5 * v5:
            out.append(i)
    return out


def simulate_params(bars, i_sig, params, hold_cap=20, code=""):
    """单笔参数化退出模拟。返回 dict 或 None（买不进/数据无效）。

    信号日收盘判断、次日开盘成交；分档卖 1/3+1/3+余仓保护线；
    开盘封死涨停买不进（整笔跳过）；卖出日开盘封死跌停顺延到下一日。
    注意：分档止盈以当日最高价触及 t1/t2 为信号、次日开盘成交，
    不是盘中限价单成交，与 production 限价口径不可直接比。
    到期强平遇封死跌停则顺延至可交易日（最多+10日），仍封死标记
    illiquid_exit 并按末日收盘估值。
    """
    p = {**BASELINE, **(params or {})}
    i0 = i_sig + 1
    if i0 >= len(bars):
        return None
    entry = float(bars[i0]["open"])
    prev_close = float(bars[i_sig]["close"])
    if entry <= 0 or prev_close <= 0:
        return None
    lim = board_limit_pct(code, date=bars[i_sig].get("date")) / 100.0
    if entry / prev_close - 1 >= lim * 0.98:
        return None  # 开盘近涨停，视为买不进
    hist0 = bars[:i0]
    atr = _atr(hist0) or entry * 0.02
    initial = max(entry - p["atr_mult"] * atr, entry * 0.93)
    r = max(entry - initial, entry * 0.01)
    t1, t2 = entry + p["t1_r"] * r, entry + p["t2_r"] * r
    pos, got, stage_sold = 1.0, 0.0, set()
    sell_legs = 0
    illiquid_exit = False
    peak = entry
    min_close = entry
    last = min(i0 + hold_cap, len(bars) - 1)
    end_t = last
    pending = []  # (frac, 最早执行日 index) 卖出队列，跌停顺延

    def exec_pending(t):
        nonlocal pos, got, sell_legs
        still = []
        for frac, earliest in pending:
            if t < earliest or pos <= 1e-9:
                still.append((frac, earliest))
                continue
            op = float(bars[t]["open"])
            pc = float(bars[t - 1]["close"])
            if pc > 0 and op / pc - 1 <= -lim * 0.98:
                still.append((frac, t + 1))  # 封死跌停卖不出，顺延
                continue
            frac = min(frac, pos)
            got += frac * (op / entry - 1)
            pos -= frac
            sell_legs += 1
        pending[:] = still

    for t in range(i0, last + 1):
        exec_pending(t)
        if pos <= 1e-9:
            end_t = t
            break
        peak = max(peak, float(bars[t]["high"]))
        c = float(bars[t]["close"])
        min_close = min(min_close, c)
        if t == last:
            end_t = t
            break
        hist = bars[:t + 1]
        ma5 = _ma(hist, 5)
        stage = 2 if peak >= t2 else 1 if peak >= t1 else 0
        if stage == 0:
            trail = initial
        elif stage == 1:
            trail = max(entry * 1.004, peak - max(p["atr_mult"] * atr,
                                                  peak * p["trail_pct"] / 100))
        else:
            trail = max(entry + 0.5 * r,
                        peak - max(0.9 * p["atr_mult"] * atr,
                                   peak * p["trail_pct"] * 0.9 / 100))
        if stage >= 1 and ma5:
            trail = max(trail, ma5)
        if stage == 0 and c <= initial:
            pending.append((pos, t + 1))
        elif stage >= 1 and c <= trail:
            pending.append((pos, t + 1))
        else:
            if stage >= 1 and 1 not in stage_sold:
                stage_sold.add(1)
                pending.append((1 / 3, t + 1))
            if stage >= 2 and 2 not in stage_sold:
                stage_sold.add(2)
                pending.append((1 / 3, t + 1))
    if pos > 1e-9:
        # 到期强平：当日收盘封死跌停则顺延至可交易日开盘（最多+10日）
        pc = float(bars[last - 1]["close"]) if last > 0 else 0
        c_last = float(bars[last]["close"])
        if pc > 0 and c_last / pc - 1 <= -lim * 0.98:
            sold = False
            for t2 in range(last + 1, min(last + 11, len(bars))):
                op = float(bars[t2]["open"])
                pc2 = float(bars[t2 - 1]["close"])
                if pc2 > 0 and op / pc2 - 1 <= -lim * 0.98:
                    continue
                got += pos * (op / entry - 1)
                sell_legs += 1
                end_t, sold = t2, True
                break
            if not sold:
                illiquid_exit = True
                got += pos * (c_last / entry - 1)
                end_t = last
        else:
            got += pos * (c_last / entry - 1)
            sell_legs += 1
            end_t = last
        pos = 0.0
    room = peak / entry - 1
    return {"ret": got * 100, "hold": end_t - i0 + 1,
            "cap": (got / room) if room >= 0.03 else None,
            "date": bars[i0]["date"], "entry": entry, "peak": peak,
            "sell_legs": sell_legs, "illiquid_exit": illiquid_exit,
            "max_dd": (min_close / entry - 1) * 100}


def simulate_hold(bars, i_sig, hold_days=20, code=""):
    """生产默认口径：次日开盘买、持满hold_days收盘卖（EXIT_MODE=hold）。
    开盘近涨停买不进；到期收盘封死跌停顺延至可交易日开盘（最多+10日）。"""
    i0 = i_sig + 1
    if i0 >= len(bars):
        return None
    entry, prev_close = float(bars[i0]["open"]), float(bars[i_sig]["close"])
    if entry <= 0 or prev_close <= 0:
        return None
    lim = board_limit_pct(code, date=bars[i_sig].get("date")) / 100.0
    if entry / prev_close - 1 >= lim * 0.98:
        return None
    last = min(i0 + hold_days - 1, len(bars) - 1)
    peak = max(float(b["high"]) for b in bars[i0:last + 1])
    min_close = min(float(b["close"]) for b in bars[i0:last + 1])
    pc = float(bars[last - 1]["close"]) if last > 0 else 0
    c_last = float(bars[last]["close"])
    end_t, illiquid, exit_px = last, False, c_last
    if pc > 0 and c_last / pc - 1 <= -lim * 0.98:
        for t in range(last + 1, min(last + 11, len(bars))):
            op, pc2 = float(bars[t]["open"]), float(bars[t - 1]["close"])
            if pc2 > 0 and op / pc2 - 1 <= -lim * 0.98:
                continue
            end_t, exit_px = t, op
            break
        else:
            illiquid = True
    ret = (exit_px / entry - 1) * 100
    room = peak / entry - 1
    return {"ret": ret, "hold": end_t - i0 + 1,
            "cap": ((ret / 100) / room) if room >= 0.03 else None,
            "date": bars[i0]["date"], "exit_date": bars[end_t]["date"],
            "entry": entry, "peak": peak, "sell_legs": 1,
            "illiquid_exit": illiquid,
            "max_dd": (min_close / entry - 1) * 100, "exit_mode": "hold"}


def simulate_exit(bars, i_sig, params=None, hold_cap=20, code="",
                  exit_mode="hold"):
    """统一退出入口。hold=生产默认；tpsl=研究对照（结果不可映射线上）。"""
    if exit_mode == "hold":
        return simulate_hold(bars, i_sig, hold_days=hold_cap, code=code)
    if exit_mode == "tpsl":
        r = simulate_params(bars, i_sig, params, hold_cap=hold_cap, code=code)
        if r:
            r["exit_mode"] = "tpsl"
        return r
    raise ValueError(f"未知 exit_mode={exit_mode!r}")


def boot_ci(diffs, n=1000, seed=1, groups=None, alpha=0.05):
    """均值 bootstrap CI。groups 给出时按组（股票）cluster 重采样，
    缓解同股多笔入场相关导致的 CI 偏窄；alpha 供多重比较校正。"""
    if len(diffs) < 20:
        return None
    rnd = random.Random(seed)
    if groups and len(groups) == len(diffs):
        by_g = {}
        for d, g in zip(diffs, groups):
            by_g.setdefault(g, []).append(d)
        glist = list(by_g.values())
        if len(glist) >= 10:
            ms = []
            for _ in range(n):
                sample = [d for g in rnd.choices(glist, k=len(glist))
                          for d in g]
                ms.append(st.mean(sample))
            ms.sort()
            lo = min(n - 1, max(0, int(n * alpha / 2)))
            hi = min(n - 1, max(0, int(n * (1 - alpha / 2))))
            return [round(ms[lo], 3), round(ms[hi], 3)]
    ms = sorted(st.mean(rnd.choices(diffs, k=len(diffs))) for _ in range(n))
    lo = min(n - 1, max(0, int(n * alpha / 2)))
    hi = min(n - 1, max(0, int(n * (1 - alpha / 2))))
    return [round(ms[lo], 3), round(ms[hi], 3)]


def _metrics(rets, holds, caps, dds=None):
    if not rets:
        return {"n": 0}
    win = [x for x in rets if x > 0]
    return {"n": len(rets), "mean_ret": round(st.mean(rets), 3),
            "median_ret": round(st.median(rets), 3),
            "win_rate": round(100 * len(win) / len(rets), 1),
            "worst_ret": round(min(rets), 2),
            "avg_max_dd_pct": round(st.mean(dds), 2) if dds else None,
            "worst_max_dd_pct": round(min(dds), 2) if dds else None,
            "avg_hold": round(st.mean(holds), 1) if holds else None,
            "avg_cap": round(st.mean(caps), 3) if caps else None}


def evaluate_params(bars_by_code: dict, param_sets: list, cost: float = 0.30,
                    train_frac: float = 0.6, hold_cap: int = 20,
                    extra_sell_leg_cost: float = 0.0,
                    exit_mode: str = "hold", embargo_days: int = 28) -> dict:
    """成对比较：同一批入场点跑所有参数组，训练段/测试段分离。

    cost 为双边打包口径（佣金+印花+过户+滑点，未拆分项、未含最低
    佣金，小单失真）；分档多腿卖出的最低佣金增量用 extra_sell_leg_cost
    按额外腿数计（默认0）。train/test 按日期阈值切分，同日不跨段。
    非基线组 CI 做 Bonferroni 校正并按股票 cluster bootstrap。
    """
    entry_points = []
    for code, bars in sorted((bars_by_code or {}).items()):
        if len(bars) < 60:
            continue
        for i in entries(bars):
            entry_points.append((code, i, bars[i + 1]["date"]))
    entry_points.sort(key=lambda x: x[2])
    cut = int(len(entry_points) * train_frac)
    if 0 < cut < len(entry_points):
        cut_date = entry_points[cut][2]
        train_pts = [p for p in entry_points if p[2] < cut_date]
        test_pts = [p for p in entry_points if p[2] >= cut_date]
        if not train_pts or not test_pts:
            train_pts, test_pts = entry_points[:cut], entry_points[cut:]
    else:
        train_pts, test_pts = entry_points[:cut], entry_points[cut:]
    # purge/embargo（审计H1）：训练入场若持有期跨入测试段则剔除；
    # 测试段起始 embargo_days 日历日内入场剔除，防持有期相关泄漏。
    purged_n = embargo_n = 0
    if train_pts and test_pts:
        from datetime import date as _d, timedelta as _td
        cut_d = _d.fromisoformat(test_pts[0][2])
        kept_train = []
        for code, i, d in train_pts:
            bars = bars_by_code[code]
            exit_i = min(i + 1 + hold_cap, len(bars) - 1)
            if bars[exit_i]["date"] >= test_pts[0][2]:
                purged_n += 1
            else:
                kept_train.append((code, i, d))
        train_pts = kept_train
        emb_end = (cut_d + _td(days=embargo_days)).isoformat()
        kept_test = [pt for pt in test_pts if pt[2] >= emb_end]
        embargo_n = len(test_pts) - len(kept_test)
        test_pts = kept_test
    segments = {"train": train_pts, "test": test_pts}
    results = []
    per_param_trades = []
    for params in param_sets:
        trades = {"train": {}, "test": {}}
        for seg, pts in segments.items():
            for code, i, _d in pts:
                res = simulate_exit(bars_by_code[code], i, params,
                                    hold_cap=hold_cap, code=code,
                                    exit_mode=exit_mode)
                if res:
                    trades[seg][f"{code}@{i}"] = res
        per_param_trades.append(trades)
    base_test = per_param_trades[0]["test"] if per_param_trades else {}
    for idx, params in enumerate(param_sets):
        row = {"params": {**BASELINE, **params}}
        for seg in ("train", "test"):
            tr = per_param_trades[idx][seg]
            rets = [t["ret"] - cost - extra_sell_leg_cost
                    * max(0, t.get("sell_legs", 1) - 1)
                    for t in tr.values()]
            row[seg] = _metrics(rets, [t["hold"] for t in tr.values()],
                                [t["cap"] for t in tr.values() if t["cap"] is not None],
                                [t["max_dd"] for t in tr.values()])
        pairs = [(t["ret"] - base_test[k]["ret"], k.split("@")[0])
                 for k, t in per_param_trades[idx]["test"].items()
                 if k in base_test]
        diffs = [d for d, _g in pairs]
        n_cmp = max(1, len(param_sets) - 1)
        alpha = 0.05 / n_cmp if idx > 0 else 0.05
        row["test_diff_vs_baseline"] = {
            "mean": round(st.mean(diffs), 3) if diffs else None,
            "ci95": boot_ci(diffs, groups=[g for _d, g in pairs],
                            alpha=alpha),
            "ci_alpha_bonferroni": round(alpha, 5),
            "paired_n": len(diffs)}
        # 失败案例摘要：测试段最差 5 笔（供 LLM/人工复盘）
        worst = sorted(per_param_trades[idx]["test"].items(),
                       key=lambda kv: kv[1]["ret"])[:5]
        row["test_worst_cases"] = [
            {"id": k, "date": t["date"], "ret": round(t["ret"] - cost, 2),
             "hold": t["hold"]} for k, t in worst]
        results.append(row)
    dates = [d for _c, _i, d in entry_points]
    return {"cost_pct": cost, "hold_cap": hold_cap, "exit_mode": exit_mode,
            "adjust": PROD_SPEC["adjust"], "purged_n": purged_n,
            "embargo_n": embargo_n, "embargo_days": embargo_days,
            "prod_mappable": exit_mode == "hold",
            "stocks": len(bars_by_code or {}),
            "entry_points": len(entry_points),
            "train_n": len(segments["train"]) + purged_n, "test_n": len(segments["test"]) + embargo_n,
            "train_used_n": len(segments["train"]), "test_used_n": len(segments["test"]),
            "date_range": [dates[0], dates[-1]] if dates else [],
            "results": results}


def default_grid() -> list:
    grid = [dict(BASELINE)]
    for atr_mult in (1.5, 2.5):
        grid.append({**BASELINE, "atr_mult": atr_mult})
    for t1_r, t2_r in ((1.0, 2.0), (2.0, 3.0)):
        grid.append({**BASELINE, "t1_r": t1_r, "t2_r": t2_r})
    for trail in (3.5, 5.5):
        grid.append({**BASELINE, "trail_pct": trail})
    return grid


def format_report(rep: dict) -> str:
    lines = [f"真实回测（成对比较）：{rep['stocks']} 只股票，入场点 "
             f"{rep['entry_points']}（训练 {rep['train_n']} / 测试 {rep['test_n']}），"
             f"区间 {rep['date_range'] or '无'}，双边成本 {rep['cost_pct']}%"]
    for row in rep["results"]:
        p, te, tr = row["params"], row["test"], row["train"]
        d = row["test_diff_vs_baseline"]
        lines.append(
            f"atr{p['atr_mult']} t1={p['t1_r']}R t2={p['t2_r']}R trail{p['trail_pct']}% | "
            f"训练 均{tr.get('mean_ret')}% 胜{tr.get('win_rate')}% n={tr.get('n')} | "
            f"测试 均{te.get('mean_ret')}% 胜{te.get('win_rate')}% "
            f"均回撤{te.get('avg_max_dd_pct')}% 持{te.get('avg_hold')}天 n={te.get('n')} | "
            f"较基线Δ{d['mean']}% CI{d['ci95']}")
    lines.append("读法：只看测试段；Δ 的 95% 区间跨 0 即不能断言优于基线。")
    return "\n".join(lines)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="ASSAY lab 真实回测")
    ap.add_argument("--fetch", type=int, default=0, help="抓取 N 只真实日线到 lab/data")
    ap.add_argument("--fetch-tencent", type=int, default=0,
                    help="腾讯限速扩样：缓存总量目标 N 只")
    ap.add_argument("--delay", type=float, default=1.2, help="抓取间隔秒")
    ap.add_argument("--years", type=float, default=3)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--data-dir", default=str(DATA_DIR))
    ap.add_argument("--cost", type=float, default=0.30)
    ap.add_argument("--json", default="", help="报告 JSON 输出路径")
    ap.add_argument("--tpsl", action="store_true", help="研究对照分级止盈(非生产口径)")
    args = ap.parse_args(argv)
    data_dir = Path(args.data_dir)
    if args.fetch:
        manifest = fetch_and_cache(args.fetch, args.years, args.seed, data_dir)
        print(f"抓取完成：成功 {manifest['ok']}/{args.fetch}，"
              f"失败 {len(manifest['failed'])}，缓存 {data_dir}")
    if args.fetch_tencent:
        manifest = expand_cache_tencent(args.fetch_tencent, args.years,
                                        args.seed, data_dir, delay=args.delay)
        print(f"扩样完成：缓存共 {manifest['ok']} 只（来源 {manifest['by_source']}），"
              f"本次尝试 {manifest['expand_attempted']} 成功 {manifest['expand_ok']} "
              f"失败 {len(manifest['expand_failed'])}"
              + (f"，停止原因：{manifest['stopped_reason']}"
                 if manifest["stopped_reason"] else ""))
    bars_by_code = load_cache(data_dir)
    if not bars_by_code:
        print("错误：lab/data 无缓存日线。先跑 --fetch 40 抓小样本，"
              "或把 <code>.json/<code>.csv 放进 lab/data。")
        return 2
    rep = evaluate_params(bars_by_code,
                          default_grid() if args.tpsl else [dict(BASELINE)],
                          cost=args.cost,
                          exit_mode="tpsl" if args.tpsl else "hold")
    print(format_report(rep))
    if args.json:
        out = Path(args.json)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps(rep, ensure_ascii=False, indent=2),
                       encoding="utf-8")
        print(f"报告已写 {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())