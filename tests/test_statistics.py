import pandas as pd
import pytest

from core.statistics import control_limits, describe_volume, first_pass_yield, pareto_table, safe_ppm


def test_first_pass_yield():
    assert first_pass_yield(100, 5) == pytest.approx(95.0)
    assert first_pass_yield(0, 0) == 100.0


def test_safe_ppm():
    assert safe_ppm(3, 1_000) == pytest.approx(3_000.0)
    assert safe_ppm(3, 0) == 0.0


def test_describe_volume_ignores_nan():
    mean, std = describe_volume(pd.Series([90.0, 110.0, None]))
    assert mean == pytest.approx(100.0)
    assert std == pytest.approx(pd.Series([90.0, 110.0]).std())
    assert describe_volume(pd.Series([], dtype=float)) == (None, None)


class TestParetoTable:
    def test_from_occurrences_marks_vital_few(self):
        series = pd.Series(["A"] * 6 + ["B"] * 2 + ["C"] + ["D"])
        table = pareto_table(series)
        assert list(table["category"]) == ["A", "B", "C", "D"]
        assert list(table["cum_pct"]) == pytest.approx([60.0, 80.0, 90.0, 100.0])
        # A (0→60) e B (60→80) são as "poucas vitais"; C começa já em 80%.
        assert list(table["vital_few"]) == [True, True, False, False]

    def test_category_crossing_threshold_is_included(self):
        table = pareto_table(pd.Series(["A"] * 7 + ["B"] * 2 + ["C"]))
        assert list(table["vital_few"]) == [True, True, False]

    def test_from_counts_frame(self):
        frame = pd.DataFrame({"category": ["X", "Y"], "count": [1, 3]})
        table = pareto_table(frame)
        assert list(table["category"]) == ["Y", "X"]

    def test_empty(self):
        assert pareto_table(pd.Series([], dtype=str)).empty


def test_control_limits():
    limits = control_limits(pd.Series([100.0, 102.0, 98.0]))
    assert limits["center"] == pytest.approx(100.0)
    assert limits["ucl"] == pytest.approx(100.0 + 3 * 2.0)
    assert limits["lcl"] == pytest.approx(100.0 - 3 * 2.0)
    assert control_limits(pd.Series([], dtype=float))["center"] is None
