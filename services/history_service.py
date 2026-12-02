"""Analytics & Séries Temporais sobre dados reais persistidos.

Consulta exclusivamente `inspection_batches` e `diagnostic_records` no
PostgreSQL (EDA, Estatística e Visualização do ciclo de Ciência de Dados).

Convenção de filtros: KPIs de produção (placas, oportunidades, FPY, PPM)
são agregados por lote e respeitam período/linha/job; Paretos, séries de
severidade e a tabela detalhada também respeitam os filtros de registro
(máquina culpada, severidade, RefDes).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import date
from typing import Any, Optional

import numpy as np
import pandas as pd
from sqlalchemy.orm import Session

from core.engine import SEVERITY_ORDER, to_display_frame
from core.statistics import control_limits, first_pass_yield, pareto_table, safe_ppm
from database.connection import session_scope
from database.repositories import AnalyticsFilter, AnalyticsRepository, BatchRepository

__all__ = [
    "AnalyticsFilter",
    "AnalyticsReport",
    "PeriodKPIs",
    "build_analytics_report",
    "count_batches",
    "get_component_pareto",
    "get_cross_counts",
    "get_daily_series",
    "get_date_bounds",
    "get_detail_table",
    "get_filter_options",
    "get_period_kpis",
    "get_root_cause_pareto",
    "get_spi_volume_by_batch",
]


@dataclass(frozen=True)
class PeriodKPIs:
    batches: int
    boards: int
    defective_boards: int
    opportunities: int
    aoi_raw_calls: int
    false_calls: int
    real_defects: int
    first_pass_yield_pct: float
    defect_ppm: float
    false_call_ppm: float
    false_call_rate_pct: float
    filtered_records: int

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AnalyticsReport:
    filters: AnalyticsFilter
    kpis: PeriodKPIs
    daily_series: pd.DataFrame
    daily_severity: pd.DataFrame
    root_cause_pareto: pd.DataFrame
    component_pareto: pd.DataFrame
    spi_volume_by_batch: pd.DataFrame
    spi_control_limits: dict[str, Optional[float]]
    detail_table: pd.DataFrame

    @property
    def is_empty(self) -> bool:
        return self.kpis.batches == 0


# --------------------------------------------------------------------------- #
# Cálculos (recebem o repositório para compartilhar a mesma sessão)
# --------------------------------------------------------------------------- #
def _kpis(repo: AnalyticsRepository, filters: AnalyticsFilter) -> PeriodKPIs:
    totals = repo.batch_totals(filters)
    boards = int(totals["boards"])
    defective = repo.defective_boards_count(filters)
    pads = int(totals["pads"])
    false_calls = int(totals["false_calls"])
    real = int(totals["real_defects"])
    filtered = int(repo.count_by("severity", filters)["count"].sum()) if totals["batches"] else 0
    flagged = false_calls + real
    return PeriodKPIs(
        batches=int(totals["batches"]),
        boards=boards,
        defective_boards=defective,
        opportunities=pads,
        aoi_raw_calls=int(totals["aoi_raw"]),
        false_calls=false_calls,
        real_defects=real,
        first_pass_yield_pct=round(first_pass_yield(boards, defective), 4),
        defect_ppm=round(safe_ppm(real, pads), 2),
        false_call_ppm=round(safe_ppm(false_calls, pads), 2),
        false_call_rate_pct=round(false_calls / flagged * 100.0, 4) if flagged else 0.0,
        filtered_records=filtered,
    )


def _daily_series(repo: AnalyticsRepository, filters: AnalyticsFilter) -> pd.DataFrame:
    columns = ["date", "batches", "boards", "pads", "false_calls", "real_defects",
               "defective_boards", "first_pass_yield_pct", "defect_ppm", "false_call_ppm"]
    daily = repo.daily_batch_series(filters)
    if daily.empty:
        return pd.DataFrame(columns=columns)

    daily["date"] = pd.to_datetime(daily["date"]).dt.date
    defective = repo.daily_defective_boards(filters)
    if not defective.empty:
        defective["date"] = pd.to_datetime(defective["date"]).dt.date
        daily = daily.merge(defective, on="date", how="left")
    else:
        daily["defective_boards"] = 0

    numeric = ["batches", "boards", "pads", "false_calls", "real_defects", "defective_boards"]
    daily[numeric] = daily[numeric].fillna(0).astype(int)
    boards = daily["boards"].replace(0, np.nan)
    pads = daily["pads"].replace(0, np.nan)
    daily["first_pass_yield_pct"] = ((boards - daily["defective_boards"]) / boards * 100).fillna(100.0)
    daily["defect_ppm"] = (daily["real_defects"] / pads * 1_000_000).fillna(0.0)
    daily["false_call_ppm"] = (daily["false_calls"] / pads * 1_000_000).fillna(0.0)
    return daily[columns].sort_values("date").reset_index(drop=True)


def _daily_severity(repo: AnalyticsRepository, filters: AnalyticsFilter) -> pd.DataFrame:
    counts = repo.daily_counts_by("severity", filters)
    if counts.empty:
        return pd.DataFrame(columns=["date", *SEVERITY_ORDER])
    pivot = counts.pivot_table(index="date", columns="category", values="count", aggfunc="sum", fill_value=0)
    pivot = pivot.reindex(columns=list(SEVERITY_ORDER), fill_value=0).astype(int)
    return pivot.reset_index().rename_axis(columns=None)


def _spi_by_batch(repo: AnalyticsRepository, filters: AnalyticsFilter) -> pd.DataFrame:
    batches = repo.batches_frame(filters)
    columns = ["batch_code", "inspected_date", "line_name", "job_name",
               "spi_volume_mean", "spi_volume_std", "spi_volume_cv_pct", "total_spi_pads"]
    if batches.empty:
        return pd.DataFrame(columns=columns)
    mean = pd.to_numeric(batches["spi_volume_mean"], errors="coerce")
    std = pd.to_numeric(batches["spi_volume_std"], errors="coerce")
    batches["spi_volume_cv_pct"] = (std / mean.replace(0, np.nan) * 100).round(4)
    return batches[columns].reset_index(drop=True)


# --------------------------------------------------------------------------- #
# API pública
# --------------------------------------------------------------------------- #
def get_period_kpis(filters: AnalyticsFilter) -> PeriodKPIs:
    with session_scope() as session:
        return _kpis(AnalyticsRepository(session), filters)


def get_daily_series(filters: AnalyticsFilter) -> pd.DataFrame:
    with session_scope() as session:
        return _daily_series(AnalyticsRepository(session), filters)


def get_root_cause_pareto(filters: AnalyticsFilter) -> pd.DataFrame:
    with session_scope() as session:
        return pareto_table(AnalyticsRepository(session).count_by("culprit_machine", filters))


def get_component_pareto(filters: AnalyticsFilter) -> pd.DataFrame:
    with session_scope() as session:
        return pareto_table(AnalyticsRepository(session).count_by("ref_des", filters))


def get_spi_volume_by_batch(filters: AnalyticsFilter) -> pd.DataFrame:
    with session_scope() as session:
        return _spi_by_batch(AnalyticsRepository(session), filters)


def get_detail_table(filters: AnalyticsFilter, limit: Optional[int] = 5000, display: bool = True) -> pd.DataFrame:
    with session_scope() as session:
        records = AnalyticsRepository(session).records_frame(filters, limit=limit)
    return _detail(records, display)


def _detail(records: pd.DataFrame, display: bool) -> pd.DataFrame:
    if not display:
        return records
    if records.empty:
        return pd.DataFrame(columns=["Data", "Lote", "Linha", "Máquina Culpada", "Severidade"])
    table = to_display_frame(records)
    table.insert(1, "Lote", records["batch_code"].to_numpy())
    table.insert(2, "Linha", records["line_name"].to_numpy())
    return table


def get_cross_counts(filters: AnalyticsFilter, row_column: str, col_column: str) -> pd.DataFrame:
    """Contagens cruzadas (colunas row, col, count) respeitando todos os filtros."""
    with session_scope() as session:
        return AnalyticsRepository(session).cross_counts(row_column, col_column, filters)


def get_date_bounds() -> tuple[Optional[date], Optional[date]]:
    """Intervalo real de datas de inspeção gravadas (inicializa os filtros de período)."""
    with session_scope() as session:
        return AnalyticsRepository(session).date_bounds()


def count_batches() -> int:
    with session_scope() as session:
        return BatchRepository(session).count()


def get_filter_options() -> dict[str, list[str]]:
    with session_scope() as session:
        repo = AnalyticsRepository(session)
        return {name: repo.distinct_values(name) for name in ("line_name", "job_name", "culprit_machine", "severity")}


def build_analytics_report(
    filters: AnalyticsFilter, detail_limit: Optional[int] = 5000, session: Optional[Session] = None
) -> AnalyticsReport:
    """Monta o relatório analítico completo do período numa única sessão."""
    if session is None:
        with session_scope() as own_session:
            return build_analytics_report(filters, detail_limit, own_session)

    repo = AnalyticsRepository(session)
    spi = _spi_by_batch(repo, filters)
    return AnalyticsReport(
        filters=filters,
        kpis=_kpis(repo, filters),
        daily_series=_daily_series(repo, filters),
        daily_severity=_daily_severity(repo, filters),
        root_cause_pareto=pareto_table(repo.count_by("culprit_machine", filters)),
        component_pareto=pareto_table(repo.count_by("ref_des", filters)),
        spi_volume_by_batch=spi,
        spi_control_limits=control_limits(spi["spi_volume_mean"]),
        detail_table=_detail(repo.records_frame(filters, limit=detail_limit), display=True),
    )
