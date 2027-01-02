# ASSAY

**历史快照（2026-12-28）** · ASSAY 跨市场量化研究。队列共 1,362 条假设，其中 425 条有首轮裁决，937 条因证据不足封存。未证明任何策略具有正期望。

**Historical snapshot (2026-12-28)** · ASSAY cross-market research. Of 1,362 queued hypotheses, 425 received a first-pass decision and 937 were sealed for insufficient evidence. No positive expectancy was established.

**Honest status:** alert/research only, **no automatic order placement**. No strategy here is proven to have positive expectancy; hypotheses must pass backtest + shadow validation (n>=30, CI lower bound > 0) before any production use. Past backtests do not guarantee future returns. Not investment advice.

## At a glance (as of 2026-12-28)

| | |
|---|---|
| Hypotheses in the research queue (all lines) | 1,362 |
| Adjudicated so far (first-pass archive) | 425 — 197 preliminary pass / 228 killed |
| Sealed for insufficient evidence | 937 (reopen only via new data + fresh pre-registration) |
| Sealed-pool reopens re-admitted under fresh pre-registration | 29 (intake ledger, 2026-12-25) |
| After v2 four-gate re-adjudication (net EV > 0, conservative EV > 0, within-family BH, global BH) | 22 pass (21 independent) |
| **Proven positive-expectancy strategies** | **0** |
| Forward shadow trades closed | 170 |
| US equities Phase 1 | 4 pre-registered hypotheses, all adjudicated — see below |
| Cross-market linkage (NEW-LINK) | 5 pre-registered studies admitted to the queue — see below |

Counts are as of 2026-12-28 (first-pass archive: 425 adjudicated / 937 sealed for insufficient evidence); the queue total was read at publication on 2026-12-28 and includes the five LINK studies and the sealed-pool reopen batches.

The core output of this project is not a signal. It is a **reproducible falsification pipeline**: every idea enters as a pre-registered, falsifiable hypothesis and leaves with a verdict that can be re-run and re-checked.

## Research principles

1. **Pre-register before looking.** Event definitions, sample-size thresholds and kill criteria are frozen in writing before any number is run.
2. **Negative results are kept.** Killed and inconclusive hypotheses stay in the ledger with their numbers; nothing is quietly deleted.
3. **Insufficient evidence is a verdict, not a failure to hide.** If n falls short of the pre-registered threshold, that is what the report says.
4. **Point-in-time research objective.** The US report separates filing-based event timing from a signal-close cross-check. Its retrospective universe limits point-in-time interpretation.

## Global research

### NEW-US — US equities, Phase 1 (completed)

Four classic effects were tested on the Nasdaq-100 universe (2021–2025) exactly as pre-registered: event clock = SEC EDGAR **filed** date, entry at the next trading day's open, QQQ benchmark, 10 bps round-trip cost. PASS required the lower 95% CI bound of the mean net 60-trading-day excess return to exceed 0 at the pre-registered sample size.

| ID | Hypothesis | n | Mean net 60d excess | 95% CI | Verdict |
|---|---|---|---|---|---|
| US-01 | Post-earnings-announcement drift (top-quintile SUE) | 229 | +0.80% (treat − control) | [−2.16%, +3.76%] | Insufficient evidence (n < 300 pre-registered) |
| US-02 | Insider open-market purchase clusters | 47 windows | −1.45% | [−5.51%, +2.61%] | Insufficient evidence (n < 150 pre-registered) |
| US-03 | Buyback authorization announcements | 0 | — | — | Not testable with free data (authorization size lives only in filing text) |
| US-04 | 13F copycat: new positions of 20 frozen long-horizon managers | 43 | −3.13% | [−7.47%, +1.20%] | Insufficient evidence (n < 200 pre-registered) |

美股一期三项证据不足，US-03 缺回购授权金额，无法检验。2021–2025 年研究回溯使用 2026-12-23 的成分股名单，存在幸存者偏差。12 只股票的 376 条季度摊薄 EPS 核对一致，不能证明整条链路在当时可用。

[US Phase 1](docs/US_PHASE1_PUBLIC_REPORT.md) reported insufficient evidence for three hypotheses. US-03 lacked authorization amounts and could not be tested. Applying the 2026-12-23 constituent list to 2021–2025 introduces survivorship bias. Facts covered 83/101 names. Agreement on 376 quarterly diluted EPS observations across 12 tickers does not establish point-in-time validity for the full pipeline.

### NEW-LINK — US–A–HK cross-market linkage (in progress)

Linkage readings are **one-way by design**: they may only enter the veto / filter / observation channels of the A-share main line. They never generate buy signals — the academic evidence says overnight spillover is almost fully absorbed by the opening gap, and the AH premium is a state variable, not an arbitrageable spread, under the market's institutional frictions. Five studies were pre-registered and admitted to the queue on 2026-12-25:

| ID | Study | Positioning |
|---|---|---|
| LINK-01 | Overnight US semiconductor basket → A-share semiconductor opening gap & high-open fade | Veto / filter |
| LINK-02 | External large-move days → next-day A-share tail behaviour & linkage-intensity state | Observation / risk labelling |
| LINK-03 | Sharp overnight USD/CNH move → northbound-heavy A-share sectors | Veto / filter |
| LINK-04 | AH premium at extreme quantiles → southbound flow & H-share relative convergence | Observation |
| LINK-05 | SGX FTSE China A50 night session → CSI 300 opening gap | Pure observation |

Cross-market point-in-time rules are written down before any test runs: a US close (16:00 ET) is final by 04:00–05:00 Beijing time and may feed that day's A-share open; Hong Kong closes at 16:00, *after* the A-share 15:00 close, so same-day HK data may only feed next-day A-share signals. Known data breaks are treated as hard constraints — daily northbound net-buy figures, for example, were discontinued by the official source on 2024-08-19 and are never spliced across.

### System map

One discipline core, four research lines. Status as of 2026-12-28.

| Code | Scope | Status |
|---|---|---|
| NEW-CORE | Discipline layer: pre-registration → backtest → shadow → adjudication pipeline shared by all lines | Running |
| NEW-MATH | Statistical methods layer (BH-FDR, DSR, PBO, CI/EV tooling) | Building |
| NEW-A | A-share research & alerts (main line, ≥50% of capacity) | Running |
| NEW-US | US equities (EDGAR-based, English-language output) | Phase 1 completed |
| NEW-HK | Hong Kong leg of the linkage research — Stock Connect readings, observation/filter only; no standalone HK study yet | Building (linkage scope) |
| NEW-LINK | Cross-market linkage bridge (US–A–HK) | Research in progress |
| NEW-D | Derivatives research (futures/options risk signals, veto channel only) | Pending |
| NEW-FX | FX & macro research (DXY/CNH; research only, no trading layer) | Pending |
| NEW-FI / NEW-FSA / NEW-ALT / NEW-CI / NEW-EC | Fixed income / financial statements / alternatives / corporate finance / economics coverage lines (observation & risk-filter input only) | Building |
| NEW-C | Crypto observation layer (read-only) | Observing |

## Roadmap

| Stage | Status | Gate to advance |
|---|---|---|
| NEW-LINK first adjudications (LINK-01 first) | In progress — 5 studies pre-registered & queued | Backtest verdicts under the same global-BH pool; survivors register for forward shadow (promotion still requires shadow n≥30 with CI lower bound > 0) |
| NEW-HK independent Phase 1 | Not started | LINK first verdicts delivered **and** ≥3 years of AH-premium history backfilled & verified **and** a standalone pre-registration frozen |
| NEW-US Phase 2 | Not started | Universe widened to S&P 500 / Russell 1000 with a sentinel-checked PIT pipeline **and** a new pre-registration. Explicit non-goal: re-running the Phase-1 four on the same universe and window hoping for a different answer |

## Papers & external platforms

- Working paper on the validation-factory methodology: SSRN #7853958 (under review).
- WorldQuant BRAIN: 8 ACTIVE alphas, Score 7,676, Silver (IS basis, score as of 2026-12-28; not employed by WorldQuant).
- Numerai: first unstaked submission completed (Round 1424).

## What's included

- `lab/eval_harness.py` / `experiment_runner.py` — dual-gate evaluation
- `lab/walk_forward.py` / `lab/backtest_runner.py` — walk-forward backtesting. 样本尾部可能按末日收盘提前截断。配对差为毛差，多次卖出成本可能不同。 The runner can truncate holdings at the last available close. Paired differences are gross, even when extra sale costs differ between arms.
- `lab/factor_library.py` / `alpha_decay.py` — factor registry & decay checks
- `lab/gpu_sweep.py` — GPU parameter sweep (full-trial denominator, FDR/Bonferroni)
- `lab/output_ledger.py` — hypothesis output ledger
- `lab/bug_rl.py` — self-check probes
- `docs/US_PHASE1_PUBLIC_REPORT.md` — US Phase 1 public report (sanitized edition)

Excluded: credentials, account data, holdings, private data, distillation sources, unverified core strategy parameters, server deployment details.

## Sync

快照记录了单独的脱敏流程。本树未见 GitHub Actions 同步工作流，无法据此核实同步状态。 This snapshot describes a separate sanitization process. No GitHub Actions sync workflow is visible in this tree. Sync status is unverified.
