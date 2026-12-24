# NEW-US Phase 1 — Event-Study Report (Public Edition)

*Four pre-registered event studies on the Nasdaq-100 universe, executed exactly as frozen in the pre-registration (2026-12-23). Event clock = SEC EDGAR **filed** date; entry at the next trading day's open; QQQ benchmark; 10 bps round-trip cost. PASS required the lower 95% CI bound of the mean net 60-trading-day excess return to exceed 0 at the pre-registered sample size. All numbers below are computed, not estimated.*

## Verdict table

| ID | Hypothesis | n (treat) | Mean net 60d excess | t | 95% CI | Verdict |
|---|---|---|---|---|---|---|
| US-01 | Post-earnings-announcement drift (top-quintile SUE) | 229 (ctrl 227) | +0.99% treat; **+0.80% treat−ctrl** | 0.53 (diff) | [−2.16%, +3.76%] (diff) | **INSUFFICIENT EVIDENCE** — n below the pre-registered 300; CI spans zero |
| US-02 | Insider open-market purchase clusters (≥3 insiders, ≥$100k, 30d) | 51 clusters (47 full windows) | −1.45% | −0.70 | [−5.51%, +2.61%] | **INSUFFICIENT EVIDENCE** — n below the pre-registered 150; point estimate negative |
| US-03 | Buyback authorization announcements (≥2% of shares out.) | 0 | — | — | — | **NOT TESTABLE with free data** — authorization size requires filing text; see §3 |
| US-04 | 13F copycat: new positions of 20 frozen long-horizon managers | 43 (ctrl 587) | −3.13% | −1.42 | [−7.47%, +1.20%] | **INSUFFICIENT EVIDENCE** — n below the pre-registered 200 (dedup by stock×quarter); point estimate negative |

No hypothesis passes. No hypothesis is killed either: every test is under-powered relative to its pre-registered threshold, and three of four confidence intervals are wide. The honest Phase-1 output is a working, validated data pipeline plus bounded statements about effect sizes in this universe and window — not tradable signals.

**Abstract (question → method → finding → implication).** *Question:* do four classic US equity effects — post-earnings-announcement drift, insider purchase clusters, buyback authorizations, and 13F copycat entries — survive point-in-time-clean measurement after costs in the Nasdaq-100, 2021–2025? *Method:* all four were pre-registered (event definitions, sample-size thresholds, kill criteria frozen before any run) and tested with EDGAR filed-date event clocks, next-open entry, and a QQQ benchmark. *Finding:* none reached its pre-registered sample size (229/47/0/43 against thresholds of 300/150/—/200); every confidence interval spans zero, and the two copycat-style effects point negative. *Implication:* in this universe and window there is no evidence of a large positive 60-day drift for any of the four after costs; the binding constraint is sample size, so Phase 2 widens the universe rather than re-running the same tests.

## 1. Method (common)

- **Universe**: Nasdaq-100 constituents as listed 2026-12-23 (101 names; current-constituent, survivorship-biased — §5). Event window 2021-01-01 → 2025-12-31; entry requires ≥60 trading days of forward prices inside the 2020-11 → 2026-02 price panel (public market data, split- and dividend-adjusted).
- **Event clock**: the EDGAR `filed` date (for Form 4: the filing acceptance timestamp). Prices of the filing day itself are never used.
- **Returns**: stock open-to-open vs QQQ over 20/60 trading days, minus 0.10% round-trip cost. Statistics: mean, standard error, t, normal 95% CI.
- **Cross-check**: each treatment set was also run through a vectorbt event portfolio (enter at the signal close — a deliberately rough, non-PIT screen). Screen totals: US-01 +10.4% cumulative over 229 events, US-02 ≈ 0.0%, US-04 −0.9%. These are consistency checks only; the pre-registered open-entry numbers above govern.

## 2. Data (all free, public sources)

Direct SEC EDGAR access was blocked at the IP layer from the project's environment, so all SEC data arrived via third-party public mirrors of the official bulk files, with integrity checks at each hop:

- **Company facts** (EPS, shares): a public mirror of the EDGAR companyfacts bulk files. Every fact carries `filed` date + accession number. Coverage: 83 of 101 universe names (15 names absent from the mirror; 3 names have no CIK in the SEC ticker map — recent listings/spin-offs). Two candidate mirrors were rejected during validation — one turned out to be an empty guide-only package; another contained no diluted-EPS tag at all — and the rejections are recorded in the research log.
- **Sentinel cross-check**: an independent DERA-based dataset was compared against the primary facts source on 376 quarterly diluted-EPS observations (12 tickers, 2021–2025): **agreement on (ticker, filed date, value) = 376/376 = 100%**. The only systematic difference is period-end dating (calendar vs fiscal quarter-ends), which does not affect the event clock.
- **Form 4**: an EDGAR-derived insider-trading dataset, extracted for universe filings only: 681,611 transactions with transaction codes and filing acceptance timestamps (100% timestamp coverage).
- **13F**: an EDGAR-derived ownership dataset (same extraction pattern), after a cover-page audit corrected 13 of the 20 frozen managers' CIKs (membership unchanged — the pre-registration explicitly allows clerical CIK corrections).
- **8-K index** (US-03): hash-verified full-index mirror; 20/20 used quarter files match the bundled checksums.

## 3. Per-hypothesis notes

**US-01 PEAD.** SUE = (EPS_q − EPS_{q−4}) / σ, σ = std of the eight most recent prior year-over-year EPS changes (Bernard–Thomas convention, recorded in the pre-registration amendments). 3,703 quarterly observations with complete SUE inputs produced 229 top-quintile events vs 227 bottom-quintile controls. The treatment group drifted +0.99% over 60 days (CI [−1.08%, +3.06%]); the top-minus-bottom spread is +0.80% with a CI that comfortably spans zero. At the observed spread and dispersion, reaching the pre-registered n=300 would require roughly two more years of events in this universe — or a wider universe (the natural Phase-2 move is S&P 500, data permitting).

**US-02 insider clusters.** 1,383 open-market purchases (code P, officers and directors, ≥$10k) in-window formed 51 non-overlapping clusters. The 60-day mean net excess is negative (−1.45%), and it stays negative (−0.91%, n=27) after removing the smallest market-cap tercile as pre-registered. With 47 complete windows the test cannot distinguish a small negative effect from zero; what it does rule out is a large positive effect in mega-cap names — the CI upper bound is +2.61%.

**US-03 buyback authorizations.** The filing index is complete and verified, but the trigger needs the authorized dollar amount, which lives only in 8-K/EX-99.1 text. The text archive was unreachable from the project's environment, and a random sample of 25 universe 8-K complete-submission files found **0/25** snapshots in public web archives. Per the pre-registration, the hypothesis is recorded as not testable with free data rather than re-specified to a proxy (executed repurchase flows from Company Facts measure a different event).

**US-04 13F copycat.** 6,381 manager×quarter×stock positions (18 of 20 frozen firms represented; two firms have no filer with universe holdings in the source) yielded only 43 deduplicated new-position events in five years — these managers rarely open new Nasdaq-100 positions. The events underperformed QQQ by −3.13% on average (CI [−7.47%, +1.20%]); small additions (controls, n=583) were −0.32%. Per the pre-registration, even a PASS here would have required adversarial (blue-team) review; the result is far from that question. Note the pre-registration's own warning applies: several frozen managers run concentrated books whose "new position" is often a spin-off receipt rather than a purchase.

## 4. What Phase 1 actually established

1. A reproducible, point-in-time-clean US data pipeline (facts, Form 4, 13F, filing index) that works despite the EDGAR egress block, with documented provenance, checksums, and a 100% sentinel agreement rate.
2. Bounded negative knowledge: in the Nasdaq-100, 2021–2025, none of the four classic effects shows a large positive 60-day drift after costs; the two copycat-style effects (US-02, US-04) point negative.
3. The binding constraint is sample size, not machinery: every test is short of its pre-registered n by a factor of ~1.3–4.7. Phase 2 should widen the universe (S&P 500 / Russell 1000) before re-running anything, and should not re-run these four on the same universe and window hoping for a different answer.

## 5. Limitations

- **Survivorship bias**: the universe is the 2026-12-23 constituent list applied retrospectively; delisted names are absent. Effects are likely biased upward, which strengthens the negative readings and weakens US-01's positive point estimate.
- **Coverage**: facts cover 83/101 names; the missing names skew to foreign private issuers (20-F filers) and recent listings. The sentinel source covers 7 of the 15 missing names' EPS but was kept in its sentinel role; mixing sources mid-test was rejected.
- **Prices**: split- and dividend-adjusted OHLC — adequate for an event study, not for execution simulation. No borrow, spread, or market-impact model beyond the flat 10 bps.
- **13F value units**: the source reports values in $ thousands before 2023 and $ from 2023 (SEC format change); the ≥$5M new-position threshold was applied after unit normalization, and a ±1-quarter boundary error would move few events across a $5M line — but position *shares* (used for the +50% control rule) are unit-free.
- **US-02 cluster parameters** (30 days / ≥3 insiders / ≥$100k) are the pre-registered ones; the literature's variants were not explored, by design.
- **Multiple testing**: four pre-registered hypotheses, no data-driven additions; no correction needed beyond reporting all four, which this report does.

## Provenance

The full pre-registration (with amendments), build log, data manifest, machine-readable results and reproduction scripts are retained in the project's research archive and available on request. This public edition omits internal infrastructure details only; no method, sample, or verdict has been altered.
