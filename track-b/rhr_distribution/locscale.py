"""Location-scale forecasts with an empirical residual shape: baseline B2 and form D4 (PROTOCOL.md section 4).

The predictive CDF of ``delta`` is ``F(x) = G((x - mu) / (s * sigma))`` where ``G`` is the empirical CDF of the
standardised training residuals ``z = (delta - mu) / sigma``. ``G`` is piecewise linear between plotting positions
``(i + 0.5) / n`` so that the discretised class probabilities are smooth; it is 0 / 1 beyond the extreme residuals.
"""
from __future__ import annotations

import numpy as np

from . import bins

SCALE_MULTIPLIERS = (0.8, 0.9, 1.0, 1.1, 1.2, 1.3, 1.5)


class ResidualShape:
    """Empirical CDF ``G`` of standardised residuals (fitted on the fitting rows only)."""

    def __init__(self, z):
        z = np.sort(np.asarray(z, dtype=float))
        z = z[np.isfinite(z)]
        if len(z) < 2:
            raise ValueError("need at least two finite residuals")
        self.z_ = z
        self.positions_ = (np.arange(len(z)) + 0.5) / len(z)

    def cdf(self, x) -> np.ndarray:
        return np.interp(x, self.z_, self.positions_, left=0.0, right=1.0)


def proba_from_location_scale(mu, sigma, offset, shape: ResidualShape, multiplier: float = 1.0) -> np.ndarray:
    """Class probabilities of ``F(x) = G((x - mu) / (multiplier * sigma))`` discretised on the class edges."""
    mu, sigma = np.asarray(mu, dtype=float), np.asarray(sigma, dtype=float)
    if (sigma <= 0).any() or not np.isfinite(sigma).all() or not np.isfinite(mu).all():
        raise ValueError("location and scale must be finite and the scale positive")
    x = bins.edge_points(offset)
    standardised = (x - mu[:, None]) / (multiplier * sigma[:, None])
    return bins.proba_from_edge_cdf(shape.cdf(standardised))


class LinearLocationScale:
    """B2: ``mu = alpha + beta * dev0`` (OLS on the fitting rows), ``sigma`` = the 28-day MAD scale of Wave 3."""

    def __init__(self):
        self.alpha_ = self.beta_ = None

    def fit(self, dev0, delta, scale):
        dev0, delta, scale = (np.asarray(v, dtype=float) for v in (dev0, delta, scale))
        keep = np.isfinite(dev0) & np.isfinite(delta) & np.isfinite(scale) & (scale > 0)
        design = np.column_stack([np.ones(keep.sum()), dev0[keep]])
        coefficients, *_ = np.linalg.lstsq(design, delta[keep], rcond=None)
        self.alpha_, self.beta_ = float(coefficients[0]), float(coefficients[1])
        self.shape_ = ResidualShape((delta[keep] - self.mu(dev0[keep])) / scale[keep])
        return self

    def mu(self, dev0) -> np.ndarray:
        return self.alpha_ + self.beta_ * np.asarray(dev0, dtype=float)

    def predict(self, dev0, scale, offset, multiplier: float = 1.0) -> np.ndarray:
        return proba_from_location_scale(self.mu(dev0), np.asarray(scale, dtype=float), offset, self.shape_, multiplier)
