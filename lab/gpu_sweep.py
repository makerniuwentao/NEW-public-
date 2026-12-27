#!/usr/bin/env python3
"""GPU 批量参数扫描找真策略 (Cin 2026-12-18: 用显卡超跑最大化收益).

逻辑: 一次扫上万组参数(涨幅区间 x 量比 x 均线位置 x 近5日涨幅 x
振幅 x 收盘位置), 掩码矩阵批量评估(gpu_backend), 而不是逐条串行。

防过拟合(扫得越多越容易扫出假策略, 这是本模块的核心):
 1. 全 trial 分母记录: 扫了多少组如实记, 校正按这个数算。
 2. 时间切分: 前60%训练选参, 后40%测试只验幸存者(中间 embargo 6日
    防前向收益泄漏); 测试集不参与选参。
 3. 多重检验校正: BH-FDR(q=0.10) + Bonferroni, 两者都报。
 4. 绝对收益门槛: 触发组均收益(扣双边0.30%后)必须>0, 相对少亏
    不算通过(此前初步通过多为相对少亏, 不等于赚钱)。
 5. 稳定性: 训练期切3折, diff>0 至少2折; 幸存者再验持有期
    1/3/10日不翻负。
 6. 幸存者只登记影子候选(reports/gpu_sweep_candidates.json),
    不进 production; 影子 n>=30 且 CI下限>0 才谈晋级(既有规则)。

口径: T+1开盘入场, 持有 horizon 日收盘出, 扣双边0.30%。
本地 CPU 回退可跑(默认5000组); Kaggle GPU 默认50000组
(kaggle_pipeline.py sweep, 新账号解锁后自动跑, 见调度)。
用法: python3 lab/gpu_sweep.py [--trials 5000] [--horizon 5] [--seed 0]
"""
import argparse, itertools, json, math, os, time
import numpy as np

try:
    from gpu_backend import (Backend, batch_eval, batch_eval_thresholds,
                         batch_eval_thresholds_multi,
                             forward_returns, roll_mean)
except ImportError:  # Kaggle kernel 内 gpu_backend 已拼在前面
    pass

LAB = os.path.dirname(os.path.abspath(__file__)) if "__file__" in globals() else "."


def build_features(be, C, H, L, PCT, VOL, PRE):
    ma20 = be.to_numpy(roll_mean(be, C, 20))
    vol_base = be.to_numpy(roll_mean(be, VOL, 5, excl=True))
    ret5 = np.full_like(C, np.nan)
    ret5[:, 5:] = (C[:, 5:] / np.maximum(C[:, :-5], 1e-9) - 1) * 100
    amp = (H - L) / np.maximum(PRE, 1e-9) * 100
    cpos = (C - L) / np.maximum(H - L, 1e-9)
    return dict(pct=PCT, volr=VOL / np.maximum(vol_base, 1e-9),
                above=(C > ma20), ret5=ret5, amp=amp, cpos=cpos)


GRID = dict(
    pct_lo=[-7, -5, -3, -1, 0, 1, 2, 3, 5, 7],
    pct_hi=[0, 2, 3, 5, 8, 9.5, 99],
    volr_min=[0.0, 0.8, 1.2, 1.8, 2.5, 3.5],
    ma_state=[-1, 0, 1],
    ret5_lo=[-20, -15, -8, -3, 0, 3, 8],
    ret5_hi=[-3, 0, 5, 15, 99],
    amp_max=[3, 5, 8, 99],
    cpos_min=[0.0, 0.5, 0.8],
)


def gen_params(n_trials, seed=0):
    rng = np.random.default_rng(seed)
    keys = list(GRID)
    seen, params = set(), []
    while len(params) < n_trials:
        p = tuple(GRID[k][rng.integers(len(GRID[k]))] for k in keys)
        d = dict(zip(keys, p))
        if d["pct_hi"] <= d["pct_lo"] or d["ret5_hi"] <= d["ret5_lo"]:
            continue
        if p in seen:
            continue
        seen.add(p)
        params.append(d)
    return params


def exhaustive_params():
    """全网格穷举(320760组有效组合): 消随机seed抽样, trial分母精确。
    每日同矩阵重复跑结果相同, 只在数据更新/每周跑, 不日常烧额度装忙。"""
    keys=list(GRID); out=[]
    for vals in itertools.product(*[GRID[k] for k in keys]):
        d=dict(zip(keys,vals))
        if d["pct_hi"]>d["pct_lo"] and d["ret5_hi"]>d["ret5_lo"]:
            out.append(d)
    return out


def make_mask(F, p):
    m = ((F["pct"] >= p["pct_lo"]) & (F["pct"] < p["pct_hi"])
         & (F["volr"] >= p["volr_min"])
         & (F["ret5"] >= p["ret5_lo"]) & (F["ret5"] < p["ret5_hi"])
         & (F["amp"] <= p["amp_max"]) & (F["cpos"] >= p["cpos_min"]))
    if p["ma_state"] == 1:
        m &= F["above"]
    elif p["ma_state"] == -1:
        m &= ~F["above"]
    return m


def eval_params(be, F, params, fwd, cols):
    """在 cols 列区间批量评估全部参数。

    GPU: 特征传一次常驻显存, 掩码由阈值在 GPU 端生成免传输
    (batch_eval_thresholds); CPU 回退: 分块生成掩码防内存爆。
    """
    Fsub = {k: v[:, cols] for k, v in F.items()}
    fsub = fwd[:, cols]
    if be.name != "numpy":
        return batch_eval_thresholds_multi(be, Fsub, params, fsub,
                                           chunk=be.chunk)
    out = []
    for i in range(0, len(params), 128):
        block = params[i:i + 128]
        masks = [make_mask(Fsub, p) for p in block]
        out.extend(batch_eval(be, masks, fsub, chunk=128))
    return out


def p_of(r):
    if not r.get("ci_pp"):
        return 1.0
    se = (r["ci_pp"][1] - r["ci_pp"][0]) / (2 * 1.96)
    if se <= 0:
        return 1.0
    z = r["diff_pp"] / se
    return math.erfc(abs(z) / math.sqrt(2)), z


def bh_fdr(pvals, q=0.10):
    n = len(pvals)
    order = np.argsort(pvals)
    thresh = q * (np.arange(1, n + 1)) / n
    passed = np.zeros(n, bool)
    below = pvals[order] <= thresh
    if below.any():
        kmax = np.max(np.where(below)[0])
        passed[order[:kmax + 1]] = True
    return passed


def run_sweep(O, C, H, L, PCT, VOL, PRE, n_trials=5000, horizon=5, seed=0):
    t0 = time.time()
    be = Backend()
    F = build_features(Backend(prefer="numpy"), C, H, L, PCT, VOL, PRE)
    fwd = Backend(prefer="numpy").to_numpy(
        forward_returns(Backend(prefer="numpy"), O, C, horizon))
    # 可成交过滤(防未来/假成交): T+1开盘近涨停(>=9.8%, 科创/北交近似
    # 口径如实标注)买不进 -> NaN; 入场日停牌(VOL=0)同样剔除
    gap = np.full_like(C, np.nan); gap[:, :-1] = O[:, 1:] / np.maximum(C[:, :-1], 1e-9)
    vol_entry = np.zeros_like(VOL); vol_entry[:, :-1] = VOL[:, 1:]
    fwd[(gap >= 1.098) | (vol_entry <= 0)] = np.nan
    T = C.shape[1]
    split = int(T * 0.6)
    embargo = horizon + 1
    train_cols = slice(60, split)               # 前60日均线/特征预热
    test_cols = slice(split + embargo, T)
    params = exhaustive_params() if seed == -1 else gen_params(n_trials, seed)
    n_trials = len(params)
    train = eval_params(be, F, params, fwd, train_cols)
    pvals, zs = [], []
    for r in train:
        p, z = p_of(r) if r.get("ci_pp") else (1.0, 0.0)
        pvals.append(p); zs.append(z)
    pvals = np.array(pvals); zs = np.array(zs)
    fdr_pass = bh_fdr(pvals, 0.10)
    bonf = 0.05 / max(n_trials, 1)
    # 训练门槛: 样本足 + 绝对收益>0 + diff>0 + FDR过
    cand_idx = [i for i, r in enumerate(train)
                if r.get("ci_pp") and r["na"] >= 200
                and r["mean_a"] > 0 and r["diff_pp"] > 0 and fdr_pass[i]]
    cand_idx.sort(key=lambda i: -train[i]["mean_a"])
    cand_idx = cand_idx[:200]  # 只验前200, 测试集不做大规模选参
    survivors = []
    if cand_idx:
        cparams = [params[i] for i in cand_idx]
        test = eval_params(be, F, cparams, fwd, test_cols)
        # 训练3折稳定性
        folds = [slice(60 + k * (split - 60) // 3,
                       60 + (k + 1) * (split - 60) // 3) for k in range(3)]
        fold_res = [eval_params(be, F, cparams, fwd, fc) for fc in folds]
        # 持有期稳健性
        alt = {}
        for h in (1, 3, 10):
            fh = Backend(prefer="numpy").to_numpy(
                forward_returns(Backend(prefer="numpy"), O, C, h))
            alt[h] = eval_params(be, F, cparams, fh, test_cols)
        for j, i in enumerate(cand_idx):
            tr, te = train[i], test[j]
            fold_ok = sum(1 for fr in fold_res
                          if fr[j].get("diff_pp") is not None
                          and fr[j]["diff_pp"] > 0)
            alt_means = {str(h): alt[h][j].get("mean_a") for h in alt}
            mtest = make_mask({k: v[:, test_cols] for k, v in F.items()},
                              params[i])
            ftest = fwd[:, test_cols]
            cnt = (mtest & np.isfinite(ftest)).sum(axis=0)
            dsum = np.where(mtest & np.isfinite(ftest), ftest, 0).sum(axis=0)
            daily = dsum[cnt >= 3] / cnt[cnt >= 3] * 100
            daily_mean = float(daily.mean()) if len(daily) else None
            ok = (te.get("ci_pp") and te["na"] >= 100
                  and daily_mean is not None and daily_mean > 0
                  and len(daily) >= 20
                  and te["mean_a"] > 0 and te["diff_pp"] > 0
                  and fold_ok >= 2
                  and all(v is not None and v > -0.2
                          for v in alt_means.values()))
            survivors.append(dict(
                params=params[i], train=tr, test=te,
                p_train=float(pvals[i]), z_train=float(zs[i]),
                bonferroni_pass=bool(pvals[i] <= bonf),
                folds_positive=fold_ok, alt_horizon_test_mean=alt_means,
                test_daily_mean_pp=round(daily_mean, 3) if daily_mean is not None else None,
                test_active_days=int(len(daily)),
                verdict="影子候选" if ok else "测试集未过/不稳定"))
    n_shadow = sum(1 for s in survivors if s["verdict"] == "影子候选")
    return dict(
        backend=be.name, device=be.info(), n_trials=n_trials,
        horizon=horizon, seed=seed,
        shape=list(C.shape), split_col=split, embargo=embargo,
        elapsed_s=round(time.time() - t0, 1),
        fdr_pass_total=int(fdr_pass.sum()),
        bonferroni_thresh=bonf,
        expected_false_positive_at_0p05=round(0.05 * n_trials, 1),
        train_candidates=len(cand_idx), shadow_candidates=n_shadow,
        survivors=survivors,
        note="幸存者只进影子候选, 不进production; 影子n>=30且CI下限>0才谈晋级",
    )


def main():
    from p0_arch_fixes import assert_not_frozen
    assert_not_frozen("gpu_sweep")  # P0冻结扫参2026-12-23
    ap = argparse.ArgumentParser()
    ap.add_argument("--trials", type=int, default=5000)
    ap.add_argument("--horizon", type=int, default=5)
    ap.add_argument("--seed", type=int, default=0)
    a = ap.parse_args()
    z = np.load(os.path.join(LAB, "data_extra/matrix_cache.npz"))
    res = run_sweep(z["O"], z["C"], z["H"], z["L"], z["PCT"], z["VOL"],
                    z["PRE"], a.trials, a.horizon, a.seed)
    out = os.path.join(LAB, "reports/gpu_sweep.json")
    json.dump(res, open(out, "w"), ensure_ascii=False, indent=1)
    shadow = [s for s in res["survivors"] if s["verdict"] == "影子候选"]
    json.dump(shadow, open(os.path.join(
        LAB, "reports/gpu_sweep_candidates.json"), "w"),
        ensure_ascii=False, indent=1)
    print(f"backend={res['backend']} trials={res['n_trials']} "
          f"elapsed={res['elapsed_s']}s FDR过={res['fdr_pass_total']} "
          f"训练候选={res['train_candidates']} 影子候选={res['shadow_candidates']}")
    for s in shadow[:10]:
        print(s["params"], "train mean", s["train"]["mean_a"],
              "test mean", s["test"]["mean_a"],
              "test n", s["test"]["na"], "bonf", s["bonferroni_pass"])


if __name__ == "__main__":
    main()