"""Zero-dependency pure-stdlib runtime confidence calibrator (`<2 µs` Horvitz conformal gate)."""

from __future__ import annotations

import bisect
import json
import math
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

_DEFAULT_PARAMS_PATH = Path(__file__).with_name("calibration_params.json")


class RuntimeConfidenceCalibrator:
    """Fast `math`/`bisect` reader for offline-fitted temperature, isotonic & LTT conformal params."""

    __slots__ = (
        "_default_threshold",
        "_fdr_pairs",
        "_has_loaded_params",
        "_hold_threshold",
        "_temperature",
        "_xs",
        "_ys",
    )

    def __init__(
        self,
        params_path: Path | str | None = None,
        *,
        params: Mapping[str, Any] | None = None,
    ) -> None:
        data: Mapping[str, Any] = (
            params if params is not None else self._load_json(params_path or _DEFAULT_PARAMS_PATH)
        )
        self._has_loaded_params = bool(data)
        log_t = data.get("log_temperature", data.get("log_t"))
        raw_t = float(data.get("temperature", math.exp(float(log_t)) if log_t is not None else 1.0))
        self._temperature = raw_t if raw_t > 1e-4 else 1.0

        xs = [float(v) for v in (data.get("x_thresholds") or data.get("isotonic_x") or ())]
        ys = [float(v) for v in (data.get("y_thresholds") or data.get("isotonic_y") or ())]
        has_knots = len(xs) >= 2 and len(xs) == len(ys)
        self._xs: tuple[float, ...] = tuple(xs) if has_knots else ()
        self._ys: tuple[float, ...] = tuple(ys) if has_knots else ()

        self._default_threshold = float(
            data.get(
                "conformal_auto_commit_threshold",
                data.get("conformal_threshold", data.get("auto_commit_threshold", 0.85)),
            )
        )
        raw_hold = data.get("conformal_hold_threshold")
        self._hold_threshold: float | None = float(raw_hold) if raw_hold is not None else None
        raw_fdr = data.get("fdr_thresholds")
        pairs = (
            sorted((float(k), float(v)) for k, v in raw_fdr.items())
            if isinstance(raw_fdr, Mapping)
            else []
        )
        self._fdr_pairs: tuple[tuple[float, float], ...] = tuple(pairs)

    @property
    def has_fitted_params(self) -> bool:
        return self._has_loaded_params

    @staticmethod
    def _load_json(path: Path | str) -> dict[str, Any]:
        p = Path(path)
        if not p.is_file():
            return {}
        try:
            loaded = json.loads(p.read_text(encoding="utf-8"))
            return loaded if isinstance(loaded, dict) else {}
        except Exception:
            return {}

    def calibrate(self, raw_prob: float) -> float:
        p = min(1.0, max(0.0, float(raw_prob)))
        if self._temperature != 1.0 and (0.0 < p < 1.0 or self._xs):
            clamped = min(1.0 - 1e-6, max(1e-6, p))
            logit = math.log(clamped / (1.0 - clamped))
            p = 1.0 / (1.0 + math.exp(-logit / self._temperature))
        if not self._xs:
            return p
        idx = bisect.bisect_right(self._xs, p)
        if idx <= 0:
            return self._ys[0]
        if idx >= len(self._xs):
            return self._ys[-1]
        x0, x1 = self._xs[idx - 1], self._xs[idx]
        y0, y1 = self._ys[idx - 1], self._ys[idx]
        span = x1 - x0
        return y1 if span <= 1e-12 else min(1.0, max(0.0, y0 + ((p - x0) / span) * (y1 - y0)))

    def hold_threshold(self, fallback: float = 0.80) -> float:
        return self._hold_threshold if self._hold_threshold is not None else float(fallback)

    def threshold_for_fdr(self, target_fdr: float = 0.05) -> float:
        alpha = min(0.5, max(1e-4, float(target_fdr)))
        for fdr_key, thresh in self._fdr_pairs:
            if alpha >= fdr_key - 1e-9:
                result = thresh
            else:
                break
        else:
            if self._fdr_pairs:
                return self._fdr_pairs[-1][1]
            return min(0.99, max(0.50, self._default_threshold + (0.05 - alpha)))
        return result if alpha >= self._fdr_pairs[0][0] - 1e-9 else self._fdr_pairs[0][1]

    def should_auto_commit(self, raw_prob: float, *, target_fdr: float = 0.05) -> bool:
        return self.calibrate(raw_prob) >= self.threshold_for_fdr(target_fdr)


def compute_ece(probs: Sequence[float], labels: Sequence[int], *, n_bins: int = 15) -> float:
    """Compute Expected Calibration Error across `n_bins` equal-width confidence bins."""
    n = len(probs)
    if n == 0 or n != len(labels) or n_bins <= 0:
        return 0.0
    bin_counts = [0] * n_bins
    bin_prob_sums = [0.0] * n_bins
    bin_correct_sums = [0.0] * n_bins
    for prob, label in zip(probs, labels, strict=True):
        p = min(1.0, max(0.0, float(prob)))
        b = min(n_bins - 1, int(p * n_bins))
        bin_counts[b] += 1
        bin_prob_sums[b] += p
        bin_correct_sums[b] += 1.0 if int(label) > 0 else 0.0
    return sum(
        abs(bin_correct_sums[b] - bin_prob_sums[b]) / n for b in range(n_bins) if bin_counts[b] > 0
    )
