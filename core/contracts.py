"""Contratos de dados (objetos imutáveis) trocados entre ETL, motor e serviços."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date
from typing import Any, Optional


@dataclass(frozen=True)
class RuleOutcome:
    """Resultado de uma regra do sistema especialista para um defeito."""

    rule_code: str
    culprit_machine: str
    severity: str
    action_detail: str


@dataclass(frozen=True)
class ETLReport:
    """Métricas de coleta e limpeza (Etapas 1 e 2 do ciclo de Ciência de Dados)."""

    file_hash: str
    spi_rows_read: int
    spi_invalid_rows_dropped: int
    spi_components: int
    spi_pads_aggregated: int
    spi_has_pad_granularity: bool
    aoi_rows_read: int
    aoi_invalid_rows_dropped: int
    aoi_false_calls_filtered: int
    aoi_non_defect_rows: int
    aoi_real_defects: int
    total_boards: int
    job_name: Optional[str] = None
    line_name: Optional[str] = None
    inspected_date: Optional[date] = None
    shift: Optional[str] = None
    warnings: tuple[str, ...] = field(default_factory=tuple)

    @property
    def valid_records(self) -> int:
        """Defeitos reais aptos ao diagnóstico de causa raiz."""
        return self.aoi_real_defects

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["valid_records"] = self.valid_records
        return data


@dataclass(frozen=True)
class BatchStatistics:
    """Indicadores estatísticos de qualidade de um lote."""

    total_boards: int
    defective_boards: int
    total_opportunities: int
    total_real_defects: int
    false_calls: int
    first_pass_yield_pct: float
    defect_ppm: float
    false_call_ppm: float
    spi_volume_mean: Optional[float]
    spi_volume_std: Optional[float]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)
