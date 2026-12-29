"""Offline post-hoc confidence calibration & Learn-Then-Test conformal risk control.

Combines:
1. 1D convex Negative Log-Likelihood temperature scaling (`gpleiss/temperature_scaling`, MIT)
2. Monotonic piecewise-linear isotonic calibration (`scikit-learn` `IsotonicRegression`, BSD-3)
3. Finite-sample Learn-Then-Test conformal risk control (`MAPIE` `BinaryClassificationController`
   with Clopper-Pearson binomial confidence bounds + Bonferroni-Holm FWER control, BSD-3)
   bounding Horvitz auto-commit False Discovery Rate (`FDR <= alpha=0.05` at `1 - delta = 0.99`).

Exports a compact (< 2 KB) JSON parameter file consumed in `< 2 us` by pure-stdlib
`src/mindweave/modules/capture/domain/calibration.py`.
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import json
import math
import sys
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import numpy as np
from mapie.risk_control import BinaryClassificationController, precision
from scipy.optimize import minimize_scalar
from scipy.stats import beta as scipy_beta
from sklearn.isotonic import IsotonicRegression

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_CALIBRATION_OUTPUT_PATH = (
    REPO_ROOT / "src" / "mindweave" / "modules" / "capture" / "domain" / "calibration_params.json"
)
CALIBRATION_SCHEMA_VERSION = "1.0.0"
CalibrationSourceLiteral = Literal["synthetic_prior", "empirical_holdout"]
_EPS = 1e-6


@dataclass(frozen=True, slots=True)
class CalibrationFitReport:
    version: str
    temperature: float
    isotonic_x: list[float]
    isotonic_y: list[float]
    conformal_auto_commit_threshold: float
    conformal_hold_threshold: float
    ece_before: float
    ece_after: float
    target_fdr: float
    confidence_level: float
    held_out_empirical_fdr: float
    held_out_calibrated_probs: list[float]
    held_out_labels: list[int]
    output_path: Path
    calibration_source: CalibrationSourceLiteral = "synthetic_prior"
    n_empirical_samples: int = 0
    calibrated_at_utc: str = ""


def _clip_prob(p: float) -> float:
    return min(1.0 - _EPS, max(_EPS, float(p)))


def _prob_to_logit(p: float) -> float:
    cp = _clip_prob(p)
    return math.log(cp / (1.0 - cp))


def _sigmoid(z: float) -> float:
    if z >= 0.0:
        ez = math.exp(-z)
        return 1.0 / (1.0 + ez)
    ez = math.exp(z)
    return ez / (1.0 + ez)


def calibrate_probability_from_params(raw_prob: float, params: Mapping[str, Any]) -> float:
    """Pure-stdlib runtime reference matching `calibration_params.json` (`< 2 us`)."""
    temp = max(1e-3, float(params.get("temperature", 1.0)))
    z_scaled = _prob_to_logit(raw_prob) / temp
    p_temp = _sigmoid(z_scaled)

    xs: Sequence[float] = params.get("isotonic_x") or ()
    ys: Sequence[float] = params.get("isotonic_y") or ()
    if not xs or len(xs) != len(ys):
        return p_temp

    if p_temp <= xs[0]:
        return float(ys[0])
    if p_temp >= xs[-1]:
        return float(ys[-1])

    idx = bisect.bisect_right(xs, p_temp) - 1
    idx = max(0, min(len(xs) - 2, idx))
    x0, x1 = float(xs[idx]), float(xs[idx + 1])
    y0, y1 = float(ys[idx]), float(ys[idx + 1])
    if x1 <= x0:
        return y1
    alpha = (p_temp - x0) / (x1 - x0)
    return min(1.0, max(0.0, y0 + alpha * (y1 - y0)))


def compute_ece(probs: Sequence[float], labels: Sequence[int], *, n_bins: int = 15) -> float:
    """Compute Expected Calibration Error (ECE) across `n_bins` equal-width bins on `[0, 1]`."""
    n = len(probs)
    if n == 0 or n != len(labels):
        raise ValueError("probs and labels must be non-empty sequences of equal length")

    p_arr = np.asarray(probs, dtype=np.float64)
    y_arr = np.asarray(labels, dtype=np.float64)
    edges = np.linspace(0.0, 1.0, n_bins + 1)
    ece = 0.0
    for b in range(n_bins):
        lo, hi = edges[b], edges[b + 1]
        if b == n_bins - 1:
            mask = (p_arr >= lo) & (p_arr <= hi)
        else:
            mask = (p_arr >= lo) & (p_arr < hi)
        count = int(np.sum(mask))
        if count == 0:
            continue
        avg_conf = float(np.mean(p_arr[mask]))
        avg_acc = float(np.mean(y_arr[mask]))
        ece += (count / n) * abs(avg_acc - avg_conf)
    return float(ece)


def fit_temperature_scaling(raw_probs: np.ndarray, labels: np.ndarray) -> float:
    """1D convex NLL optimization over `log_T` (`gpleiss/temperature_scaling`, MIT)."""
    clipped = np.clip(raw_probs, _EPS, 1.0 - _EPS)
    logits = np.log(clipped / (1.0 - clipped))
    y = labels.astype(np.float64)

    def _nll(log_t: float) -> float:
        inv_t = math.exp(-log_t)
        scaled = logits * inv_t
        # Stable binary cross-entropy from logits: max(z, 0) - z*y + log1p(exp(-|z|))
        loss = np.maximum(scaled, 0.0) - scaled * y + np.log1p(np.exp(-np.abs(scaled)))
        return float(np.mean(loss))

    res = minimize_scalar(_nll, bounds=(-1.5, 2.5), method="bounded")
    return float(math.exp(float(res.x)))


def _compress_isotonic_knots(
    iso: IsotonicRegression,
    *,
    max_knots: int = 16,
) -> tuple[list[float], list[float]]:
    """Compress IsotonicRegression thresholds into strictly increasing compact knots (< 2 KB JSON)."""
    raw_x = np.asarray(iso.X_thresholds_, dtype=np.float64)

    # Ensure endpoints cover [0.0, 1.0] cleanly
    query_x = np.unique(
        np.concatenate(
            [
                np.array([0.0], dtype=np.float64),
                np.quantile(raw_x, np.linspace(0.0, 1.0, max_knots - 2)),
                np.array([1.0], dtype=np.float64),
            ]
        )
    )
    query_y = np.clip(iso.predict(query_x), 0.0, 1.0)

    xs_out: list[float] = []
    ys_out: list[float] = []
    for x_val, y_val in zip(query_x.tolist(), query_y.tolist(), strict=True):
        rx = round(float(x_val), 5)
        ry = round(float(y_val), 5)
        if xs_out and rx <= xs_out[-1]:
            if ry > ys_out[-1]:
                ys_out[-1] = ry
            continue
        if ys_out and ry < ys_out[-1]:
            ry = ys_out[-1]
        xs_out.append(rx)
        ys_out.append(ry)
    return xs_out, ys_out


def clopper_pearson_fdr_upper_bound(
    calibrated_probs: np.ndarray,
    labels: np.ndarray,
    threshold: float,
    *,
    delta: float = 0.01,
) -> float:
    """Exact Clopper-Pearson `(1 - delta)` upper confidence bound on False Discovery Rate."""
    selected = calibrated_probs >= threshold
    n_sel = int(np.sum(selected))
    if n_sel == 0:
        return 1.0
    n_errors = int(np.sum(1 - labels[selected]))
    if n_errors >= n_sel:
        return 1.0
    return float(scipy_beta.ppf(1.0 - delta, n_errors + 1, n_sel - n_errors))


def select_conformal_fdr_threshold(
    calibrated_probs: np.ndarray,
    labels: np.ndarray,
    *,
    target_fdr: float = 0.05,
    confidence_level: float = 0.99,
) -> float:
    """Select smallest probability threshold controlling `FDR <= target_fdr` via MAPIE LTT."""
    max_feasible = max(0.60, float(np.quantile(calibrated_probs, 0.92)))
    q_low = float(np.quantile(calibrated_probs, 0.01))
    min_feasible = min(max_feasible - 0.05, max(0.55, min(0.80, round(q_low - 0.05, 4))))
    grid = np.unique(np.round(np.linspace(min_feasible, max_feasible, 28), 4))
    controller = BinaryClassificationController(
        predict_function=lambda x: np.column_stack([1.0 - np.asarray(x), np.asarray(x)]),
        risk=precision,
        target_level=float(1.0 - target_fdr),
        confidence_level=float(confidence_level),
        list_predict_params=grid,
        fwer_method="bonferroni_holm",
    )
    with warnings.catch_warnings():
        warnings.filterwarnings(
            "ignore",
            message="No predict parameters were found to control the risk.*",
            category=UserWarning,
        )
        warnings.filterwarnings(
            "ignore",
            message="All provided predict_params control the risk.*",
            category=UserWarning,
        )
        controller.calibrate(calibrated_probs, labels)
    if controller.best_predict_param is not None:
        return round(float(controller.best_predict_param), 4)

    # Exact Clopper-Pearson sequence fallback if Bonferroni grid was overly conservative
    delta = (1.0 - confidence_level) / max(1, len(grid))
    for cand in grid:
        if (
            clopper_pearson_fdr_upper_bound(calibrated_probs, labels, float(cand), delta=delta)
            <= target_fdr
        ):
            return round(float(cand), 4)
    return 0.95


def _synthesize_overconfident_extraction_splits(
    *,
    seed: int = 20261224,
) -> tuple[
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
]:
    """Generate deterministic `(temp_split, iso_split, ltt_conformal_split, held_out_test_split)`.

    Models real generative LLM self-reported extraction confidences: raw logits exhibit ~1.85x
    overconfidence amplification + +0.72 positive logit bias on ambiguous multi-person / pleasantry
    utterances, yielding uncalibrated ECE ~0.18 before temperature + isotonic calibration.
    """
    rng = np.random.default_rng(seed)
    n_total = 7200

    # Mixture of ambiguous/venting utterances, medium-clarity notes, and crystal-clear facts
    regime = rng.choice([0, 1, 2], size=n_total, p=[0.24, 0.28, 0.48])
    true_logits = np.where(
        regime == 0,
        rng.normal(-1.15, 0.85, size=n_total),
        np.where(
            regime == 1,
            rng.normal(0.95, 0.85, size=n_total),
            rng.normal(4.45, 0.85, size=n_total),
        ),
    )
    true_probs = 1.0 / (1.0 + np.exp(-true_logits))
    labels = (rng.uniform(0.0, 1.0, size=n_total) < true_probs).astype(np.int64)

    # Generative LLM overconfident self-reported score (`T_mis ~ 1.85` + optimistic shift)
    raw_logits = 1.85 * true_logits + 0.72 + rng.normal(0.0, 0.22, size=n_total)
    raw_probs = np.clip(1.0 / (1.0 + np.exp(-raw_logits)), 1e-4, 1.0 - 1e-4)

    perm = rng.permutation(n_total)
    raw_probs = raw_probs[perm]
    labels = labels[perm]

    return (
        (raw_probs[:1200], labels[:1200]),
        (raw_probs[1200:2600], labels[1200:2600]),
        (raw_probs[2600:5000], labels[2600:5000]),
        (raw_probs[5000:], labels[5000:]),
    )


def load_empirical_calibration_splits(
    jsonl_path: Path,
    *,
    seed: int = 20261224,
) -> tuple[
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
    tuple[np.ndarray, np.ndarray],
]:
    """Load `(raw_prob, label)` JSONL and split off an un-resampled 25% held-out test set."""
    if not jsonl_path.is_file():
        raise FileNotFoundError(f"Empirical calibration JSONL not found: {jsonl_path}")

    probs_list: list[float] = []
    labels_list: list[int] = []
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        obj = json.loads(line)
        if not isinstance(obj, Mapping):
            continue
        rp_raw = obj.get("raw_prob")
        lbl_raw = obj.get("label")
        if (
            isinstance(rp_raw, bool)
            or not isinstance(rp_raw, int | float)
            or isinstance(lbl_raw, bool)
            or not isinstance(lbl_raw, int)
        ):
            continue
        rp = float(rp_raw)
        if not math.isfinite(rp) or not (0.0 < rp < 1.0) or lbl_raw not in (0, 1):
            continue
        probs_list.append(rp)
        labels_list.append(int(lbl_raw))

    n_total = len(probs_list)
    if n_total < 40:
        raise ValueError(
            f"Empirical calibration requires >= 40 valid (raw_prob, label) rows, got {n_total}"
        )

    rng = np.random.default_rng(seed)
    raw_probs = np.asarray(probs_list, dtype=np.float64)
    labels = np.asarray(labels_list, dtype=np.int64)

    # Deterministic stratified 25% held-out test split (100% genuine, un-bootstrapped, un-jittered)
    pos_idx = rng.permutation(np.flatnonzero(labels == 1))
    neg_idx = rng.permutation(np.flatnonzero(labels == 0))
    n_test_target = max(10, round(n_total * 0.25))
    if len(pos_idx) > 0 and len(neg_idx) > 0:
        n_test_pos = round(n_test_target * (len(pos_idx) / n_total))
        if len(pos_idx) > 1:
            n_test_pos = max(1, min(len(pos_idx) - 1, n_test_pos))
        n_test_neg = n_test_target - n_test_pos
        if len(neg_idx) > 1:
            n_test_neg = max(1, min(len(neg_idx) - 1, n_test_neg))
            n_test_pos = max(1, min(len(pos_idx) - 1, n_test_target - n_test_neg))
        test_idx = rng.permutation(np.concatenate([pos_idx[:n_test_pos], neg_idx[:n_test_neg]]))
        fit_idx = rng.permutation(np.concatenate([pos_idx[n_test_pos:], neg_idx[n_test_neg:]]))
    else:
        perm = rng.permutation(n_total)
        test_idx = perm[:n_test_target]
        fit_idx = perm[n_test_target:]

    p_test = raw_probs[test_idx].copy()
    y_test = labels[test_idx].copy()
    p_pool = raw_probs[fit_idx].copy()
    y_pool = labels[fit_idx].copy()

    # Strictly un-duplicated stratified 3-way split (temp ~25% / iso ~30% / ltt ~45%)
    # so MAPIE Clopper-Pearson bounds reflect true finite-sample empirical counts (zero bootstrap inflation).
    pool_pos = rng.permutation(np.flatnonzero(y_pool == 1))
    pool_neg = rng.permutation(np.flatnonzero(y_pool == 0))

    def _split_three(indices: np.ndarray) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        n_idx = len(indices)
        if n_idx == 0:
            empty = np.empty(0, dtype=np.int64)
            return empty, empty, empty
        if n_idx == 1:
            return np.empty(0, dtype=np.int64), np.empty(0, dtype=np.int64), indices
        if n_idx == 2:
            return indices[:1], np.empty(0, dtype=np.int64), indices[1:]
        c1 = max(1, round(n_idx * 0.25))
        c2 = max(c1 + 1, min(n_idx - 1, round(n_idx * 0.55)))
        return indices[:c1], indices[c1:c2], indices[c2:]

    t_pos, i_pos, l_pos = _split_three(pool_pos)
    t_neg, i_neg, l_neg = _split_three(pool_neg)

    temp_idx = rng.permutation(np.concatenate([t_pos, t_neg]))
    iso_idx = rng.permutation(np.concatenate([i_pos, i_neg]))
    ltt_idx = rng.permutation(np.concatenate([l_pos, l_neg]))

    return (
        (p_pool[temp_idx], y_pool[temp_idx]),
        (p_pool[iso_idx], y_pool[iso_idx]),
        (p_pool[ltt_idx], y_pool[ltt_idx]),
        (p_test, y_test),
    )


def _count_valid_empirical_rows(jsonl_path: Path) -> int:
    count = 0
    for raw_line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, Mapping):
            continue
        rp_raw = obj.get("raw_prob")
        lbl_raw = obj.get("label")
        if (
            isinstance(rp_raw, bool)
            or not isinstance(rp_raw, int | float)
            or isinstance(lbl_raw, bool)
            or not isinstance(lbl_raw, int)
        ):
            continue
        rp = float(rp_raw)
        if math.isfinite(rp) and (0.0 < rp < 1.0) and lbl_raw in (0, 1):
            count += 1
    return count


def fit_and_export_calibration(
    *,
    output_path: Path = DEFAULT_CALIBRATION_OUTPUT_PATH,
    empirical_jsonl_path: Path | None = None,
    require_empirical: bool = False,
    target_fdr: float = 0.05,
    confidence_level: float = 0.99,
    seed: int = 20261224,
) -> CalibrationFitReport:
    """Fit post-hoc calibration + MAPIE LTT conformal thresholds and write compact JSON."""
    if not (0.0 < target_fdr < 0.5):
        raise ValueError(f"target_fdr must be in (0, 0.5), got {target_fdr}")
    if not (0.5 < confidence_level < 1.0):
        raise ValueError(f"confidence_level must be in (0.5, 1.0), got {confidence_level}")
    if require_empirical and empirical_jsonl_path is None:
        raise ValueError(
            "Empirical calibration is required (require_empirical=True) but empirical_jsonl_path is None"
        )

    calibration_source: CalibrationSourceLiteral
    n_empirical_samples: int
    if empirical_jsonl_path is not None:
        calibration_source = "empirical_holdout"
        n_empirical_samples = _count_valid_empirical_rows(empirical_jsonl_path)
        (p_temp_fit, y_temp_fit), (p_iso_fit, y_iso_fit), (p_ltt, y_ltt), (p_test, y_test) = (
            load_empirical_calibration_splits(empirical_jsonl_path, seed=seed)
        )
    else:
        calibration_source = "synthetic_prior"
        n_empirical_samples = 0
        (p_temp_fit, y_temp_fit), (p_iso_fit, y_iso_fit), (p_ltt, y_ltt), (p_test, y_test) = (
            _synthesize_overconfident_extraction_splits(seed=seed)
        )

    temperature = round(fit_temperature_scaling(p_temp_fit, y_temp_fit), 5)

    def _apply_temp(arr: np.ndarray) -> np.ndarray:
        clipped = np.clip(arr, _EPS, 1.0 - _EPS)
        z = np.log(clipped / (1.0 - clipped)) / temperature
        return 1.0 / (1.0 + np.exp(-z))

    iso = IsotonicRegression(y_min=0.0, y_max=1.0, out_of_bounds="clip")
    iso_x_in = _apply_temp(p_iso_fit)
    if empirical_jsonl_path is not None:
        # Anchor unpopulated low-confidence tails strictly below empirical support with tiny-weight
        # conservative prior knots (t -> 0.75*t) so unobserved low-confidence inputs (e.g. 0.55)
        # are never linearly inflated into AUTO_COMMIT while empirical support remains untouched.
        min_emp_x = float(np.min(iso_x_in))
        emp_mean_y = float(np.mean(y_iso_fit))
        prior_xs: list[float] = [0.0]
        prior_ys: list[float] = [0.0]
        for raw_t in (0.20, 0.40, 0.60, 0.75):
            xt = float(_apply_temp(np.array([raw_t], dtype=np.float64))[0])
            yt = round(0.75 * raw_t, 5)
            if xt < min_emp_x - 0.03 and yt <= emp_mean_y:
                prior_xs.append(xt)
                prior_ys.append(yt)
        iso_x_aug = np.concatenate([np.asarray(prior_xs, dtype=np.float64), iso_x_in])
        iso_y_aug = np.concatenate(
            [np.asarray(prior_ys, dtype=np.float64), y_iso_fit.astype(np.float64)]
        )
        iso_w_aug = np.concatenate(
            [
                np.full(len(prior_xs), 1e-3, dtype=np.float64),
                np.ones(len(iso_x_in), dtype=np.float64),
            ]
        )
        iso.fit(iso_x_aug, iso_y_aug, sample_weight=iso_w_aug)
    else:
        iso.fit(iso_x_in, y_iso_fit)
    isotonic_x, isotonic_y = _compress_isotonic_knots(iso, max_knots=16)

    partial_params: dict[str, Any] = {
        "temperature": temperature,
        "isotonic_x": isotonic_x,
        "isotonic_y": isotonic_y,
    }

    cal_ltt = np.array(
        [calibrate_probability_from_params(float(p), partial_params) for p in p_ltt],
        dtype=np.float64,
    )

    auto_commit_thr = select_conformal_fdr_threshold(
        cal_ltt,
        y_ltt,
        target_fdr=target_fdr,
        confidence_level=confidence_level,
    )
    relax_fdr = min(0.25, max(target_fdr + 0.07, target_fdr * 2.4))
    hold_thr_cand = select_conformal_fdr_threshold(
        cal_ltt,
        y_ltt,
        target_fdr=relax_fdr,
        confidence_level=confidence_level,
    )
    hold_thr = round(min(hold_thr_cand, max(0.50, auto_commit_thr - 0.06)), 4)

    # Precompute multi-FDR lookup table enforcing non-increasing threshold monotonicity
    thr_002 = select_conformal_fdr_threshold(
        cal_ltt, y_ltt, target_fdr=0.02, confidence_level=confidence_level
    )
    thr_005 = select_conformal_fdr_threshold(
        cal_ltt, y_ltt, target_fdr=0.05, confidence_level=confidence_level
    )
    thr_010 = select_conformal_fdr_threshold(
        cal_ltt, y_ltt, target_fdr=0.10, confidence_level=confidence_level
    )
    thr_005 = min(thr_002, thr_005)
    thr_010 = min(thr_005, thr_010)

    cal_test = [calibrate_probability_from_params(float(p), partial_params) for p in p_test]
    y_test_list = [int(v) for v in y_test.tolist()]
    ece_before = round(compute_ece(p_test.tolist(), y_test_list), 5)
    ece_after = round(compute_ece(cal_test, y_test_list), 5)

    cal_test_arr = np.asarray(cal_test, dtype=np.float64)
    auto_committed = cal_test_arr >= auto_commit_thr
    n_committed = int(np.sum(auto_committed))
    empirical_fdr = (
        float(np.sum(1 - y_test[auto_committed]) / n_committed) if n_committed > 0 else 0.0
    )
    calibrated_at_utc = dt.datetime.now(dt.UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    payload = {
        "version": CALIBRATION_SCHEMA_VERSION,
        "calibration_source": calibration_source,
        "n_empirical_samples": n_empirical_samples,
        "calibrated_at_utc": calibrated_at_utc,
        "temperature": temperature,
        "isotonic_x": isotonic_x,
        "isotonic_y": isotonic_y,
        "conformal_auto_commit_threshold": auto_commit_thr,
        "auto_commit_threshold": auto_commit_thr,
        "conformal_hold_threshold": hold_thr,
        "fdr_thresholds": {
            "0.02": thr_002,
            "0.05": thr_005,
            "0.10": thr_010,
        },
        "ece_before": ece_before,
        "ece_after": ece_after,
        "target_fdr": round(float(target_fdr), 4),
        "confidence_level": round(float(confidence_level), 4),
    }

    output_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2) + "\n"
    if len(serialized.encode("utf-8")) >= 2048:
        raise ValueError("Serialized calibration_params.json exceeded 2 KB compact budget")
    output_path.write_text(serialized, encoding="utf-8")

    return CalibrationFitReport(
        version=CALIBRATION_SCHEMA_VERSION,
        temperature=temperature,
        isotonic_x=isotonic_x,
        isotonic_y=isotonic_y,
        conformal_auto_commit_threshold=auto_commit_thr,
        conformal_hold_threshold=hold_thr,
        ece_before=ece_before,
        ece_after=ece_after,
        target_fdr=float(target_fdr),
        confidence_level=float(confidence_level),
        held_out_empirical_fdr=empirical_fdr,
        held_out_calibrated_probs=cal_test,
        held_out_labels=y_test_list,
        output_path=output_path,
        calibration_source=calibration_source,
        n_empirical_samples=n_empirical_samples,
        calibrated_at_utc=calibrated_at_utc,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Fit post-hoc temperature + isotonic + MAPIE conformal Horvitz thresholds."
    )
    parser.add_argument(
        "--output",
        type=Path,
        default=DEFAULT_CALIBRATION_OUTPUT_PATH,
        help="Destination path for compact calibration_params.json",
    )
    parser.add_argument(
        "--empirical-jsonl",
        type=Path,
        default=None,
        help="Empirical (raw_prob, label) JSONL exported from holdout evaluation (required unless --allow-synthetic-prior)",
    )
    parser.add_argument(
        "--allow-synthetic-prior",
        action="store_true",
        default=False,
        help="Explicitly allow offline synthetic_prior bootstrap when no --empirical-jsonl is provided",
    )
    parser.add_argument("--target-fdr", type=float, default=0.05)
    parser.add_argument("--confidence-level", type=float, default=0.99)
    parser.add_argument("--seed", type=int, default=20261224)
    args = parser.parse_args(argv)

    if args.empirical_jsonl is None and not args.allow_synthetic_prior:
        print(
            "[Calibration] ERROR: Refusing to silently emit synthetic_prior calibration params. "
            "Pass --empirical-jsonl <holdout_pairs.jsonl> for production calibration, or "
            "explicitly opt in with --allow-synthetic-prior for offline bootstrap.",
            file=sys.stderr,
        )
        return 2

    rep = fit_and_export_calibration(
        output_path=args.output,
        empirical_jsonl_path=args.empirical_jsonl,
        require_empirical=(args.empirical_jsonl is not None),
        target_fdr=args.target_fdr,
        confidence_level=args.confidence_level,
        seed=args.seed,
    )
    print(
        f"[Calibration] Wrote {rep.output_path} ({rep.output_path.stat().st_size} B) | "
        f"source={rep.calibration_source} (n={rep.n_empirical_samples}) | "
        f"T={rep.temperature:.4f} | ECE {rep.ece_before:.4f} -> {rep.ece_after:.4f} | "
        f"auto_commit_thr={rep.conformal_auto_commit_threshold:.4f} | "
        f"held_out_FDR={rep.held_out_empirical_fdr:.4f}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
