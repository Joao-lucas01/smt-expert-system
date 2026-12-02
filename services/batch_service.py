"""Orquestração do ciclo de um lote: ETL → motor determinístico → PostgreSQL.

A análise (`analyze_inspection_files`) é separada da gravação
(`persist_batch`) para que a interface mostre a prévia ao operador antes de
confirmar a importação.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, time
from typing import Any, Optional

import pandas as pd

from config.settings import DEFAULT_PARAM_KEY
from core.engine import RECORD_COLUMNS, BatchAnalysis, SMTDeterministicEngine
from core.ingestion import FileSource, IngestionResult, ingest_inspection_datasets, parse_aoi_recipe_xlsx
from database.connection import session_scope
from database.repositories import (
    AuditRepository,
    BatchRepository,
    DuplicateBatchError,
    ParameterRepository,
    RecipeRepository,
)

__all__ = [
    "BatchPreview",
    "DuplicateBatchError",
    "PersistedBatch",
    "analyze_inspection_files",
    "delete_batch",
    "get_audit_log",
    "get_recipes_table",
    "list_batches_overview",
    "list_recipe_jobs",
    "get_process_parameters",
    "import_inspection_batch",
    "import_recipe",
    "persist_batch",
    "update_process_parameters",
]

_PARAM_FIELDS = ("min_volume_pct", "max_volume_pct", "max_offset_um", "min_height_um")


@dataclass(frozen=True)
class BatchPreview:
    ingestion: IngestionResult
    analysis: BatchAnalysis
    parameters: dict[str, float]
    job_name: Optional[str]
    duplicate_of: Optional[str]

    @property
    def is_duplicate(self) -> bool:
        return self.duplicate_of is not None


@dataclass(frozen=True)
class PersistedBatch:
    batch_id: int
    batch_code: str
    records_saved: int


# --------------------------------------------------------------------------- #
# Parâmetros de processo
# --------------------------------------------------------------------------- #
def get_process_parameters() -> dict[str, float]:
    with session_scope() as session:
        params = ParameterRepository(session).get_or_create()
        return {field: float(getattr(params, field)) for field in _PARAM_FIELDS}


def update_process_parameters(updated_by: str, **values: float) -> dict[str, float]:
    with session_scope() as session:
        params = ParameterRepository(session).update(updated_by, DEFAULT_PARAM_KEY, **values)
        AuditRepository(session).log(updated_by, "UPDATE_PARAMETERS", repr(values))
        return {field: float(getattr(params, field)) for field in _PARAM_FIELDS}


def _engine_from(parameters: dict[str, float]) -> SMTDeterministicEngine:
    return SMTDeterministicEngine(
        min_vol=parameters["min_volume_pct"],
        max_vol=parameters["max_volume_pct"],
        max_offset_um=parameters["max_offset_um"],
        min_height_um=parameters["min_height_um"],
    )


# --------------------------------------------------------------------------- #
# Lotes
# --------------------------------------------------------------------------- #
def analyze_inspection_files(
    spi_source: FileSource,
    aoi_source: FileSource,
    spi_filename: Optional[str] = None,
    aoi_filename: Optional[str] = None,
    job_name: Optional[str] = None,
) -> BatchPreview:
    """Executa ETL + diagnóstico sem gravar. Indica se o par já foi importado."""
    ingestion = ingest_inspection_datasets(spi_source, aoi_source, spi_filename, aoi_filename)
    effective_job = job_name or ingestion.report.job_name

    with session_scope() as session:
        params = ParameterRepository(session).get_or_create()
        parameters = {field: float(getattr(params, field)) for field in _PARAM_FIELDS}
        recipe_df = RecipeRepository(session).get_recipe_frame(effective_job)
        existing = BatchRepository(session).get_by_hash(ingestion.report.file_hash)
        duplicate_of = existing.batch_code if existing else None

    analysis = _engine_from(parameters).analyze_batch(ingestion, recipe_df)
    return BatchPreview(
        ingestion=ingestion,
        analysis=analysis,
        parameters=parameters,
        job_name=effective_job,
        duplicate_of=duplicate_of,
    )


def _slug(text: Optional[str]) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9]+", "-", text or "").strip("-").upper()
    return cleaned[:24] or "LOTE"


def _records_for_db(records: pd.DataFrame, fallback: datetime) -> list[dict[str, Any]]:
    frame = records[list(RECORD_COLUMNS)].copy()
    inspected = pd.to_datetime(frame["inspected_at"]).fillna(pd.Timestamp(fallback))
    frame = frame.astype(object).where(frame.notna(), None)
    frame["inspected_at"] = [ts.to_pydatetime() for ts in inspected]
    frame["worst_pad_no"] = frame["worst_pad_no"].map(lambda v: None if v is None else str(v)[:32])
    return frame.to_dict(orient="records")  # type: ignore[return-value]


def _optional_float(value: Optional[float]) -> Optional[float]:
    return None if value is None or pd.isna(value) else float(value)


def persist_batch(
    preview: BatchPreview,
    imported_by: str,
    line_name: Optional[str] = None,
    shift: Optional[str] = None,
    inspected_date: Optional[date] = None,
) -> PersistedBatch:
    """Grava lote + diagnósticos numa única transação.

    Levanta `DuplicateBatchError` se o SHA-256 do par SPI+AOI já existir.
    """
    report = preview.ingestion.report
    stats = preview.analysis.statistics
    batch_date = inspected_date or report.inspected_date or date.today()
    batch_code = f"{_slug(preview.job_name)}-{batch_date:%Y%m%d}-{report.file_hash[:12].upper()}"

    batch_fields: dict[str, Any] = {
        "batch_code": batch_code,
        "job_name": preview.job_name,
        "line_name": line_name or report.line_name,
        "shift": shift or report.shift,
        "inspected_date": batch_date,
        "imported_by": imported_by,
        "spi_filename": preview.ingestion.spi_filename,
        "aoi_filename": preview.ingestion.aoi_filename,
        "file_hash": report.file_hash,
        "total_boards": stats.total_boards,
        "total_spi_pads": stats.total_opportunities,
        "total_aoi_raw": report.aoi_rows_read,
        "false_calls_filtered": report.aoi_false_calls_filtered,
        "total_real_defects": stats.total_real_defects,
        "spi_volume_mean": _optional_float(stats.spi_volume_mean),
        "spi_volume_std": _optional_float(stats.spi_volume_std),
        "defect_ppm": stats.defect_ppm,
        "false_call_ppm": stats.false_call_ppm,
        "first_pass_yield_pct": stats.first_pass_yield_pct,
        "execution_time_ms": float(preview.analysis.execution_time_ms),
    }
    records = _records_for_db(preview.analysis.records, datetime.combine(batch_date, time.min))

    with session_scope() as session:
        batch = BatchRepository(session).create_with_records(batch_fields, records)
        AuditRepository(session).log(
            imported_by,
            "IMPORT_BATCH",
            f"{batch_code}: {len(records)} diagnósticos, {report.aoi_false_calls_filtered} falsos chamados",
        )
        return PersistedBatch(batch_id=batch.id, batch_code=batch_code, records_saved=len(records))


def import_inspection_batch(
    spi_source: FileSource,
    aoi_source: FileSource,
    imported_by: str,
    spi_filename: Optional[str] = None,
    aoi_filename: Optional[str] = None,
    job_name: Optional[str] = None,
    line_name: Optional[str] = None,
    shift: Optional[str] = None,
    inspected_date: Optional[date] = None,
) -> tuple[BatchPreview, PersistedBatch]:
    """Atalho: analisa e persiste em sequência."""
    preview = analyze_inspection_files(spi_source, aoi_source, spi_filename, aoi_filename, job_name)
    if preview.duplicate_of:
        raise DuplicateBatchError(preview.ingestion.report.file_hash, preview.duplicate_of)
    return preview, persist_batch(preview, imported_by, line_name, shift, inspected_date)


def delete_batch(batch_id: int, username: str) -> bool:
    with session_scope() as session:
        deleted = BatchRepository(session).delete(batch_id)
        if deleted:
            AuditRepository(session).log(username, "DELETE_BATCH", f"batch_id={batch_id}")
        return deleted


# --------------------------------------------------------------------------- #
# Receitas (cobertura AOI)
# --------------------------------------------------------------------------- #
def import_recipe(file_source: FileSource, uploaded_by: str, filename: Optional[str] = None) -> dict[str, Any]:
    recipe = parse_aoi_recipe_xlsx(file_source, filename)
    with session_scope() as session:
        inserted, updated = RecipeRepository(session).upsert_recipe(recipe.job_name, recipe.records())
        AuditRepository(session).log(
            uploaded_by, "IMPORT_RECIPE", f"{recipe.job_name}: +{inserted} / ~{updated} componentes"
        )
    return {
        "job_name": recipe.job_name,
        "rows_read": recipe.rows_read,
        "body_rows": recipe.body_rows,
        "inserted": inserted,
        "updated": updated,
    }


def list_recipe_jobs() -> list[str]:
    with session_scope() as session:
        return RecipeRepository(session).list_jobs()


def get_recipes_table(job_name: Optional[str] = None) -> pd.DataFrame:
    with session_scope() as session:
        return RecipeRepository(session).recipes_frame(job_name)


# --------------------------------------------------------------------------- #
# Auditoria
# --------------------------------------------------------------------------- #
def list_batches_overview() -> pd.DataFrame:
    with session_scope() as session:
        return BatchRepository(session).batches_overview_frame()


def get_audit_log(limit: int = 200) -> pd.DataFrame:
    with session_scope() as session:
        return AuditRepository(session).recent_frame(limit)
