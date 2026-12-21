#!/usr/bin/env python3
"""强化学习式 BUG 自查修复循环 (NEW 系统).

不是口号式"RL": 这是一个上下文老虎机 / 表格 Q-learning 巡检器。
  状态 state   : 系统变更上下文 (site_changed / data_changed / code_changed / idle)
                 由关键文件 mtime 指纹与上轮对比得出。
  动作 action  : 从探针池选一个探针执行 (epsilon-greedy, epsilon 随轮次衰减)。
  奖励 reward  : 发现真 BUG 按严重度 +1/+3/+8; 自动修复且复检通过 +5;
                 修复失败/回滚 -5; 无发现 -0.1 (探索成本, 逼策略学哪类探针
                 在哪种上下文下产出最高)。
  更新         : Q(s,a) += alpha * (r - Q(s,a)), alpha=0.3。
  兜底         : 每 FULL_EVERY 轮强制全量扫描一遍, 防策略收敛后漏掉低频坑;
                 critical 探针每轮必跑。

探针覆盖历次真实坑类: 板块表重复/别名(ⅡⅢ)、领涨股同名误读、数据过期、
日期误标、旧文案残留、计数不一致、副本分叉、JSON 损坏、None% 渲染、
表格横滚溢出、JS 语法、Python 编译、区间不变量、假设 ID 重复、密钥泄漏扫描、
单测回归、构建产物落后于源码。

自动修复只走白名单 patcher (数据去重 / 副本同步 / 本地重建), 修复前备份,
修复后复检同一探针, 不通过自动回滚。代码类 BUG 只报告不盲改。

用法:
  python3 lab/bug_rl.py scan [--full] [--fix]   # 一轮 episode
  python3 lab/bug_rl.py loop --episodes 20 --interval 0 [--fix]
  python3 lab/bug_rl.py daemon --interval 1800 [--fix]   # 持续巡检
  python3 lab/bug_rl.py status                    # Q 表 / 命中率 / 最近发现
退出码: 0=无 critical/high 未修复发现; 2=有 (可作同步门禁)。
"""
from __future__ import annotations
import argparse, hashlib, json, os, py_compile, random, re, shutil, subprocess, sys, time
from datetime import datetime, timezone, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent          # NEW/
LAB = ROOT / "lab"; SITE = LAB / "public_site"; WWW = SITE / "www"
STATE_F = LAB / "reports" / "bug_rl_state.json"
LEDGER_F = LAB / "reports" / "bug_rl_ledger.jsonl"
BACKUP_D = LAB / "reports" / "bug_rl_backups"
CST = timezone(timedelta(hours=8))
ALPHA, EPS0, EPS_MIN, FULL_EVERY = 0.3, 0.35, 0.05, 6
SEV_W = {"critical": 8, "high": 3, "medium": 1, "low": 0.3}

def now(): return datetime.now(CST)
def load_json(p, default=None):
    try: return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception: return default
def finding(sev, msg, fix=None): return {"severity": sev, "msg": msg, "fix": fix}

# ---------------- 探针 ----------------
def _rows(d, *path):
    cur = d
    for k in path:
        if not isinstance(cur, dict): return []
        cur = cur.get(k, [])
    return cur if isinstance(cur, list) else []

def probe_market_dupes():
    out = []
    for p in [LAB/"reports/panel_market.json", SITE/"panel_market.json"]:
        d = load_json(p)
        if not d: out.append(finding("high", f"{p.name} 缺失/损坏")); continue
        for sec in ("heat", "fund_flow"):
            for key, rows in (d.get(sec) or {}).items():
                if not isinstance(rows, list): continue
                seen, alias = {}, {}
                for r in rows:
                    if not isinstance(r, dict): continue
                    sig = (r.get("leader_code"), r.get("chg_pct"), r.get("amount_yi") or r.get("main_net_yi"))
                    base = re.sub(r"[ⅠⅡⅢIV]+$", "", str(r.get("name", "")))
                    if r.get("code") in seen: out.append(finding("high", f"{p.parent.name}/{sec}.{key} 板块代码重复 {r.get('code')} {r.get('name')}", "dedupe_panel"))
                    if base in alias and alias[base] != r.get("name") and sig == alias.get(base+"|sig"):
                        out.append(finding("medium", f"{sec}.{key} 层级别名重复 {alias[base]} / {r.get('name')} 数值全同", "dedupe_panel"))
                    seen[r.get("code")] = 1; alias[base] = r.get("name"); alias[base+"|sig"] = sig
                # 数据层同领涨多行源于东财混排父子板块; 展示端必须同表合并
    # (2026-12-18 Cin: 重复的还是重复) —— 渲染后同表领涨股重复=high
    www = SITE/"www"/"index.html"
    if www.exists():
        h = www.read_text(encoding="utf-8", errors="ignore")
        for t in re.findall(r"<table class='mkt'>(.*?)</table>", h, re.S):
            leaders = re.findall(r"领涨 [^<]*?(\d{6})</span>", t)
            dup = sorted({x for x in leaders if leaders.count(x) > 1})
            if dup: out.append(finding("high", f"渲染行情表同表领涨股重复 {dup}", "dedupe_panel"))
    return out

def probe_freshness():
    out = []; t = now()
    checks = [(LAB/"reports/panel_market.json", "fetched_at", 26, "行情快照"),
              (SITE/"hot_stocks.json", "fetched_at", 26, "热门票"),
              (LAB/"reports/distill_progress.json", "updated_at", 5, "蒸馏进度"),
              (LAB/"reports/capability.json", "updated_at", 30, "能力值")]
    for p, field, max_h, label in checks:
        d = load_json(p)
        if not d: out.append(finding("high", f"{label} {p.name} 缺失/损坏")); continue
        raw = str(d.get(field, ""))
        try:
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if ts.tzinfo is None: ts = ts.replace(tzinfo=CST)
            age_h = (t - ts).total_seconds() / 3600
            # 交易日 09-18 每小时刷新: 盘中超过 2h 没更新才算真过期
            intraday = t.weekday() < 5 and 9 <= t.hour < 18
            limit = 2 if (intraday and label in ("行情快照", "热门票")) else max_h
            # 2026-12-19 episode#344 坑: 周六热门票停在周五17:37已26.5h>26h误报;
            # 周末/周一盘前、且时间戳本身是周五时, 停更属正常, 放宽到72h
            # (时间戳早于周五仍按原阈值报, 不掩盖真过期)
            # 2026-12-21 episode#523 坑: 豁免只到周一09:00, 但刷新 timer 是
            # 交易日每小时:05 首轮09:05、开盘09:30, 09:08 本地镜像仍是周五
            # 属刷新+回拉未完成而非真过期; 豁免延到09:35, 之后仍停周五才报
            # (首轮刷新真失败最迟09:35暴露, 不等10:05下一轮)。
            if label in ("行情快照", "热门票") and ts.weekday() == 4 and (
                    t.weekday() >= 5 or (t.weekday() == 0 and (t.hour < 9 or (t.hour == 9 and t.minute < 35)))):
                limit = max(limit, 72)
            if age_h > limit: out.append(finding("medium", f"{label} 过期 {age_h:.1f}h (阈值 {limit}h, {raw})"))
            if age_h < -0.1: out.append(finding("high", f"{label} 时间戳在未来 {raw}"))
        except Exception:
            out.append(finding("medium", f"{label} 时间戳不可解析: {raw!r}"))
    h = load_json(SITE/"hot_stocks.json") or {}
    try:
        f = datetime.fromisoformat(str(h.get("fetched_at", "")))
        if f.hour < 9 and h.get("date") == f.strftime("%Y-%m-%d"):
            out.append(finding("medium", f"热门票日期误标: 盘前 {f:%H:%M} 抓取却标 date={h.get('date')}, 实为上一交易日收盘", "fix_hot_date"))
    except Exception: pass
    return out

STALE = ["待夜班执行", "每交易日晚", "21:01 蒸", "36人/天", "36 人/天", "每人约20分钟",
         "每人约 20 分钟", "2027-02-01", "10/106", "待蒸 96", "待蒸96", "min-width:520px",
         "min-width: 520px", "None%", "undefined%", "NaN%", "[object Object]"]
def probe_stale_copy():
    out = []; html_p = WWW/"index.html"
    if not html_p.exists(): return [finding("critical", "www/index.html 不存在", "rebuild_site")]
    html = html_p.read_text(encoding="utf-8", errors="ignore")
    html = re.sub(r"「[^」]*」等旧文案已清", "", html)  # 证据里引用旧文案不算残留
    for s in STALE:
        if s in html: out.append(finding("high", f"线上页残留旧文案/坏渲染: {s!r}"))
    # NEW 只允许出现在历史引用语境; 标题/页眉出现才算改名残留
    m = re.search(r"<title>([^<]*)</title>", html)
    if m and "NEW" in m.group(1): out.append(finding("medium", f"标题改名残留: {m.group(1)}"))
    if "工位" in html and "去掉工位" not in html: out.append(finding("medium", "工位 tab 疑似复活"))
    return out

def probe_counts():
    out = []
    prog = load_json(LAB/"reports/distill_progress.json") or {}
    if prog and prog.get("done", 0) + prog.get("pending", 0) != prog.get("total"):
        out.append(finding("high", f"蒸馏计数不一致 done+pending={prog.get('done',0)+prog.get('pending',0)} != total={prog.get('total')}"))
    cards = load_json(SITE/"distill_cards.json")
    if isinstance(cards, list) and prog and len(cards) != prog.get("done"):
        out.append(finding("medium", f"蒸馏卡片 {len(cards)} 张 != 已蒸 {prog.get('done')} 人"))
    q = LAB/"distill/hypotheses_queue.jsonl"
    if q.exists():
        ids = []
        for line in q.read_text(encoding="utf-8").splitlines():
            if line.strip():
                try: ids.append(json.loads(line).get("id"))
                except Exception: out.append(finding("high", "假设队列有损坏行"))
        dup = [i for i in set(ids) if ids.count(i) > 1]
        if dup: out.append(finding("high", f"假设 ID 重复: {dup}"))
        if prog and prog.get("hypotheses_queued") not in (None, len(ids)):
            out.append(finding("medium", f"进度假设数 {prog.get('hypotheses_queued')} != 队列实际 {len(ids)}"))
    cap = load_json(LAB/"reports/capability.json") or {}
    for nm, d in (cap.get("dims") or {}).items():
        if d.get("gap", 0) < 0 or d.get("target", 0) < d.get("score", 0):
            out.append(finding("high", f"能力值{nm}目标倒挂 score={d.get('score')} target={d.get('target')} gap={d.get('gap')}"))
        if d.get("gap") != d.get("target", 0) - d.get("score", 0):
            out.append(finding("high", f"能力值{nm} gap 与 target-score 不一致"))
    if cap.get("dims") and cap.get("next_total") != round(sum(d["target"] for d in cap["dims"].values())/6, 1):
        out.append(finding("medium", "能力值 next_total 与六维目标均值不一致"))
    req = load_json(LAB/"requirements.json") or {}
    for it in req.get("items", []):
        if it.get("status") not in ("done", "partial", "todo"):
            out.append(finding("medium", f"需求 {it.get('id')} 状态非法 {it.get('status')!r}"))
    return out

COPY_PAIRS = [(LAB/"reports/panel_market.json", SITE/"panel_market.json"),
              (LAB/"reports/distill_progress.json", SITE/"distill_progress.json"),
              (LAB/"reports/capability.json", SITE/"capability.json"),
              (LAB/"requirements.json", SITE/"requirements.json"),
              (LAB/"stock_evaluate.py", SITE/"stock_evaluate.py")]
def probe_copy_fork():
    out = []
    for a, b in COPY_PAIRS:
        if a.exists() and b.exists() and a.read_bytes() != b.read_bytes():
            out.append(finding("medium", f"副本分叉: {a.relative_to(ROOT)} != {b.relative_to(ROOT)} (同步落后)", "sync_copies"))
        elif a.exists() and not b.exists():
            out.append(finding("medium", f"副本缺失: {b.relative_to(ROOT)}", "sync_copies"))
    return out

def probe_build_fresh():
    out = []; idx = WWW/"index.html"
    if not idx.exists(): return [finding("critical", "www/index.html 不存在", "rebuild_site")]
    mt = idx.stat().st_mtime
    for src in [SITE/"build_site.py", SITE/"panel_market.json", SITE/"hot_stocks.json",
                SITE/"distill_progress.json", SITE/"requirements.json"]:
        if src.exists() and src.stat().st_mtime > mt + 5:
            out.append(finding("medium", f"构建产物落后于 {src.name}, 线上可能是旧版", "rebuild_site")); break
    return out

def probe_py_compile():
    out = []
    for p in list(SITE.glob("*.py")) + [LAB/"stock_evaluate.py", LAB/"capability.py",
                                        LAB/"requirements.py", LAB/"distill/auto_distill.py",
                                        LAB/"distill/distill_progress.py",
                                        LAB/"bug_cross_check.py", LAB/"bug_rl.py",
                                        LAB/"regime_forecast.py",
                                        LAB/"distill/hypo_auto_backtest.py"]:
        if not p.exists(): continue
        try: py_compile.compile(str(p), doraise=True)
        except Exception as e: out.append(finding("critical", f"Python 编译失败 {p.name}: {str(e)[:160]}"))
    return out

def probe_js_syntax():
    idx = WWW/"index.html"
    if not idx.exists() or not shutil.which("node"): return []
    html = idx.read_text(encoding="utf-8", errors="ignore")
    out = []
    for i, js in enumerate(re.findall(r"<script[^>]*>(.*?)</script>", html, re.S)):
        if not js.strip(): continue
        import tempfile
        with tempfile.NamedTemporaryFile("w", suffix=".js", delete=False) as tf:
            tf.write(js); tmp = tf.name
        r = subprocess.run(["node", "--check", tmp], capture_output=True, timeout=20)
        os.unlink(tmp)
        if r.returncode != 0:
            out.append(finding("critical", f"JS 语法错误 script#{i}: {r.stderr.decode(errors='ignore')[:200]}"))
    return out

def probe_zones_invariant():
    out = []; h = load_json(SITE/"hot_stocks.json") or {}
    codes = [r.get("code") for r in h.get("hot", [])]
    if len(codes) != len(set(codes)): out.append(finding("high", "热门票代码重复", "dedupe_hot"))
    for r in h.get("recommended", []):
        z = (r.get("trade_zones") or {}).get("buy") or {}
        if z and not (z.get("low", 0) < z.get("high", 0)):
            out.append(finding("high", f"推荐票 {r.get('name')} 买入区 low>=high {z}"))
        if r.get("price") and z and z.get("high") and r["price"] > z["high"] * 1.15:
            out.append(finding("low", f"推荐票 {r.get('name')} 现价高出观察区 >15% 仍在推荐榜"))
    # 合成边角: trade_zones 不变量 fuzz
    try:
        sys.path.insert(0, str(LAB)); import stock_evaluate as se
        rng = random.Random(42)
        for _ in range(200):
            px = rng.uniform(2, 500); atr = px * rng.uniform(0.005, 0.12)
            mas = [px * rng.uniform(0.85, 1.1) for _ in range(3)]
            lv = {"initial_stop": round(px*0.93,2), "target1": round(px*1.1,2), "target2": round(px*1.2,2)}
            z = se.trade_zones(px, *mas, atr, lv)
            b = z.get("buy") or {}
            if b and not (0 < b["low"] < b["high"]):
                out.append(finding("high", f"trade_zones fuzz 买入区非法 px={px:.2f} atr={atr:.2f} -> {b}")); break
    except Exception as e:
        out.append(finding("medium", f"trade_zones fuzz 探针异常: {str(e)[:140]}"))
    return out

def probe_secret_leak():
    out = []
    pats = [r"sk-[A-Za-z0-9]{20,}", r"AKID[A-Za-z0-9]{16,}", r"-----BEGIN [A-Z ]*PRIVATE KEY",
            r"(?i)(api[_-]?key|secret|token)\s*[:=]\s*['\"][A-Za-z0-9_\-]{16,}"]
    for p in [WWW/"index.html", WWW/"sw.js", SITE/"x_status.json"]:
        if not p.exists(): continue
        txt = p.read_text(encoding="utf-8", errors="ignore")
        for pat in pats:
            if re.search(pat, txt):
                out.append(finding("critical", f"疑似密钥泄漏 {p.name} 命中模式 {pat[:24]}… (值不回显)"))
    return out

def probe_unit_tests():
    r = subprocess.run([sys.executable, "-m", "unittest", "tests.test_stock_evaluate"],
                       cwd=ROOT, capture_output=True, text=True, timeout=300)
    if r.returncode != 0:
        tail = (r.stderr or r.stdout)[-400:]
        return [finding("high", f"单测回归 test_stock_evaluate 失败: {tail}")]
    return []

def probe_cross_check_guards():
    """2026-12-18 交叉查新坑类: ①成功输出含 quota 元数据被误判额度触顶
    连带停付费模型; ②事件列表未抽 result 正文; ③窗口外旧预测赋错目标日。"""
    out = []
    try:
        sys.path.insert(0, str(LAB))
        import bug_cross_check as bcc
        ok_raw = json.dumps([
            {"type": "message", "providerData": {"rawUsage": {
                "credit": 0, "quota": {"model": "hy4flash-free", "percent": 0}}}},
            {"type": "result", "is_error": False, "result": "无发现"}])
        text, credit, quota_error, is_error = bcc.parse_output(ok_raw, "", 0)
        if quota_error or is_error or text != "无发现" or credit != 0:
            out.append(finding("high", f"交叉查成功输出解析回归 text={text[:30]!r} quota_error={quota_error}"))
        err_raw = json.dumps([{"type": "result", "is_error": True,
                               "result": "quota exceeded"}])
        if not bcc.parse_output(err_raw, "", 1)[2]:
            out.append(finding("high", "交叉查真额度错误未检出, 护栏失效"))
        import regime_forecast as rf
        from datetime import date as _date
        md = rf.MarketData("t", [_date(2026, 12, 16), _date(2026, 12, 17)],
                           [0.1, -0.2])
        rec = {"asof": "2020-01-02", "p_up": 0.5,
               "vol": {"sigma_next_pct": 1.0}, "forecast_id": "x",
               "model_version": "t", "sector_scores": []}
        if rf.score_forecast(rec, md) is not None:
            out.append(finding("high", "regime 窗口外旧预测仍被赋错目标日打分"))
        # hypo 裁决 None 防御 + expect_negative mean 分支 (glm-5.4 交叉查)
        sys.path.insert(0, str(LAB / "distill"))
        import hypo_auto_backtest as hab
        if hab.verdict({"diff_pp": 1.0, "ci_pp": None})[0] != "证据不足":
            out.append(finding("high", "hypo verdict ci_pp=None 未降级"))
        if hab.verdict({"mean": -1.0, "ci": [-2.0, -0.5],
                        "expect_negative": True, "n": 10})[0] != "初步通过":
            out.append(finding("high", "hypo mean 分支 expect_negative 未翻转"))
        if hab.verdict({"atr_weighted_pp": None})[0] != "待回测":
            out.append(finding("medium", "hypo atr_weighted_pp=None 防御丢失"))
        src = (LAB / "regime_forecast.py").read_text(encoding="utf-8")
        if "ds in valid_ds" not in src:
            out.append(finding("medium", "regime 残缺日行业累加过滤 (valid_ds) 丢失"))
    except Exception as e:
        out.append(finding("medium", f"cross_check_guards 探针异常: {str(e)[:140]}"))
    return out

def probe_json_valid():
    out = []
    for p in list(SITE.glob("*.json")) + [LAB/"reports/distill_progress.json",
                                           LAB/"reports/capability.json", LAB/"requirements.json"]:
        if load_json(p) is None: out.append(finding("high", f"JSON 损坏/不可解析: {p.relative_to(ROOT)}"))
    return out

def probe_refresh_coupling():
    # 2026-12-18 坑: refresh.sh 行情快照不完整时直接 exit, 热门票抓取从未被尝试,
    # 榜单停在凌晨而 timer 显示成功。两项抓取必须互相独立, 任一失败不阻塞另一项。
    p = SITE / "refresh.sh"
    if not p.exists(): return [finding("high", "public_site/refresh.sh 不存在")]
    src = p.read_text(encoding="utf-8", errors="ignore")
    out = []
    hot_at = src.find("hot_stocks_fetch.py")
    if hot_at < 0:
        out.append(finding("high", "refresh.sh 未抓热门票 (hot_stocks_fetch 缺失)"))
    elif re.search(r"(?m)^\s*exit\b", src[:hot_at]):
        out.append(finding("high", "refresh.sh 在热门票抓取前有 exit, 行情失败会耦合阻塞热门票"))
    if "panel_market_fetch.py" not in src:
        out.append(finding("high", "refresh.sh 未抓行情快照 (panel_market_fetch 缺失)"))
    # 2026-12-18 坑: panel 7节先跑全镜像轮敲, 服务器IP被东财断连限流,
    # hot 轮到时全灭榜单停10:06。热门必须先抓, 且镜像粘性+退避防猛敲。
    panel_at = src.find("panel_market_fetch.py")
    if 0 <= panel_at < hot_at:
        out.append(finding("high", "refresh.sh 行情快照在热门票之前抓, panel轮敲会限流饿死热门榜"))
    pmf = SITE / "panel_market_fetch.py"
    pmf_src = pmf.read_text(encoding="utf-8", errors="ignore") if pmf.exists() else ""
    if "host_order" not in pmf_src or "backoff" not in pmf_src:
        out.append(finding("high", "panel_market_fetch 无镜像粘性/失败退避, 断连时会全镜像猛敲被限流"))
    return out

def probe_research_audit():
    # 2026-12-18 借鉴一人量化实验室审计: trial总账必须覆盖全部裁决,
    # 审计文件落后于 hypo_results 或分母对不上 = 多重检验审计失效。
    a = load_json(LAB / "reports/research_audit.json")
    r = load_json(LAB / "reports/hypo_results.json")
    if not a or not r:
        return [finding("high", "research_audit/hypo_results 缺失, 多重检验审计未跑")]
    s = a.get("summary") or {}
    if s.get("trials_total") != len(r.get("results") or {}):
        return [finding("high", f"审计trial总账 {s.get('trials_total')} != 裁决数 "
                                 f"{len(r.get('results') or {})}, 审计落后")]
    return []

def probe_sync_coupling():
    # 2026-12-18 坑: sync_and_build 在 tar 上传前串行跑 hypo_batch+hypo_evidence
    # (evidence 每轮无条件), 接力调用方 90-120s 超时杀掉时还没上站, 瞭望塔数字卡住;
    # 且 research_progress 不在同步内现算、recent_items 只倒文件不倒行显示当日首轮。
    out = []
    p = SITE / "sync_and_build.sh"
    if not p.exists(): return [finding("high", "public_site/sync_and_build.sh 不存在")]
    src = p.read_text(encoding="utf-8", errors="ignore")
    first_light = src.find("( light_sync )")  # 2026-12-19子shell保rc不连带跳过重回测
    batch_at = src.find("hypo_batch.py")
    if first_light < 0 or (0 <= batch_at < first_light):
        out.append(finding("high", "sync_and_build 重回测在轻量上站之前, 超时杀同步会卡住网站更新"))
    if "research_dept.py progress" not in src:
        out.append(finding("high", "sync_and_build 未现算 research_progress, 瞭望塔计数会停滞"))
    rd = LAB / "research_dept/research_dept.py"
    if rd.exists() and "reversed(items)" not in rd.read_text(encoding="utf-8", errors="ignore"):
        out.append(finding("high", "research_dept recent_items 未整体倒序, 最近收录停在当日首轮"))
    # 2026-12-18 坑(episode#52): 热门票服务器 timer 自采、上传 tar 不含 hot_stocks.json,
    # 本地镜像无人回拉停在凌晨, freshness 盘中误报过期 8.6h。同步必须回拉, 且不得上传覆盖。
    if "cat ~/public-site/hot_stocks.json" not in src:
        out.append(finding("high", "sync_and_build 未回拉服务器 hot_stocks.json, 本地镜像过期致 freshness 误报"))
    tar_seg = src[src.find("tar czf -"):src.find("tar czf -") + 400] if "tar czf -" in src else ""
    if "hot_stocks.json" in tar_seg:
        out.append(finding("high", "sync_and_build 上传 tar 含 hot_stocks.json, 本地旧镜像会覆盖服务器新榜"))
    # 2026-12-18 坑: 服务器IP被东财限流榜单连停两轮(停10:06), 同步只回拉旧榜
    # 无兜底。盘中过期>75min须本地兜底抓, 且仅更新时上传(hot_local_newer守卫)。
    if "hot_local_newer" not in src or "HOT_UPLOAD" not in src:
        out.append(finding("high", "sync_and_build 无热门榜本地兜底/更新守卫, 服务器限流时榜单会连停数轮"))
    # 2026-12-18 坑(episode#197): 行情快照同热门票坑类但此前未修——服务器
    # timer 自采 panel_market.json, sync 却把本地 reports 旧快照塞进主上传
    # tar 覆盖服务器新快照且从不回拉; 服务器东财断连部分抓取被完整性门禁
    # 丢弃(13:10)后本地旧照(12:01)盘中过期 2.1h 无人兜底。同步必须回拉
    # 取新者、主 tar 不得含 panel_market.json、盘中过期须本地兜底且仅
    # 更新时上传(panel_local_newer/PANEL_UPLOAD 守卫)。
    if "cat ~/public-site/panel_market.json" not in src:
        out.append(finding("high", "sync_and_build 未回拉服务器 panel_market.json, 本地旧快照会覆盖/误报过期"))
    for line in src.splitlines():
        if "tar czf" in line and "panel_market.json" in line and "capability.json" in line:
            out.append(finding("high", "sync_and_build 主上传 tar 含 panel_market.json, 本地旧快照会覆盖服务器新快照"))
            break
    if "panel_local_newer" not in src or "PANEL_UPLOAD" not in src:
        out.append(finding("high", "sync_and_build 无行情快照本地兜底/更新守卫, 服务器限流时快照会连停数轮"))
    return out


def probe_ios_dom_weight():
    # 2026-12-18 坑: 蒸馏页 126 张卡全量 DOM(嵌套滚动容器)+303 行假设表
    # 同页渲染, iOS Safari 反复"出现问题"被系统杀。首屏只许虚拟窗口(<=3 张卡),
    # 假设行懒加载分页; index.html 体积设上限防回潮。
    out = []
    idx = WWW / "index.html"
    if not idx.exists():
        return [finding("high", "www/index.html 不存在")]
    html = idx.read_text(encoding="utf-8", errors="ignore")
    ncards = html.count('class="dcard"')
    if ncards > 3:
        out.append(finding("high", f"index.html 蒸馏卡全量渲染 {ncards} 张(>3), iOS 会崩; 须虚拟窗口懒加载"))
    size = idx.stat().st_size
    if size > 420_000:
        out.append(finding("high", f"index.html {size}B 过大(>420KB), iOS 内存风险; 明细走 JSON 懒加载"))
    for name in ("distill_cards_web.json", "hyps_web.json"):
        if not (WWW / name).exists():
            out.append(finding("high", f"www/{name} 缺失, 蒸馏懒加载数据未生成"))
    return out


def probe_hypo_pending():
    # 2026-12-18 坑: 假设312条待编码130+待回测9=139堆积。根因模板硬编码
    # 到D-171新入队无模板 + 重回测挂sync调用方被90-120s超时杀。
    # 防线: bespoke_pending_gate占位(禁止兜底冒充裁决) + hypo_heavy脱离
    # 调用方 + 待处理>15分钟报high。
    out = []
    batch = (LAB / "hypo_batch.py").read_text(encoding="utf-8", errors="ignore") \
        if (LAB / "hypo_batch.py").exists() else ""
    if "bespoke_pending_gate" not in batch:
        out.append(finding("high", "hypo_batch 无 bespoke_pending_gate, 新假设无bespoke模板时可能堆积或被兜底冒充裁决"))
    sync = (SITE / "sync_and_build.sh").read_text(encoding="utf-8", errors="ignore") \
        if (SITE / "sync_and_build.sh").exists() else ""
    if "hypo_heavy" not in sync or "nohup" not in sync:
        out.append(finding("high", "sync 未脱离调用方拉起 hypo_heavy, 超时杀sync会中断回测堆积"))
    if not (LAB / "hypo_autopilot.py").exists():
        out.append(finding("high", "hypo_autopilot 看门狗缺失, 假设回测触发只剩接力sync顺带"))
    r = load_json(LAB / "reports/hypo_results.json")
    if r:
        results = r.get("results") or {}
        pending = sum(1 for v in results.values()
                      if v.get("verdict") in ("待编码模板", "待回测", "待重跑"))
        # 2026-12-18 坑二: 只数results待处理,队列里未进results的新条目看不见
        # (实测R-065~072积压8条探针无发现)。pending 必须含队列-results差集。
        qpath = LAB / "distill/hypotheses_queue.jsonl"
        missing = 0
        if qpath.exists():
            import json as _json
            qids = [_json.loads(l)["id"] for l in qpath.read_text(encoding="utf-8").splitlines() if l.strip()]
            missing = sum(1 for i in qids if i not in results)
        pending += missing
        if pending:
            import time as _t
            # 2026-12-19 坑: age 拿 hypo_results mtime 算,新入队4条才10分钟
            # 却报堆积365分钟 high 阻塞同步,且同步被拦后 hypo_heavy 拉不起
            # 形成死锁。未进 results 的新条目年龄以队列文件 mtime 为准。
            age_src = qpath if missing and qpath.exists() \
                else LAB / "reports/hypo_results.json"
            age_min = (_t.time() - age_src.stat().st_mtime) / 60
            if age_min > 15:
                out.append(finding("high", f"假设待处理{pending}条(含未进results {missing}条)已堆积{age_min:.0f}分钟(>15), hypo_heavy/autopilot未清零"))
    return out

def probe_hypo_fallback_guard(results=None):
    # 2026-12-18 Cin定版防兜底冒充裁决: hypo_results 1164条中791条
    # detail含兜底模板标记却被标初步通过240/判死259/证据不足292,
    # 37个签名最大149条共用同一组数字。此探针每轮必跑防回潮:
    # (a) 兜底标记+真裁决(初步通过/判死) → high;
    # (b) 真裁决条目同签名(diff_pp,na,nb)组>=10 → high(占位na=0除外);
    # (c) 待bespoke占比>75% → high,>20% → medium(backlog须持续消化)。
    out = []
    if results is None:
        r = load_json(LAB / "reports/hypo_results.json")
        results = (r or {}).get("results") or {}
    if not results:
        return [finding("high", "hypo_results.json 缺失/为空, 兜底守卫无从核查")]
    fake = [k for k, v in results.items()
            if v.get("verdict") in ("初步通过", "判死")
            and ("自动编码兜底" in (v.get("detail") or "")
                 or "自动编码兜底" in str((v.get("raw") or {}).get("approx") or ""))]
    if fake:
        out.append(finding("high",
            f"兜底冒充裁决回潮: {len(fake)}条兜底模板条目被标初步通过/判死"
            f"(如{','.join(sorted(fake)[:5])}), 须降级待bespoke"))
    from collections import Counter
    sigs = Counter()
    for v in results.values():
        raw = v.get("raw") or {}
        if v.get("verdict") in ("初步通过", "判死", "证据不足") \
                and raw.get("diff_pp") is not None and raw.get("na"):
            sigs[(raw["diff_pp"], raw.get("na"), raw.get("nb"))] += 1
    big = [(s, n) for s, n in sigs.items() if n >= 10]
    if big:
        big.sort(key=lambda x: -x[1])
        out.append(finding("high",
            f"同签名批量裁决疑兜底套模板: {len(big)}组>=10条共用"
            f"(diff_pp,na,nb), 最大{big[0][1]}条签名{big[0][0]}"))
    pending = sum(1 for v in results.values() if v.get("verdict") == "待bespoke")
    ratio = pending / len(results)
    if ratio > 0.75:
        out.append(finding("high",
            f"待bespoke {pending}/{len(results)}={ratio:.0%}>75%, bespoke编码严重滞后"))
    elif ratio > 0.20:
        out.append(finding("medium",
            f"待bespoke {pending}/{len(results)}={ratio:.0%}>20%, backlog待持续消化"
            f"(见reports/bespoke_backlog.json)"))
    return out

def probe_hidden_override():
    # 2026-12-18 Cin截图蒸馏页重叠: #view-cards{display:flex} 覆盖 UA
    # [hidden]{display:none}, 切排队倒计时时卡片仍显示与队列叠在一起。
    # 防线: 全局 [hidden]{display:none!important} 必须在构建产物里。
    idx = WWW / "index.html"
    if not idx.exists():
        return [finding("high", "www/index.html 不存在")]
    html = idx.read_text(encoding="utf-8", errors="ignore")
    if "[hidden]{display:none!important}" not in html.replace(" ", ""):
        return [finding("high", "index.html 缺 [hidden]{display:none!important}, "
                        "display:flex 的视图切走后仍显示会重叠(蒸馏卡/倒计时)")]
    return []


def probe_cross_check_1219():
    """2026-12-19 交叉查(hy4flash-free+minimax-m3-pay)新坑类:
    sync裸ssh/set -e中止后续、hot回拉旧覆新、影子无id折叠、tar清单静默缺失、
    门禁无上限卡上站、wechat pending_content不翻转/坏行死循环/无锁重复入队。"""
    out = []
    sync = (SITE / "sync_and_build.sh").read_text(encoding="utf-8", errors="ignore")
    for marker, msg in [
        ("hot_pull_newer", "sync hot回拉无取新者守卫, 服务器旧榜会覆盖本地新镜像"),
        ("upload manifest missing", "sync上传清单无缺项校验, tar缺文件被管道静默吞"),
        ("main upload failed, continue", "sync主上传裸管道, set -e失败中止后续步骤"),
        ("timeout 60 python3 lab/bug_rl.py scan --fix", "sync BUG门禁无硬上限, 会卡住先上站"),
        ("flock -w 60 8", "sync flock无等待上限, 并发静默卡死"),
        ("setsid nohup sh lab/public_site/hypo_heavy.sh", "hypo_heavy未setsid脱离进程组"),
        ("lab/public_site/panel_market_fetch.py --out lab/reports/panel_market.local.json",
         "panel兜底用了无镜像粘性的旧版抓取脚本"),
        ('("raw", json.dumps(e', "影子账本合并无id事件仍按None折叠丢样本"),
        ("shadow ledger pull invalid", "影子账本坏pull仍合并推回覆盖服务器"),
        ("LIGHT_RC=0; ( light_sync )", "light_sync失败连带跳过重回测拉起"),
    ]:
        if marker not in sync:
            out.append(finding("high", msg))
    wx_path = LAB / "distill/wechat_rss_sync.py"
    wx = wx_path.read_text(encoding="utf-8", errors="ignore")
    for marker, msg in [
        ('old["status"] = "pending"', "wechat pending_content正文补齐后不翻转, 永不消费"),
        ("fcntl.flock", "wechat同步无锁, 并发重复入队"),
        ("def load_queue", "wechat队列坏行无容错, 半行JSON死循环"),
        ("def api_error", "wechat接口失败与采集0篇不区分, 静默停摆"),
        ('mid.startswith("MP_WXS_")', "wechat mp_id未校验形状就覆盖硬编码"),
    ]:
        if marker not in wx:
            out.append(finding("high", msg))
    try:
        import importlib.util, tempfile
        spec = importlib.util.spec_from_file_location("wechat_rss_sync", wx_path)
        mod = importlib.util.module_from_spec(spec); spec.loader.exec_module(mod)
        if mod._loads("<html>502</html>").get("message") is None:
            out.append(finding("high", "wechat非JSON错误体解析回归"))
        if mod.api_error(0, {"message": "x"}) is None or mod.api_error(200, {"code": -2012}) is None:
            out.append(finding("high", "wechat api_error未检出失败/-2012"))
        with tempfile.TemporaryDirectory() as td:
            q = Path(td) / "q.jsonl"
            q.write_text('{"url":"u1","status":"pending_content"}\n{"url":"u2"\n{"no":1}\n',
                         encoding="utf-8")
            rows, by_url = mod.load_queue(q, quiet=True)
            if list(by_url) != ["u1"] or len(rows) != 3:
                out.append(finding("high", f"wechat load_queue坏行容错回归 rows={len(rows)}"))
    except Exception as e:
        out.append(finding("medium", f"cross_check_1219探针异常: {str(e)[:140]}"))
    return out

def probe_gate_hardening():
    """2026-12-19 双门禁终审: 基线化测试数/断言、拦补丁改旧测试、
    代码门与统计验证分开标注。任一回潮=high。"""
    out = []
    base = load_json(LAB / "gate_baseline.json")
    if not base or not base.get("files"):
        out.append(finding("high", "gate_baseline.json 缺失/损坏, 门禁无测试基线"))
    else:
        import ast as _ast
        for name, b in base["files"].items():
            f = ROOT / "tests" / name
            if not f.exists():
                out.append(finding("high", f"基线测试文件被删 {name}")); continue
            tree = _ast.parse(f.read_text(encoding="utf-8", errors="replace"))
            m = sum(1 for n in _ast.walk(tree)
                    if isinstance(n, (_ast.FunctionDef, _ast.AsyncFunctionDef))
                    and n.name.startswith("test"))
            a = sum(1 for n in _ast.walk(tree)
                    if isinstance(n, _ast.Assert)
                    or (isinstance(n, _ast.Call)
                        and isinstance(n.func, _ast.Attribute)
                        and n.func.attr.startswith("assert")))
            if m < b["methods"] or a < b["asserts"]:
                out.append(finding("high",
                    f"测试弱化 {name} 方法{b['methods']}->{m} 断言{b['asserts']}->{a}"))
    for rel, markers in [
        ("lab/eval_harness.py", ["check_test_baseline", "not_evaluated_by_this_gate",
                                 "skipped == 0"]),
        ("lab/experiment_runner.py", ["TEST_CHANGE_BLOCKED", "allow_test_changes",
                                      "not_evaluated_by_this_gate", "fail-closed"]),
    ]:
        src = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        for mk in markers:
            if mk not in src:
                out.append(finding("high", f"{rel} 门禁加固标记缺失 {mk}"))
    return out


def probe_cross_check_1220():
    """2026-12-20 交叉查(hy4flash-free)新坑类: 曲线基准线按过滤后序号排x错位、
    白话替换叠加成「超额 超额」、evaluate缓存先查后取竞态穿透。"""
    out = []
    bs = (SITE / "build_site.py").read_text(encoding="utf-8", errors="ignore")
    if "i/(len(days)-1)" not in bs or "enumerate(bp)" in bs:
        out.append(finding("medium", "_spark基准线x坐标未按days下标, 缺失日错位"))
    if "Alpha 超额" in bs:
        out.append(finding("low", "Alpha 超额会被白话替换叠加成超额 超额"))
    app = (SITE / "app.py").read_text(encoding="utf-8", errors="ignore")
    if "_inflight" not in app or "ev.wait" not in app:
        out.append(finding("medium", "evaluate_cached无singleflight, 并发穿透缓存"))
    return out


def probe_cross_check_1221():
    """2026-12-21交叉查新坑: 920路由被9吞/ST先于板块/403吞错换镜像/RR异锚。"""
    out=[]
    se=(LAB/"stock_evaluate.py").read_text(encoding="utf-8",errors="ignore")
    hf=(SITE/"hot_stocks_fetch.py").read_text(encoding="utf-8",errors="ignore")
    if se.find('startswith(("4", "8", "920"))') > se.find('startswith(("6", "9", "5"))') or 'startswith(("4", "8", "920"))' not in se:
        out.append(finding("high","920北交所路由顺序回潮, bj分支不可达"))
    if se.find('688", "689", "300", "301"') > se.find('"ST" in (name'):
        out.append(finding("medium","limit_pct ST判断先于板块, 创业/科创ST涨跌停算错"))
    if 'reward_t1=levels["target1"]-entry' in se or 'entry / initial_stop' in se:
        out.append(finding("medium","盈亏比异锚或stop_dist公式回潮"))
    if '东财ulist限流/封禁' not in hf or '腾讯接口限流/封禁，停止后续评分' not in hf:
        out.append(finding("medium","403/429吞错继续请求回潮"))
    return out

def probe_no_tzzb():
    """2026-12-19 Cin 要求去掉同花顺投资账本: production 不得回潮
    TZZB 凭据/接口/断开告警; 网站手填持仓与同花顺热榜不在此列。"""
    out = []
    for rel in ("production/index.py", "production/portfolio_risk.py",
                "production/push_labels.py"):
        src = (ROOT / rel).read_text(encoding="utf-8", errors="ignore")
        for mk in ("TZZB", "tzzb.10jqka", "投资账本已断开", "188921082"):
            if mk in src:
                out.append(finding("high", f"{rel} 账本残留回潮 {mk}"))
    return out


PROBES = {  # name: (fn, critical_always_run, cost_hint)
    "market_dupes": (probe_market_dupes, True), "freshness": (probe_freshness, True),
    "stale_copy": (probe_stale_copy, True), "counts": (probe_counts, False),
    "copy_fork": (probe_copy_fork, False), "build_fresh": (probe_build_fresh, False),
    "py_compile": (probe_py_compile, True), "js_syntax": (probe_js_syntax, False),
    "zones_invariant": (probe_zones_invariant, False), "secret_leak": (probe_secret_leak, True),
    "unit_tests": (probe_unit_tests, False), "json_valid": (probe_json_valid, False),
    "cross_check_guards": (probe_cross_check_guards, False),
    "refresh_coupling": (probe_refresh_coupling, False),
    "research_audit": (probe_research_audit, False),
    "sync_coupling": (probe_sync_coupling, False),
    "ios_dom_weight": (probe_ios_dom_weight, True),
    "hypo_pending": (probe_hypo_pending, True),
    "hypo_fallback_guard": (probe_hypo_fallback_guard, True),
    "hidden_override": (probe_hidden_override, True),
    "cross_check_1219": (probe_cross_check_1219, False),
    "cross_check_1220": (probe_cross_check_1220, False),
    "cross_check_1221": (probe_cross_check_1221, False),
    "gate_hardening": (probe_gate_hardening, True),
    "no_tzzb": (probe_no_tzzb, True),
}

# ---------------- 白名单自动修复 ----------------
def _backup(paths):
    d = BACKUP_D / now().strftime("%Y%m%d-%H%M%S"); d.mkdir(parents=True, exist_ok=True)
    for p in paths:
        if Path(p).exists(): shutil.copy2(p, d / Path(p).name)
    return d

def fix_dedupe_panel():
    changed = []
    for p in [LAB/"reports/panel_market.json", SITE/"panel_market.json"]:
        d = load_json(p)
        if not d: continue
        for sec in ("heat", "fund_flow"):
            for key, rows in list((d.get(sec) or {}).items()):
                if not isinstance(rows, list): continue
                seen_code, seen_alias, keep = set(), set(), []
                for r in rows:
                    base = re.sub(r"[ⅠⅡⅢIV]+$", "", str(r.get("name", "")))
                    sig = (base, r.get("leader_code"), r.get("chg_pct"))
                    if r.get("code") in seen_code or sig in seen_alias: changed.append(f"{sec}.{key}:{r.get('name')}"); continue
                    seen_code.add(r.get("code")); seen_alias.add(sig); keep.append(r)
                d[sec][key] = keep
        if changed: p.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    return changed

def fix_dedupe_hot():
    p = SITE/"hot_stocks.json"; h = load_json(p); changed = []
    if h:
        for key in ("hot", "recommended"):
            seen, keep = set(), []
            for r in h.get(key, []):
                if r.get("code") in seen: changed.append(str(r.get("code"))); continue
                seen.add(r.get("code")); keep.append(r)
            h[key] = keep
        if changed: p.write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")
    return changed

def fix_sync_copies():
    changed = []
    for a, b in COPY_PAIRS:
        if a.exists() and (not b.exists() or a.read_bytes() != b.read_bytes()):
            shutil.copy2(a, b); changed.append(str(b.relative_to(ROOT)))
    return changed

def fix_rebuild_site():
    r = subprocess.run([sys.executable, "build_site.py"], cwd=SITE,
                       capture_output=True, text=True, timeout=300)
    if r.returncode != 0: raise RuntimeError((r.stderr or r.stdout)[-300:])
    return ["www/index.html rebuilt"]

def fix_hot_date():
    from datetime import timedelta as _td
    p = SITE/"hot_stocks.json"; h = load_json(p)
    if not h: return []
    f = datetime.fromisoformat(str(h.get("fetched_at", "")))
    d = f - _td(days=1)
    while d.weekday() >= 5: d -= _td(days=1)
    h["date"] = d.strftime("%Y-%m-%d")
    h["date_note"] = "行情所属交易日（盘前抓取为上一交易日收盘口径，节假日近似）"
    p.write_text(json.dumps(h, ensure_ascii=False), encoding="utf-8")
    return [f"date->{h['date']}"]

FIXERS = {"fix_hot_date": (fix_hot_date, [SITE/"hot_stocks.json"]),"dedupe_panel": (fix_dedupe_panel, [LAB/"reports/panel_market.json", SITE/"panel_market.json"]),
          "dedupe_hot": (fix_dedupe_hot, [SITE/"hot_stocks.json"]),
          "sync_copies": (fix_sync_copies, [b for _, b in COPY_PAIRS]),
          "rebuild_site": (fix_rebuild_site, [WWW/"index.html"])}

# ---------------- RL 核心 ----------------
WATCH = [SITE/"build_site.py", SITE/"app.py", LAB/"stock_evaluate.py",
         LAB/"reports/panel_market.json", SITE/"hot_stocks.json",
         LAB/"reports/distill_progress.json", LAB/"distill/hypotheses_queue.jsonl",
         LAB/"requirements.json"]
def fingerprint():
    h = hashlib.md5()
    for p in WATCH:
        h.update(f"{p.name}:{int(p.stat().st_mtime) if p.exists() else 0};".encode())
    return h.hexdigest()[:12]

def load_state():
    s = load_json(STATE_F) or {}
    s.setdefault("q", {}); s.setdefault("runs", {}); s.setdefault("hits", {})
    s.setdefault("episodes", 0); s.setdefault("last_fp", ""); s.setdefault("fixed_total", 0)
    return s

def context(state, fp):
    if not state["last_fp"]: return "cold_start"
    if fp == state["last_fp"]: return "idle"
    return "changed"

def episode(state, full=False, fix=False, k=6, rng=None):
    rng = rng or random
    fp = fingerprint(); ctx = context(state, fp)
    state["episodes"] += 1
    eps = max(EPS_MIN, EPS0 * (0.97 ** state["episodes"]))
    names = list(PROBES)
    if full or state["episodes"] % FULL_EVERY == 0:
        chosen, mode = names, "full_scan"
    else:
        chosen = [n for n in names if PROBES[n][1]]
        rest = [n for n in names if n not in chosen]
        while rest and len(chosen) < k:
            if rng.random() < eps:
                pick = rng.choice(rest); mode_pick = "explore"
            else:
                pick = max(rest, key=lambda n: state["q"].get(f"{ctx}|{n}", 0.0)); mode_pick = "exploit"
            chosen.append(pick); rest.remove(pick)
        mode = f"eps={eps:.2f}"
    results, total_reward, fixed, unfixed = {}, 0.0, [], []
    for name in chosen:
        fn = PROBES[name][0]
        try: finds = fn()
        except Exception as e: finds = [finding("medium", f"探针自身异常 {name}: {str(e)[:140]}")]
        reward = sum(SEV_W[f["severity"]] for f in finds) if finds else -0.1
        # 自动修复: 白名单 + 备份 + 复检 + 失败回滚
        if fix:
            for f in list(finds):
                fx = f.get("fix")
                if fx and fx in FIXERS:
                    fixer, paths = FIXERS[fx]; bak = _backup(paths)
                    try:
                        changed = fixer()
                        still = [x for x in fn() if x.get("fix") == fx]
                        if changed and not still:
                            reward += 5; fixed.append(f"{name}:{fx}({len(changed)})")
                            finds[:] = [x for x in finds if x.get('fix') != fx]; state["fixed_total"] += 1
                        elif changed and still:
                            for p in paths:
                                b = bak / Path(p).name
                                if b.exists(): shutil.copy2(b, p)
                            reward -= 5; unfixed.append(f"{name}:{fx} 修复后复检仍失败, 已回滚")
                    except Exception as e:
                        for p in paths:
                            b = bak / Path(p).name
                            if b.exists(): shutil.copy2(b, p)
                        reward -= 5; unfixed.append(f"{name}:{fx} 修复异常已回滚: {str(e)[:120]}")
        key = f"{ctx}|{name}"
        state["q"][key] = round(state["q"].get(key, 0.0) + ALPHA * (reward - state["q"].get(key, 0.0)), 4)
        state["runs"][name] = state["runs"].get(name, 0) + 1
        if finds: state["hits"][name] = state["hits"].get(name, 0) + 1
        results[name] = finds; total_reward += reward
    state["last_fp"] = fp
    STATE_F.parent.mkdir(parents=True, exist_ok=True)
    STATE_F.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    rec = {"ts": now().isoformat(timespec="seconds"), "episode": state["episodes"],
           "ctx": ctx, "mode": mode, "probes": chosen, "reward": round(total_reward, 2),
           "fixed": fixed, "unfixed": unfixed,
           "findings": {n: f for n, f in results.items() if f}}
    with LEDGER_F.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec

def report(rec):
    lines = [f"episode #{rec['episode']} ctx={rec['ctx']} {rec['mode']} "
             f"探针 {len(rec['probes'])}/{len(PROBES)} reward={rec['reward']}"]
    if rec["fixed"]: lines.append("  ✅ 已自动修复并复检通过: " + "; ".join(rec["fixed"]))
    for u in rec["unfixed"]: lines.append(f"  ⚠️ {u}")
    n = 0
    for name, finds in rec["findings"].items():
        for f in finds:
            n += 1; lines.append(f"  [{f['severity']}] {name}: {f['msg']}" + (f" (可自动修复:{f['fix']})" if f.get("fix") else ""))
    if n == 0: lines.append("  ✅ 本轮无发现")
    return "\n".join(lines), n

def main(argv=None):
    ap = argparse.ArgumentParser(description="强化学习式 BUG 自查修复循环")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for c in ("scan", "loop", "daemon"):
        s = sub.add_parser(c); s.add_argument("--fix", action="store_true")
        s.add_argument("--full", action="store_true")
        if c != "scan":
            s.add_argument("--episodes", type=int, default=20)
            s.add_argument("--interval", type=int, default=1800 if c == "daemon" else 0)
    sub.add_parser("status")
    a = ap.parse_args(argv); state = load_state()
    if a.cmd == "status":
        print(f"episodes={state['episodes']} fixed_total={state['fixed_total']}")
        for n in PROBES:
            r, h = state["runs"].get(n, 0), state["hits"].get(n, 0)
            qs = {k.split('|')[0]: v for k, v in state["q"].items() if k.endswith('|'+n)}
            print(f"  {n:18s} runs={r:3d} hits={h:3d} hit_rate={h/r if r else 0:.0%} Q={qs}")
        return 0
    bad = 0
    rounds = 1 if a.cmd == "scan" else (10**9 if a.cmd == "daemon" else a.episodes)
    for i in range(rounds):
        rec = episode(state, full=a.full, fix=a.fix)
        txt, n = report(rec); print(txt, flush=True)
        bad = sum(1 for fs in rec["findings"].values() for f in fs
                  if f["severity"] in ("critical", "high"))
        if i + 1 < rounds and a.interval: time.sleep(a.interval)
    return 2 if bad else 0

if __name__ == "__main__":
    raise SystemExit(main())