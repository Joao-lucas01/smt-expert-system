from datetime import date
from io import StringIO

import pytest

from services import history_service
from services.batch_service import import_inspection_batch
from services.history_service import AnalyticsFilter
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV


def _seed_two_days():
    import_inspection_batch(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana")
    spi_day2 = SAKI_SPI_CSV.replace("2026-11-30", "2026-12-01").replace("SMT-01", "SMT-02")
    aoi_day2 = KOHYOUNG_AOI_CSV.replace("2026-11-30", "2026-12-01").replace("SMT-01", "SMT-02")
    import_inspection_batch(StringIO(spi_day2), StringIO(aoi_day2), imported_by="ana")


def test_empty_database_returns_empty_report():
    report = history_service.build_analytics_report(AnalyticsFilter())
    assert report.is_empty
    assert report.daily_series.empty
    assert report.root_cause_pareto.empty
    assert report.kpis.first_pass_yield_pct == 100.0


def test_period_kpis_aggregate_batches():
    _seed_two_days()
    kpis = history_service.get_period_kpis(AnalyticsFilter())
    assert kpis.batches == 2
    assert kpis.boards == 8
    assert kpis.defective_boards == 6
    assert kpis.opportunities == 16
    assert kpis.real_defects == 10
    assert kpis.false_calls == 4
    assert kpis.first_pass_yield_pct == pytest.approx(25.0)
    assert kpis.defect_ppm == pytest.approx(10 / 16 * 1e6)
    assert kpis.false_call_rate_pct == pytest.approx(4 / 14 * 100, abs=1e-3)


def test_date_range_filter():
    _seed_two_days()
    flt = AnalyticsFilter(start_date=date(2026, 12, 1), end_date=date(2026, 12, 1))
    assert history_service.get_period_kpis(flt).batches == 1
    detail = history_service.get_detail_table(flt)
    assert len(detail) == 5
    assert set(detail["Linha"]) == {"SMT-02"}


def test_line_and_record_filters():
    _seed_two_days()
    by_line = AnalyticsFilter(line_name="SMT-01")
    assert history_service.get_period_kpis(by_line).batches == 1

    flt = AnalyticsFilter(culprit_machine=["IMPRESSORA DE PASTA (STENCIL PRINTER)"], ref_des="R1")
    raw = history_service.get_detail_table(flt, display=False)
    assert len(raw) == 2
    assert set(raw["rule_code"]) == {"R01_SUBDEPOSICAO"}
    assert history_service.get_detail_table(AnalyticsFilter(severity="Crítica"), display=False)["severity"].eq("Crítica").all()


def test_daily_series_and_severity():
    _seed_two_days()
    report = history_service.build_analytics_report(AnalyticsFilter())
    series = report.daily_series
    assert [str(d) for d in series["date"]] == ["2026-11-30", "2026-12-01"]
    assert list(series["real_defects"]) == [5, 5]
    assert list(series["defective_boards"]) == [3, 3]
    assert list(series["first_pass_yield_pct"]) == pytest.approx([25.0, 25.0])

    severity = report.daily_severity
    assert list(severity.columns) == ["date", "Crítica", "Alta", "Média", "Baixa"]
    assert severity["Crítica"].tolist() == [2, 2]


def test_paretos_and_spi_statistics():
    _seed_two_days()
    report = history_service.build_analytics_report(AnalyticsFilter())
    top = report.root_cause_pareto.iloc[0]
    assert top["category"] == "IMPRESSORA DE PASTA (STENCIL PRINTER)"
    assert top["count"] == 6
    assert report.component_pareto["count"].sum() == 10

    spi = report.spi_volume_by_batch
    assert len(spi) == 2
    assert spi["spi_volume_cv_pct"].notna().all()
    assert report.spi_control_limits["center"] == pytest.approx(spi["spi_volume_mean"].mean())


def test_filter_options():
    _seed_two_days()
    options = history_service.get_filter_options()
    assert options["line_name"] == ["SMT-01", "SMT-02"]
    assert options["job_name"] == ["JOB-A"]
