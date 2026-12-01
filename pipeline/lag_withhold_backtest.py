#!/usr/bin/env python3
"""Withhold-horizon lag bridge test (the slide \"next test\").

Protocol
--------
For each later-published BoC date *t* and target horizon H ∈ {10, 15}
business days:

1. Find the last prior BoC date *h* whose weekday lag to *t* is ≈ H.
2. Train ridge / pca_ridge **only** on BoC↔Valet rows through *h*
   (no lookahead into the withheld window).
3. At *t*, form three nowcasts of the withheld BoC zeros:
   - **hold** — freeze Y[h]
   - **keyed_shift** — Valet Δ (h → t) added to Y[h]
   - **ridge / pca_ridge** — predict from Valet at *t*
     (levels_delta features use Valet(t) − Valet(h), matching live predict)
4. Score RMSE / mean|e| / max|e| (bp) vs the published BoC curve at *t*.

This is the multi-day lag horse-race the one-step walk-forward does not prove.

Usage (from the TVFI project root)::

    python3 -m pipeline.lag_withhold_backtest
    python3 -m pipeline.lag_withhold_backtest --horizons 10,15 --no-fetch
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Dict, List, Mapping, Optional, Sequence, Tuple

import numpy as np

_ROOT = Path(__file__).resolve().parents[1]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from pipeline.lag_bridge import (  # noqa: E402
    apply_shift_to_annual_zeros,
    compute_anchor_deltas,
    interpolate_shifts,
)
from pipeline.lag_bridge_mlr import (  # noqa: E402
    YEARS,
    _make_features,
    _metrics_bp,
    align_panel,
    fetch_boc_panel,
    fetch_valet_panel,
    fit_pca_ridge,
    fit_ridge,
    predict_pca,
    predict_ridge,
)

ROOT = _ROOT
CURVES_DIR = ROOT / "data" / "curves"
DEFAULT_HORIZONS = (10, 15)
DEFAULT_MIN_TRAIN = 20
# Accept held dates whose weekday lag is within this band of the target H.
HORIZON_TOLERANCE = 3


@dataclass
class WithholdRow:
    truth_asof: str
    held_asof: str
    horizon_target: int
    business_days: int
    calendar_days: int
    n_train: int
    hold_rmse_bp: float
    hold_mean_abs_bp: float
    hold_max_abs_bp: float
    shift_rmse_bp: float
    shift_mean_abs_bp: float
    shift_max_abs_bp: float
    ridge_rmse_bp: float
    ridge_mean_abs_bp: float
    ridge_max_abs_bp: float
    pca_ridge_rmse_bp: float
    pca_ridge_mean_abs_bp: float
    pca_ridge_max_abs_bp: float


def business_days_between(d0: date, d1: date) -> int:
    """Count Mon–Fri from the day after *d0* through *d1* inclusive."""
    if d1 <= d0:
        return 0
    n = 0
    cur = d0 + timedelta(days=1)
    while cur <= d1:
        if cur.weekday() < 5:
            n += 1
        cur += timedelta(days=1)
    return n


def find_held_index(
    dates: Sequence[str],
    truth_idx: int,
    horizon: int,
    *,
    tolerance: int = HORIZON_TOLERANCE,
) -> Optional[Tuple[int, int]]:
    """Return (held_idx, business_days) closest to *horizon*, or None."""
    t_date = date.fromisoformat(dates[truth_idx])
    best: Optional[Tuple[int, int, int]] = None  # (abs_err, bd, held_idx)
    for h in range(truth_idx):
        bd = business_days_between(date.fromisoformat(dates[h]), t_date)
        if bd <= 0:
            continue
        err = abs(bd - horizon)
        if err > tolerance:
            continue
        cand = (err, bd, h)
        if best is None or cand < best:
            best = cand
    if best is None:
        return None
    return best[2], best[1]


def _zeros_dict(row: np.ndarray) -> Dict[int, float]:
    return {int(y): float(row[i]) for i, y in enumerate(YEARS)}


def _keyed_shift_pred(
    held_zeros: Mapping[int, float],
    valet_snapshot: Mapping[str, object],
    held_asof: str,
    truth_asof: str,
) -> Optional[Dict[int, float]]:
    from pipeline import valet_intake

    base = valet_intake.find_observation_on_or_before(valet_snapshot, held_asof)
    live = valet_intake.find_observation_on_or_before(valet_snapshot, truth_asof)
    if base is None or live is None:
        return None
    try:
        deltas = compute_anchor_deltas(base, live)
    except RuntimeError:
        return None
    shifts = interpolate_shifts(deltas, years=YEARS)
    return apply_shift_to_annual_zeros(held_zeros, shifts)


def _ml_feature_row(
    X: np.ndarray,
    held_idx: int,
    truth_idx: int,
    *,
    feature_mode: str,
) -> np.ndarray:
    """Live-style features: Valet(t) and optional Δ vs Valet(h)."""
    x_live = X[truth_idx]
    if feature_mode == "levels":
        return x_live
    if feature_mode == "levels_delta":
        return np.concatenate([x_live, x_live - X[held_idx]])
    raise ValueError(f"unknown feature_mode {feature_mode!r}")


def run_withhold_backtest(
    X: np.ndarray,
    Y: np.ndarray,
    dates: Sequence[str],
    X_delta: np.ndarray,
    valet_snapshot: Mapping[str, object],
    *,
    horizons: Sequence[int] = DEFAULT_HORIZONS,
    feature_mode: str = "levels_delta",
    alpha: float = 1.0,
    n_components: int = 3,
    min_train: int = DEFAULT_MIN_TRAIN,
    tolerance: int = HORIZON_TOLERANCE,
) -> Dict[int, List[WithholdRow]]:
    """Expanding withhold windows per horizon → per-truth WithholdRow lists."""
    out: Dict[int, List[WithholdRow]] = {int(h): [] for h in horizons}

    for horizon in horizons:
        rows: List[WithholdRow] = []
        for t in range(min_train + 1, len(dates)):
            found = find_held_index(dates, t, int(horizon), tolerance=tolerance)
            if found is None:
                continue
            h, bd = found
            if h + 1 < min_train:
                continue

            # Train only through held BoC date (inclusive).
            X_tr = _make_features(X[: h + 1], X_delta[: h + 1], feature_mode=feature_mode)
            Y_tr = Y[: h + 1]
            x_te = _ml_feature_row(X, h, t, feature_mode=feature_mode)

            ridge_model, _ = fit_ridge(X_tr, Y_tr, alpha=alpha)
            pca, pca_ridge, _ = fit_pca_ridge(
                X_tr, Y_tr, n_components=n_components, alpha=alpha
            )
            ridge_pred = predict_ridge(ridge_model, x_te)
            pca_pred = predict_pca(pca, pca_ridge, x_te)

            held = _zeros_dict(Y[h])
            actual = _zeros_dict(Y[t])
            shift_pred = _keyed_shift_pred(held, valet_snapshot, dates[h], dates[t])
            if shift_pred is None:
                continue

            hold_rmse, hold_max, hold_mae = _metrics_bp(held, actual)
            shift_rmse, shift_max, shift_mae = _metrics_bp(shift_pred, actual)
            ridge_rmse, ridge_max, ridge_mae = _metrics_bp(ridge_pred, actual)
            pca_rmse, pca_max, pca_mae = _metrics_bp(pca_pred, actual)

            t_d = date.fromisoformat(dates[t])
            h_d = date.fromisoformat(dates[h])
            rows.append(
                WithholdRow(
                    truth_asof=dates[t],
                    held_asof=dates[h],
                    horizon_target=int(horizon),
                    business_days=int(bd),
                    calendar_days=int((t_d - h_d).days),
                    n_train=int(h + 1),
                    hold_rmse_bp=hold_rmse,
                    hold_mean_abs_bp=hold_mae,
                    hold_max_abs_bp=hold_max,
                    shift_rmse_bp=shift_rmse,
                    shift_mean_abs_bp=shift_mae,
                    shift_max_abs_bp=shift_max,
                    ridge_rmse_bp=ridge_rmse,
                    ridge_mean_abs_bp=ridge_mae,
                    ridge_max_abs_bp=ridge_max,
                    pca_ridge_rmse_bp=pca_rmse,
                    pca_ridge_mean_abs_bp=pca_mae,
                    pca_ridge_max_abs_bp=pca_max,
                )
            )
        out[int(horizon)] = rows
    return out


def _summarize(rows: Sequence[WithholdRow]) -> dict:
    if not rows:
        return {"n": 0}

    def mean(attr: str) -> float:
        return float(np.mean([getattr(r, attr) for r in rows]))

    def median(attr: str) -> float:
        return float(np.median([getattr(r, attr) for r in rows]))

    methods = {
        "hold": "hold_rmse_bp",
        "keyed_shift": "shift_rmse_bp",
        "ridge": "ridge_rmse_bp",
        "pca_ridge": "pca_ridge_rmse_bp",
    }
    mean_rmse = {name: mean(attr) for name, attr in methods.items()}
    median_rmse = {name: median(attr) for name, attr in methods.items()}
    winner_counts = {name: 0 for name in methods}
    for r in rows:
        scores = {
            "hold": r.hold_rmse_bp,
            "keyed_shift": r.shift_rmse_bp,
            "ridge": r.ridge_rmse_bp,
            "pca_ridge": r.pca_ridge_rmse_bp,
        }
        winner_counts[min(scores, key=scores.get)] += 1

    beat_shift = {
        "ridge": float(
            100.0 * sum(1 for r in rows if r.ridge_rmse_bp < r.shift_rmse_bp) / len(rows)
        ),
        "pca_ridge": float(
            100.0
            * sum(1 for r in rows if r.pca_ridge_rmse_bp < r.shift_rmse_bp)
            / len(rows)
        ),
        "hold": float(
            100.0 * sum(1 for r in rows if r.hold_rmse_bp < r.shift_rmse_bp) / len(rows)
        ),
    }

    best = min(mean_rmse, key=mean_rmse.get)
    return {
        "n": len(rows),
        "mean_business_days": float(np.mean([r.business_days for r in rows])),
        "mean_calendar_days": float(np.mean([r.calendar_days for r in rows])),
        "mean_rmse_bp": mean_rmse,
        "median_rmse_bp": median_rmse,
        "mean_max_abs_bp": {
            "hold": mean("hold_max_abs_bp"),
            "keyed_shift": mean("shift_max_abs_bp"),
            "ridge": mean("ridge_max_abs_bp"),
            "pca_ridge": mean("pca_ridge_max_abs_bp"),
        },
        "pct_days_best": {
            k: float(100.0 * v / len(rows)) for k, v in winner_counts.items()
        },
        "pct_beats_keyed_shift": beat_shift,
        "best_mean_rmse": best,
    }


def _load_panels(
    *,
    boc_window_days: int,
    valet_recent: int,
    no_fetch: bool,
) -> Tuple[np.ndarray, np.ndarray, List[str], np.ndarray, dict]:
    from pipeline import boc_intake, valet_intake

    if no_fetch:
        boc_rows: List[Tuple[str, Dict[int, float]]] = []
        for path in sorted((ROOT / "data" / "risk_free").glob("????-??-??.json")):
            snap = boc_intake.load_snapshot(path)
            if snap.get("is_fixture"):
                continue
            boc_rows.append(
                (snap["rf_asof"], boc_intake.annual_effective_rf_from_snapshot(snap))
            )
        if len(boc_rows) < 8:
            raise SystemExit(
                "cached BoC snapshots too few for --no-fetch; omit --no-fetch"
            )
        valet = valet_intake.load_snapshot()
    else:
        print("Fetching BoC panel…")
        boc_rows = fetch_boc_panel(window_days=boc_window_days)
        valet_start = (date.today() - timedelta(days=boc_window_days)).isoformat()
        print("Fetching Valet panel…")
        valet = fetch_valet_panel(recent=valet_recent, start_date=valet_start)

    print(f"BoC panel rows: {len(boc_rows)}  ({boc_rows[0][0]} → {boc_rows[-1][0]})")
    X, Y, dates, X_delta = align_panel(boc_rows, valet)
    print(f"aligned rows:   {len(dates)}  ({dates[0]} → {dates[-1]})")
    return X, Y, dates, X_delta, valet


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument(
        "--horizons",
        default="10,15",
        help="Comma-separated business-day horizons (default 10,15)",
    )
    p.add_argument(
        "--feature-mode",
        choices=("levels", "levels_delta"),
        default="levels_delta",
    )
    p.add_argument("--alpha", type=float, default=1.0)
    p.add_argument("--n-components", type=int, default=3)
    p.add_argument("--min-train", type=int, default=DEFAULT_MIN_TRAIN)
    p.add_argument("--tolerance", type=int, default=HORIZON_TOLERANCE)
    p.add_argument("--boc-window-days", type=int, default=500)
    p.add_argument("--valet-recent", type=int, default=350)
    p.add_argument("--no-fetch", action="store_true")
    p.add_argument(
        "--out",
        type=Path,
        default=None,
        help="JSON output path (default data/curves/lag_withhold_backtest.json)",
    )
    args = p.parse_args(argv)

    horizons = tuple(int(x.strip()) for x in args.horizons.split(",") if x.strip())
    if not horizons:
        raise SystemExit("no horizons")

    X, Y, dates, X_delta, valet = _load_panels(
        boc_window_days=args.boc_window_days,
        valet_recent=args.valet_recent,
        no_fetch=args.no_fetch,
    )

    print(
        f"\nWithhold backtest  horizons={list(horizons)}  "
        f"feature_mode={args.feature_mode}  tolerance=±{args.tolerance} bd"
    )
    by_h = run_withhold_backtest(
        X,
        Y,
        dates,
        X_delta,
        valet,
        horizons=horizons,
        feature_mode=args.feature_mode,
        alpha=args.alpha,
        n_components=args.n_components,
        min_train=args.min_train,
        tolerance=args.tolerance,
    )

    payload: dict = {
        "protocol": (
            "Withhold ≈H business days of BoC; train through held date; "
            "score hold / keyed_shift / ridge / pca_ridge vs later published BoC."
        ),
        "feature_mode": args.feature_mode,
        "tolerance_business_days": args.tolerance,
        "aligned_span": {"start": dates[0], "end": dates[-1], "n": len(dates)},
        "horizons": {},
    }

    for h, rows in by_h.items():
        summary = _summarize(rows)
        payload["horizons"][str(h)] = {
            "summary": summary,
            "rows": [asdict(r) for r in rows],
        }
        print(f"\n=== horizon ≈ {h} business days ===")
        if not rows:
            print("  no matched windows (widen --tolerance or fetch longer panel)")
            continue
        print(
            f"  n={summary['n']}  mean lag={summary['mean_business_days']:.1f} bd "
            f"/ {summary['mean_calendar_days']:.1f} cal"
        )
        print("  mean RMSE (bp):")
        for name, val in summary["mean_rmse_bp"].items():
            med = summary["median_rmse_bp"][name]
            print(f"    {name:12s}  mean={val:6.2f}  median={med:6.2f}")
        print(
            f"  best by mean RMSE: {summary['best_mean_rmse']}"
        )
        print("  % days method is best:", summary["pct_days_best"])
        print("  % days beats keyed_shift:", summary["pct_beats_keyed_shift"])

    out = args.out or (CURVES_DIR / "lag_withhold_backtest.json")
    out.parent.mkdir(parents=True, exist_ok=True)
    # Keep full rows — useful for memo / appendix; typically a few dozen.
    out.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    print(f"\nwrote: {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
