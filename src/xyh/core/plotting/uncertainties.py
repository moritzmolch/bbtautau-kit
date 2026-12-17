"""Combination of systematic uncertainties for the control plots.

All functions work on plain numpy arrays. A source of uncertainty is
described by its per-bin ``(lower, upper)`` deviations, both non-negative.
Each source is treated as fully correlated across processes (callers sum the
process histograms per source first) and as uncorrelated to other sources.
"""

from collections.abc import Iterable

import numpy as np

Deviations = tuple[np.ndarray, np.ndarray]


def _sort_deviations(d_a: np.ndarray, d_b: np.ndarray) -> Deviations:
    """Split two signed deviations into non-negative (lower, upper)."""
    upper = np.maximum(np.maximum(d_a, d_b), 0.0)
    lower = -np.minimum(np.minimum(d_a, d_b), 0.0)
    return lower, upper


def shift_deviations(
    nominal: np.ndarray, up: np.ndarray, down: np.ndarray
) -> Deviations:
    """Per-bin deviations of one shape systematic.

    Returns
    -------
    tuple[np.ndarray, np.ndarray]
        ``(lower, upper)``, both >= 0. If both shifts move a bin in the
        same direction, the other deviation is zero.
    """
    nominal, up, down = (
        np.asarray(a, dtype=float) for a in (nominal, up, down)
    )
    return _sort_deviations(up - nominal, down - nominal)


def normalization_deviations(
    nominal: np.ndarray, value: float | tuple[float, float]
) -> Deviations:
    """Per-bin deviations of one normalization (lnN) uncertainty.

    Conventional plotting approximation: a symmetric value ``k`` shifts the
    yield by ``|nominal| * (k - 1)`` in both directions (the exact lnN
    down variation ``nominal * (1 - 1 / k)`` is not used). A pair
    ``(down, up)`` gives the deviations ``nominal * (up - 1)`` and
    ``nominal * (down - 1)``, sorted into lower and upper.
    """
    nominal = np.asarray(nominal, dtype=float)
    if isinstance(value, tuple):
        down, up = value
        return _sort_deviations(nominal * (up - 1.0), nominal * (down - 1.0))
    size = np.abs(nominal) * (float(value) - 1.0)
    return _sort_deviations(size, -size)


def combine_in_quadrature(deviations: Iterable[Deviations]) -> Deviations:
    """Add the sources in quadrature, separately for lower and upper.

    Raises
    ------
    ValueError
        If there is no source.
    """
    sources = list(deviations)
    if not sources:
        raise ValueError("No uncertainty sources to combine")
    lower = np.sqrt(sum(np.square(lo) for lo, _ in sources))
    upper = np.sqrt(sum(np.square(up) for _, up in sources))
    return lower, upper
