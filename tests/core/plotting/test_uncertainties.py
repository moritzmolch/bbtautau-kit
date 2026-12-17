"""Unit tests for xyh.core.plotting.uncertainties."""

import numpy as np
import pytest

from xyh.core.plotting.uncertainties import (
    combine_in_quadrature,
    normalization_deviations,
    shift_deviations,
)


def _arr(*values):
    return np.array(values, dtype=float)


class TestShiftDeviations:
    def test_opposite_directions_fill_both_sides(self):
        lower, upper = shift_deviations(
            _arr(10, 10), up=_arr(12, 9), down=_arr(7, 13)
        )
        assert lower.tolist() == [3, 1]
        assert upper.tolist() == [2, 3]

    def test_same_direction_gives_zero_on_other_side(self):
        lower, upper = shift_deviations(
            _arr(10, 10), up=_arr(12, 8), down=_arr(15, 5)
        )
        assert lower.tolist() == [0, 5]
        assert upper.tolist() == [5, 0]

    def test_no_change_gives_zeros(self):
        nominal = _arr(1, 2, 3)
        lower, upper = shift_deviations(nominal, nominal, nominal)
        assert not lower.any()
        assert not upper.any()


class TestNormalizationDeviations:
    def test_symmetric_value(self):
        lower, upper = normalization_deviations(_arr(100, 50), 1.1)
        assert lower == pytest.approx([10, 5])
        assert upper == pytest.approx([10, 5])

    def test_negative_nominal_uses_absolute_value(self):
        lower, upper = normalization_deviations(_arr(-100), 1.1)
        assert lower == pytest.approx([10])
        assert upper == pytest.approx([10])

    def test_asymmetric_pair(self):
        lower, upper = normalization_deviations(_arr(100), (0.9, 1.2))
        assert lower == pytest.approx([10])
        assert upper == pytest.approx([20])

    def test_asymmetric_pair_both_above_one(self):
        lower, upper = normalization_deviations(_arr(100), (1.1, 1.3))
        assert lower == pytest.approx([0])
        assert upper == pytest.approx([30])


class TestCombineInQuadrature:
    def test_sums_lower_and_upper_separately(self):
        lower, upper = combine_in_quadrature(
            [(_arr(3), _arr(0)), (_arr(4), _arr(5))]
        )
        assert lower == pytest.approx([5])
        assert upper == pytest.approx([5])

    def test_accepts_generator(self):
        lower, upper = combine_in_quadrature(
            (_arr(2), _arr(2)) for _ in range(4)
        )
        assert lower == pytest.approx([4])
        assert upper == pytest.approx([4])

    def test_empty_raises(self):
        with pytest.raises(ValueError, match="No uncertainty sources"):
            combine_in_quadrature([])
