# CorridorWatch — Methodology

For each analytic: the method, its parameters, the assumptions it makes, how it was validated, and its limits. Real
inputs: TPS Major Crime Indicators (auto theft and break and enter), ISED cell sectors, ORN roads, NRCan MRDEM, and the
open datasets listed in each section. **Movement, CDR, ALPR and 911 CAD are synthetic.** All metric work is done in
UTM zone 17N (EPSG:26917). Local time is America/Toronto.

Validation figures quoted here come from the test suite (`api/tests/`) and from `scripts/measure_calibration.py`,
which writes `docs/calibration.json`.

---

## 1. Kernel density estimation (KDE)

**Method.** A quartic (biweight) kernel, `K(d) = 3/(πh²)·(1 − d²/h²)²` for `d < h`, is summed on a UTM grid
(`/spatial/aoristic-hotspots`, PostGIS). Each occurrence carries its aoristic weight (§2). The deck.gl heatmap in the
viewer and the QGIS briefing map use the same bandwidth on the ground.

**Parameters.** Bandwidth `h` = 750 m by default (250 / 500 / 750 / 1,000 m selectable); grid cell 250 m. The QGIS map uses 750 m.

**Ground-constant kernel and fixed colour scale.** The kernel's pixel radius is recomputed from zoom and latitude, so it
always covers `h` metres on the ground. Without that, a screen-space radius changes meaning with zoom. The colour scale
is fixed in real units: incidents within the bandwidth, transparent below 15 % of the densest neighbourhood. deck.gl's
SUM-mode colour domain is in per-metre units, and the viewer converts it back, so a colour means the same density at
every zoom. From zoom 14, individual incidents replace the surface. Below about zoom 8, a 750 m kernel is smaller than
a pixel, and the legend says so.

**Assumptions / limits.** KDE is descriptive. It does not test significance (that is what Gi*, §6, is for). The
choice of bandwidth drives the picture: 750 m suits neighbourhood-scale patrol areas, not street segments. TPS offsets
every location to the nearest intersection, which creates artificial point stacks that the kernel smooths over. Edge
effects at the city boundary are not corrected.

## 2. Aoristic weighting

**Method.** Property crime is rarely seen happening, so TPS records a window from the occurrence date/hour to the
report date/hour. Each occurrence's unit mass is spread uniformly over that window and summed per local clock hour and
day of week (Ratcliffe 2002). The weights conserve mass: they sum to the number of occurrences.

**Parameters.** Window = `OCC_DATE + OCC_HOUR` → `REPORT_DATE + REPORT_HOUR`. Windows are capped at 72 h, and zero-length
windows get one second.

**Validation.** A test checks that the hourly weights sum to the occurrence count. Real-data finding: auto-theft weight
peaks at 05:00, with 43 % in the eight overnight hours (33 % if spread evenly).

**Limits.** The uniform-within-window assumption is a convention, not knowledge. The report time is when the theft was
noticed, which biases windows toward mornings. Windows longer than 72 h are truncated, which moves mass earlier.

## 3. Co-traveler detection and threshold calibration

**Method.** `/spatial/cotravelers` finds handset pairs whose LTE Timing-Advance ring polygons intersect within
±`window_min` minutes (a time-bucketed hash join). A pair is reported only when it is seen together at at least
`min_towers` distinct towers, in `min_municipalities` municipalities, on `min_days` local days.

**Parameters (defaults).** window 10 min, `min_towers` 12, `min_municipalities` 3, `min_days` 2.

**Re-measured** (`scripts/measure_calibration.py`, real ISED network, synthetic movement). Ground truth: 27 pairs —
handsets in the same vehicle (suspects and innocent couples) plus the SV03×SV04 convoy cross-pairs.

| min towers / municipalities / days | pairs returned | precision | recall |
|---|---|---|---|
| 4 / 1 / 1 (original spec) | 95 | 0.28 | 1.00 |
| 4 / 3 / 2 | 38 | 0.71 | 1.00 |
| 8 / 3 / 2 | 28 | 0.96 | 1.00 |
| **12 / 3 / 2 (default)** | **27** | **1.00** | **1.00** |
| 16 / any / any, 20 / any / any | 27 | 1.00 | 1.00 |

Tower count is the parameter that does the work. From 12 towers up, the municipality and day filters change nothing on
this data. The defaults sit at the low end of the perfect plateau (12–20), keeping headroom for recall on sparser real
returns. The three innocent couples are counted as true positives: they really do travel together. Telling them apart
from criminal co-travel is an investigative judgement, not a statistical one.

**Limits.** Movement is synthetic, so the plateau is optimistic. Real CDR has gaps, handovers and congestion
effects. The thresholds must be re-tuned on real returns before any operational use.

## 4. 911 CAD correlation

**Method.** `/spatial/cad-correlate/{device}` finds CAD calls where one of the device's own (warrant-scoped) pings has
a TA ring within `meters` of the call location, within ±`minutes` of the call. A caller-reported plate that matches the
query plate is flagged and ranked first. A match means a prefix match, or one character different at equal length (an
OCR-style error).

**Re-measured** against the 54 scenario calls in the answer key:

| ± minutes | metres | precision | recall | F1 |
|---|---|---|---|---|
| 60 | 150 | 0.88 | 0.67 | 0.76 |
| 120 | 150 | 0.84 | 0.78 | 0.81 |
| **120** | **300 (default)** | **0.75** | **0.80** | **0.78** |
| 240 | 150 | 0.79 | 0.89 | 0.84 |
| 240 | 600 | 0.47 | 0.89 | 0.62 |

The default keeps the earlier measurement (recall 0.80, precision 0.75). The plate flag had 23 true and 0 false
matches at the default. ±240 min / 150 m scores the highest F1 on this data. Because the scenario generator places calls
close to overnight stops, a tighter radius is favoured here. The 300 m default is kept to tolerate real-world
geocoding error in CAD locations.

**Limits.** Co-location is not involvement. Background calls near a busy corridor create false positives, which grow
with the time window and radius. Recall is capped by ping density: no ping near the call, no match.

## 5. Terrain line-of-sight check

**Method.** `qgis/terrain_check.py` reads a corridor window of the NRCan MRDEM 30 m DTM (resampled to 90 m). For every
serving sector of the briefing devices, it samples the ground profile from the antenna (ground + nominal antenna height)
to the handset, and flags the link when terrain rises above that line by more than the DEM tolerance.

**Parameters.** DEM tolerance 3 m; 90 m resampling.

**Result.** 17 of 568 serving links flagged, worst 11.9 m above the line. These are mostly on the Niagara Escarpment
near Milton and in Toronto's ravines.

**Limits.** Bare-earth only: no buildings or vegetation, and no Fresnel-zone or diffraction model. Antenna heights are
nominal (ISED does not publish them for every site). A flag means "check this sector", not "impossible".

---

## 6. Getis-Ord Gi* hot-spot significance (`/stats/hotspots`)

**Method.** Real TPS occurrences are counted on a UTM grid (`ST_SquareGrid`) clipped to the study area. That area is
the City of Toronto boundary (the union of the 158 neighbourhoods) when loaded, otherwise the occurrences' convex hull.
Empty cells are kept: zeros matter. For each cell, Gi* (Ord & Getis 1995) is computed with binary distance-band weights
that include the cell itself:

`Gi* = (Σⱼ wᵢⱼ xⱼ − X̄ Σⱼ wᵢⱼ) / (S · √[(n Σⱼ wᵢⱼ² − (Σⱼ wᵢⱼ)²)/(n − 1)])`.

Gi* is already a z-score; two-sided p-values come from the standard normal. Because roughly 2,800 cells are tested at
once, p-values are corrected with **Benjamini–Hochberg false discovery rate** (q-values). Cells are classed hot or cold
at 99 / 95 / 90 % confidence on q, as in ArcGIS "Hot Spot Analysis" with FDR correction. Touching hot cells
(8-neighbourhood) are merged into numbered hot-spot areas for reporting.

**Parameters.** Cell 500 m (250 m to 1 km); band 750 m (must be ≥ cell size). The default band takes in the 8
surrounding cells plus the cell itself.

**Validation.** Unit tests: a planted 5×5 cluster is detected (z > 5, q < 0.01) with fewer than 5 % false hot cells
away from it, and pure Poisson noise yields almost no FDR discoveries. The BH implementation matches R `p.adjust`.
Real-data results (Oct 2025 – Sep 2026):

| | cells | significant (raw p < .05) | after FDR | hot cells' share of incidents | of area |
|---|---|---|---|---|---|
| Auto theft | 2,748 | 163 | 61 | 10.7 % | 2.8 % |
| Break and enter | 2,748 | 184 | 118 | 28.4 % | 4.9 % |

FDR removes 63 % (auto theft) and 36 % (B&E) of the raw discoveries. The largest break-and-enter hot-spot area is
downtown: 120 cells holding 1,562 incidents. Auto-theft hot spots sit in
the north-west (Elms-Old Rexdale, West Humber-Clairville) and north (Newtonbrook, around Yonge & Finch).

**Assumptions / limits.** The normal approximation is weak for very low counts. Gi* with FDR is conservative, so
treat "not significant" as "not shown", not "safe". Results depend on cell size and band (the modifiable areal unit
problem); re-run at 250 m and 1 km before acting on a boundary. TPS's intersection offset can move incidents across
cell edges.

## 7. Knox near-repeat test (`/stats/knox`)

**Method.** Knox space-time interaction test in the near-repeat-calculator layout (Ratcliffe 2009; Johnson & Bowers).
Every pair of same-offence incidents closer than the largest distance band is binned by distance band × time band. The
time labels are then permuted across incidents 999 times (Monte Carlo), which keeps the spatial pattern and the overall
timing fixed while breaking any link between them. For each cell:
**Knox ratio** = observed ÷ mean permuted; **p** = (1 + number of permutations ≥ observed) / (1 + 999).

**Parameters.** 5 distance bands of 200 m (0–1,000 m) × 4 time bands of 7 days, plus "> 28 days"; 999 permutations; seed 401.

**Validation.** Unit test: 60 planted repeats (≤ ~100 m, ≤ 5 days) in 600 random events give a 0–200 m / 0–7 d ratio
above 2 (p ≤ 0.01), while the same events without repeats are not significant. Real data, 12 months:

| 0–200 m | 0–7 d | 7–14 d | 14–21 d | 21–28 d |
|---|---|---|---|---|
| Break and enter (5,875 incidents, 218,153 pairs) | **1.90** (p .001) | 1.19 (.001) | 1.14 (.002) | 1.09 (.016) |
| Auto theft (6,668 incidents, 147,253 pairs) | **1.40** (p .001) | 1.25 (.001) | 1.22 (.001) | 1.21 (.001) |

Break-and-enter risk within 200 m nearly doubles in the week after an incident and decays over a month: the classic
near-repeat signature. For B&E, the 200–1,000 m bands also show smaller same-week excesses (ratios 1.08–1.11), which
argues for a short-lived, roughly 1 km alert after each B&E. Auto theft stays elevated longer, consistent with
persistent target areas (lots, driveways) as well as repeat offending.

**Limits.** TPS intersection offsets put many distinct addresses at the same point, so "0–200 m" mixes true repeat
victimisation with same-block events. Use 200 m as the finest meaningful band. Dates are day-resolution plus a recorded
hour that is itself uncertain (§2). The permutation test is one-sided toward excess and reports cells separately, with
no correction across the 20 cells.

## 8. Weekly forecasts and control-chart alerts (`/stats/forecast`)

**Data.** TPS MCI auto theft and B&E from 1 Jan 2019 (107,834 events, `occurrence_history`), in complete
Monday-start weeks, city-wide and for each of the 16 TPS divisions.

**Method.** *Dynamic harmonic regression* with a local level (statsmodels `SARIMAX`), fitted to the last 156 weeks:

`√yₜ = Σₖ₌₁² [aₖ sin(2πkt/52.18) + bₖ cos(2πkt/52.18)] + uₜ`, with `uₜ` ARIMA(1,1,1).

The square root stabilises Poisson-like variance in low divisional counts. The differenced error term lets the level
follow regime changes; the two Fourier pairs carry the fixed annual cycle. Forecasts and 80 / 95 % prediction
intervals are back-transformed (squared, floored at 0). The parameters are fitted on all but the last 8 weeks. Those
weeks then get **one-step-ahead** predictions with the parameters held fixed (the state is updated), so every alert
is judged out of sample.

**Model choice.** Rolling 1-week-ahead back-test over the last 26 weeks (mean absolute error, weekly counts):

| Model | Auto theft | Break and enter |
|---|---|---|
| AR(1) + linear trend + Fourier, all 7.7 years (first version) | 14.9 | 9.9 |
| same, last 3 years | 15.5 | 10.3 |
| **ARIMA(1,1,1) + Fourier, last 3 years (chosen)** | **13.3** | **7.7–7.9** |
| ARIMA(0,1,1), no seasonality, last 3 years | 13.2 | 8.0 |
| mean of the previous 4 weeks (baseline) | **12.4** | 8.0 |
| same week last year (baseline) | 22.0 | 8.5 |

A single linear trend fitted across 2019–2026 cannot follow Toronto's 2022–23 auto-theft surge and the decline that
followed, so it lost to every baseline. The local-level model fixes most of that. For B&E it beats both baselines.
**For auto theft, no model tried beats a 4-week moving average**: the series has been drifting down with little
stable seasonality, so recent level is the best predictor. The forecast is kept for its intervals and alerts, and the
panel and bulletin print the back-test beside it so readers can see this. All models had 100 % coverage of their 95 %
intervals over 26 weeks, so the intervals are, if anything, too wide.

**Alerts.** A division-week is flagged when (a) the observed count exceeds its one-step 95 % upper limit, or (b) an
**EWMA** of the standardised one-step residuals (λ = 0.2, L = 3, exact time-varying limits, Lucas & Saccucci 1990)
crosses its upper control limit. (b) catches sustained moderate rises that never break the interval in a single week.
In the 8 weeks to 27 Sep 2026: auto theft D33 (16 vs ≤ 15.5); B&E D12 (three weeks, the last via EWMA), D13, D42 and D43.

**Validation.** A unit test on a seasonal Poisson series with a planted spike checks that the spike exceeds its
interval, that the intervals nest (95 ⊃ 80 ⊃ mean), and that the EWMA limit converges to `3√(λ/(2−λ))`. An integration
test checks the interval ordering, the alert logic and back-test coverage on the real data.

**Limits.** Weekly counts in small divisions are 1–10, so intervals are wide and alerts are rare by design. Holidays
and reporting lags are not modelled. TPS revises recent weeks upward as late reports arrive, so the newest week is
biased low. With 16 divisions × 8 weeks tested at 95 %, about 6 false interval alerts are expected by chance in each
window. Read alerts as prompts to look, not findings.

## 9. Crime series / MO detection (`/series`)

**Method.** A space-time-MO generalisation of ST-DBSCAN (Birant & Kut 2007). Two incidents are neighbours only if they
share the **MO keys** (TPS offence detail and premises type) and lie within `eps_m` metres, `eps_days` days and
`eps_hours` clock hours (circular, so 23:00 and 01:00 are 2 h apart). DBSCAN runs on the combined normalised distance
`max(ds/eps_m, dt/eps_days, dh/eps_hours)` with eps = 1 and `min_samples`.

Each cluster is then **tested against its local background**. Take N = the incidents of the same MO within the
cluster's radius over the whole period. Under no space-time interaction, each falls inside the cluster's time span with
probability span/period, so the cluster size is a Binomial(N, span/period) tail event. p-values are BH-FDR corrected.
Clusters with q < α are "likely series"; "emerging" means the last incident fell in the final 21 days of the data.

**Parameters.** `eps_m` 400, `eps_days` 10, `eps_hours` 3, `min_samples` 4, α 0.05.

**Validation.** Unit test: a planted 8-incident commercial-B&E series (≤ 250 m, 9 days, 01–03 h) in 3,000 random
incidents is recovered exactly, absorbing no background incidents. A decoy with the same space-time footprint but mixed
MO keys is not clustered. Real data, 12 months: 58 clusters, 47 likely series. The strongest is 15 commercial B&Es in
Milliken on 1 May 2026, in one plaza on one night (expected ≈ 0.05). The largest is 38 outdoor vehicle thefts in
Newtonbrook, Jan–Mar 2026.

**Limits.** The Binomial test ignores that the cluster was found by searching (scan bias), so q-values are optimistic.
Treat them as a ranking, not proof. MO is only what TPS open data publishes: no property type, entry method or suspect
description. Same-night commercial sprees at one plaza dominate, because TPS gives every shop in a plaza the same
intersection. Series that drift faster than `eps_days` or wider than `eps_m` split up.

**Victim / target profiles** (`/stats/profiles`) are frequency tables of premises type, offence detail, premises × time
of day, day of week × hour, divisions and neighbourhoods for any offence / division / neighbourhood / date filter. They
are descriptive and carry no inference.

## 10. CAD high-call areas and deployment (`/cad/analytics`)

**Method.** Agency records: analyst identity required, and every query is audited. Calls by local hour × ISO day of
week. **Micro-places** are either the nearest ORN road segment (Weisburd's street-segment unit) or a UTM grid cell. The
"power few" is the share of calls in the top 1 / 5 / 10 / 25 % of places with calls, with a Lorenz curve and Gini.
**Deployment windows** are the non-overlapping contiguous `window_h`-hour blocks of the circular 168-hour week (Sunday
wraps into Monday) that capture the most calls, overall and per municipality. Each is reported as share of calls vs
share of time ("lift").

**Findings (synthetic CAD, 4,016 calls, 5–19 Oct 2026).** Evening peaks: the best 4-hour windows are Wed 19–23 h
(3.9 % of calls in 2.4 % of the week, lift 1.65), Thu 17–21 h and Sun 19–23 h. Municipal windows reach lift 2–3, e.g.
Guelph Sat 17–21 h at ×3.2. Concentration is **weak** by real-world standards. On street segments it is essentially
uniform (4,015 of 312,524 segments had a call, almost all exactly one), because the generator samples background calls
evenly across road segments. With 500 m cells, the top 5 % of cells hold 14.5 % of calls (Gini 0.27). Real CAD typically
shows about half of calls on about 5 % of segments; this is a known limit of the synthetic data, not of the method.

**Limits.** Gini over places *with* calls understates concentration when most places have none (Bernasco & Steenbeek
2017). The count of segments in the area is reported alongside for that reason. Two weeks is too short for stable
day-of-week patterns.

## 11. Weekly bulletin and Excel export

`/bulletin/weekly.pdf` (reportlab + matplotlib) covers the last complete Monday–Sunday week in the TPS data:
- key figures against the previous 4-week mean, and the next-week forecast;
- 28-day Gi* hot-spot maps and hot-spot areas;
- the week's premises and hour profile against the 12-month pattern;
- Knox near-repeat risk;
- likely and emerging series over the last 120 days;
- division forecast alerts with charts and the back-test;
- CAD high-call areas, deployment windows and notable CAD calls (P1, human-trafficking indicators, caller plate);
- traffic collision hot spots, when loaded.

`/export/analytics.xlsx` writes the underlying tables (one sheet per analysis, with a README sheet of parameters). Both
include CAD, so both are analyst-scoped and audited (`BULLETIN_PDF`, `EXPORT_XLSX`).

## 12. Neighbourhood crime vs Census 2021 (`/stats/regression`)

**Data.** City of Toronto Census 2021 neighbourhood profiles (158-neighbourhood model) and neighbourhood boundaries.
The response is the 12-month count of the offence per neighbourhood (TPS's own `NEIGHBOURHOOD_158` field). Population
is the census "Total - Age groups" count (25 % sample). Density is population ÷ boundary area: the 158-model file has no
density row.

**Predictors.** log population density; median household income ($10k); % low income (LIM-AT); % single-detached
dwellings; % aged 15–24; % who moved in the past year; unemployment rate. % renters is reported in the correlations
but left out of the models, because it is nearly collinear with single-detached share and density.

**Models.**
- Pearson and Spearman correlations of the rate per 1,000 residents.
- OLS on `log(rate + 0.5)` with HC3 robust standard errors, VIF, Breusch–Pagan, Jarque–Bera, condition number and
  maximum Cook's D.
- Negative-binomial GLM on the count with a `log(population)` offset (α estimated), reported as incidence-rate ratios
  with McFadden pseudo-R².
- Global Moran's I (queen contiguity: polygons within 5 m; 999 permutations) of the response and of the OLS residuals.

**Results (Oct 2025 – Sep 2026, n = 158).**

| | Auto theft | Break and enter |
|---|---|---|
| OLS R² (adjusted) | **0.59** (0.57) | **0.27** (0.23) |
| NB pseudo-R² | 0.17 | 0.05 |
| Significant OLS terms (HC3, p < .05) | density − (p < .001), income −, low income − | density −, income +, single-detached −, movers + |
| NB rate ratios | density 0.56 per log unit, aged 15–24 ×1.06 per point, income ×0.94 per $10k | density 0.78, income ×1.10, movers ×1.03 per point |
| Breusch–Pagan p | 0.0002 (heteroskedastic → HC3 used) | 0.035 |
| Max VIF | 3.8 | 3.8 |
| Moran's I, raw log rate | 0.50 (p .001) | 0.32 (p .001) |
| **Moran's I, OLS residuals** | **0.015 (p .30)** | **0.16 (p .002)** |

**Reading.** Auto-theft rates are highest in low-density, suburban, younger neighbourhoods (driveways, Etobicoke and
north-west industrial areas), and the census variables absorb almost all of their spatial clustering. B&E is poorly
explained: its rates rise with income and residential turnover, and its residuals still cluster. That points to a
spatial process the census does not measure: downtown commercial density (University, Kensington-Chinatown have the
largest positive residuals). A spatial lag/error model, or a commercial land-use covariate, is the next step.

**Limits.** Ecological and cross-sectional: associations between neighbourhood averages, not individual risk or
causes. Rates use residential population, which inflates commercial and industrial areas. One year of counts. The
p-values are not corrected across 8 predictors × 2 models.

## 13. Address geocoding from ORN address ranges (`/geocode`, `/geocode/reverse`)

**Data.** ORN Composite Segment house-number ranges (`L_/R_FIRST_HOUSE_NUMBER`, `L_/R_LAST_HOUSE_NUMBER`,
`*_HOUSE_NUMBER_STRUCTURE`), street-name parts and municipality. Fetched without geometry and joined to the existing
`road_segments` by OBJECTID: all 237,330 addressed segments in the corridor matched. Parity: 124,938 even and 87,448 odd
left-side ranges, 761 mixed.

**Forward.** The parser handles unit prefixes (`Unit 5 -`, `5-100`), abbreviated types (St, Ave, Blvd, Cres …),
directions (N/S/E/W), and municipality and postal code after a comma. Candidates are segments whose name body matches
and whose left or right range contains the number with the right parity. The point is placed at the proportional
distance along the segment, `(n − first)/(last − first)`, then offset 10 m to that side. Confidence starts at 0.5 for
the name and adds type +0.15, direction +0.10, municipality +0.15 and exact parity +0.10. A wrong type costs −0.2, a
wrong direction −0.25 and a wrong municipality −0.3. If no range contains the number, the nearest range end is returned
at half confidence with the reason "outside range by N".

**Reverse.** The 12 nearest addressed segments within 150 m. The point is projected onto each line; the side comes
from the cross product with the segment direction, and the number is interpolated on that side and snapped to its
parity.

**Validation.**
- **Direction convention:** on 9,364 pairs of same-street Toronto segments chained end-to-start, the next segment's
  first number is closer to the previous segment's last number in 98.7 % of cases. That confirms "first number at the
  digitised start".
- **Landmarks** (10 civic buildings in 6 municipalities, compared with building-centroid coordinates): all matched the
  correct street and range at confidence ≥ 0.9. Errors: 45, 58, 79, 84, 133, 172, 177, 202, 218 and 326 m (median
  ≈ 150 m). The biggest errors are set-back buildings: City Hall, the CN Tower, London City Hall.
- **Round trip:** reverse-geocoding a forward result returns the same segment, side and house number, 10 m from the
  street (tested on 3 addresses).

**Limits.** Interpolation assumes evenly spaced numbers, so error grows with segment length and irregular lots.
Ranges are potential, not actual, addresses. There are no address points or building footprints. Name matching needs
the exact name body, so "Saint Clair" will not match "St Clair". At corners, reverse geocoding can pick the cross
street, because the 10 m offset point may sit closer to it.

## 14. Traffic collisions (`/traffic/summary`, `/traffic/hotspots`)

**Data.**
- TPS Traffic Collisions open data, Oct 2024 – Sep 2026: 136,129 collisions, of which 21,046 (15 %) have no location
  and are excluded from the hot spots.
- TPS KSI person-level file, 2006–2023 (the latest published year): 18,957 persons, of whom 7,421 were killed (976) or
  seriously injured (6,445). The collisions file has no severity field, so the KSI breakdown comes from the KSI file.

**Method.** Same Gi* / FDR procedure and grid as §6, on all collisions or a subset: injury, pedestrian, cyclist,
fail-to-remain, fatal or motorcycle. Hour × day of week, counts by type and division, and KSI by year, road user,
contributing factor and light condition.

**Results.**

| Subset | collisions mapped | significant after FDR | hot cells' share of collisions | of area |
|---|---|---|---|---|
| All | 115,083 | 129 | 21.4 % | 5.6 % |
| Injury | 17,469 | 92 | 15.0 % | 4.0 % |
| Pedestrian | 3,123 | 102 | 23.8 % | 4.1 % |
| Cyclist | 2,377 | 132 | **46.5 %** | 5.1 % |

Downtown dominates every subset: all collisions form one 92-cell area with 16,879 collisions, and cyclist collisions
one 140-cell area with 1,106. Collisions peak 15:00–18:00 on weekdays, highest on Fridays. KSI: pedestrians are the
largest group (538 killed, 2,541 seriously injured), then drivers. "Aggressive / distracted driving" is recorded for
50 % of KSI persons, speeding for 14 %.

**Limits.**
- Collision counts reflect exposure (traffic volume, cycling volume); hot spots are not risk rates.
- No location for 15 % of collisions.
- KSI data end in 2023 and do not overlap the collision window.
- TPS collision locations are offset like the crime data.
