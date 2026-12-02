"""Repositórios: única camada que conhece SQL/ORM.

Cada repositório recebe uma `Session` (unidade de trabalho controlada pelo
chamador via `database.connection.session_scope`) e expõe operações de
domínio. As consultas analíticas retornam `pandas.DataFrame` para alimentar
diretamente EDA, estatística e visualização.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from typing import Any, Optional, TypeVar, Union

import pandas as pd
from sqlalchemy import Select, delete, func, insert, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from config.settings import DEFAULT_PARAM_KEY
from database.models import (
    AuditLog,
    BoardRecipe,
    DiagnosticRecord,
    InspectionBatch,
    ProcessParameter,
    TechnicalManual,
    User,
)

FilterValue = Union[None, str, Sequence[str]]
# Tipo genérico de SELECT: preserva o tipo concreto (colunas) ao encadear .where().
_Stmt = TypeVar("_Stmt", bound=Select)  # type: ignore[type-arg]


class DuplicateBatchError(Exception):
    """O par de arquivos SPI+AOI (mesmo SHA-256) já foi importado."""

    def __init__(self, file_hash: str, existing_batch_code: Optional[str] = None):
        self.file_hash = file_hash
        self.existing_batch_code = existing_batch_code
        suffix = f" (lote {existing_batch_code})" if existing_batch_code else ""
        super().__init__(f"Este par de arquivos SPI+AOI já foi importado{suffix}.")


@dataclass(frozen=True)
class AnalyticsFilter:
    """Filtros analíticos. Campos de texto aceitam um valor ou uma lista."""

    start_date: Optional[date] = None
    end_date: Optional[date] = None
    line_name: FilterValue = None
    job_name: FilterValue = None
    culprit_machine: FilterValue = None
    severity: FilterValue = None
    ref_des: FilterValue = None

    @property
    def has_record_filters(self) -> bool:
        return any(v for v in (self.culprit_machine, self.severity, self.ref_des))


def _as_list(value: FilterValue) -> list[str]:
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [value]
    return [v for v in value if v]


def _apply_in(stmt: _Stmt, column: Any, value: FilterValue) -> _Stmt:
    values = _as_list(value)
    if not values:
        return stmt
    return stmt.where(column == values[0]) if len(values) == 1 else stmt.where(column.in_(values))


def _apply_batch_filters(stmt: _Stmt, filters: AnalyticsFilter) -> _Stmt:
    if filters.start_date:
        stmt = stmt.where(InspectionBatch.inspected_date >= filters.start_date)
    if filters.end_date:
        stmt = stmt.where(InspectionBatch.inspected_date <= filters.end_date)
    stmt = _apply_in(stmt, InspectionBatch.line_name, filters.line_name)
    return _apply_in(stmt, InspectionBatch.job_name, filters.job_name)


def day_start(day: date) -> datetime:
    """Primeiro instante do dia (00:00:00.000000)."""
    return datetime.combine(day, time.min)


def day_end_exclusive(day: date) -> datetime:
    """Limite superior EXCLUSIVO do dia: meia-noite do dia seguinte.

    `inspected_at < day_end_exclusive(d)` inclui todo o dia final até
    23:59:59.999999 (e qualquer fração abaixo disso), sem depender da
    precisão de `time.max` no banco.
    """
    return day_start(day + timedelta(days=1))


def _apply_record_filters(stmt: _Stmt, filters: AnalyticsFilter) -> _Stmt:
    """Filtros de registro. Pressupõe JOIN com `inspection_batches`."""
    if filters.start_date:
        stmt = stmt.where(DiagnosticRecord.inspected_at >= day_start(filters.start_date))
    if filters.end_date:
        stmt = stmt.where(DiagnosticRecord.inspected_at < day_end_exclusive(filters.end_date))
    stmt = _apply_in(stmt, InspectionBatch.line_name, filters.line_name)
    stmt = _apply_in(stmt, InspectionBatch.job_name, filters.job_name)
    stmt = _apply_in(stmt, DiagnosticRecord.culprit_machine, filters.culprit_machine)
    stmt = _apply_in(stmt, DiagnosticRecord.severity, filters.severity)
    return _apply_in(stmt, DiagnosticRecord.ref_des, filters.ref_des)


def _frame(session: Session, stmt: Select) -> pd.DataFrame:  # type: ignore[type-arg]
    result = session.execute(stmt)
    return pd.DataFrame(result.mappings().all(), columns=list(result.keys()))


# --------------------------------------------------------------------------- #
# Usuários
# --------------------------------------------------------------------------- #
class UserRepository:
    def __init__(self, session: Session):
        self.session = session

    def count(self) -> int:
        return int(self.session.scalar(select(func.count(User.id))) or 0)

    def get_by_normalized(self, username_normalized: str) -> Optional[User]:
        return self.session.scalar(
            select(User).where(User.username_normalized == username_normalized)
        )

    def add(
        self, username: str, username_normalized: str, role: str, salt: str, password_hash: str
    ) -> User:
        user = User(
            username=username,
            username_normalized=username_normalized,
            role=role,
            salt=salt,
            password_hash=password_hash,
        )
        self.session.add(user)
        self.session.flush()
        return user

    def list_all(self) -> list[User]:
        return list(self.session.scalars(select(User).order_by(User.username)))


# --------------------------------------------------------------------------- #
# Parâmetros de processo
# --------------------------------------------------------------------------- #
class ParameterRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_or_create(self, param_key: str = DEFAULT_PARAM_KEY) -> ProcessParameter:
        params = self.session.scalar(
            select(ProcessParameter).where(ProcessParameter.param_key == param_key)
        )
        if params is None:
            params = ProcessParameter(param_key=param_key, updated_by="system")
            self.session.add(params)
            self.session.flush()
        return params

    def update(
        self, updated_by: str, param_key: str = DEFAULT_PARAM_KEY, **values: float
    ) -> ProcessParameter:
        allowed = {"min_volume_pct", "max_volume_pct", "max_offset_um", "min_height_um"}
        unknown = set(values) - allowed
        if unknown:
            raise ValueError(f"Parâmetros desconhecidos: {sorted(unknown)}")
        params = self.get_or_create(param_key)
        for key, value in values.items():
            setattr(params, key, float(value))
        if params.min_volume_pct >= params.max_volume_pct:
            raise ValueError("min_volume_pct deve ser menor que max_volume_pct.")
        params.updated_by = updated_by
        self.session.flush()
        return params


# --------------------------------------------------------------------------- #
# Receitas de placa (cobertura Koh Young)
# --------------------------------------------------------------------------- #
class RecipeRepository:
    def __init__(self, session: Session):
        self.session = session

    def upsert_recipe(self, job_name: str, recipes: Sequence[Mapping[str, Any]]) -> tuple[int, int]:
        """Insere/atualiza componentes da receita. Retorna (inseridos, atualizados)."""
        existing = {
            r.crd: r
            for r in self.session.scalars(select(BoardRecipe).where(BoardRecipe.job_name == job_name))
        }
        to_insert: list[dict[str, Any]] = []
        updated = 0
        fields = ("part_name", "package_type", "pad_count", "use_polarity")
        for item in recipes:
            crd = str(item["crd"])
            current = existing.get(crd)
            if current is None:
                to_insert.append({"job_name": job_name, "crd": crd, **{f: item.get(f) for f in fields}})
                continue
            for f in fields:
                setattr(current, f, item.get(f))
            updated += 1
        if to_insert:
            self.session.execute(insert(BoardRecipe), to_insert)
        self.session.flush()
        return len(to_insert), updated

    def get_recipe_frame(self, job_name: Optional[str]) -> pd.DataFrame:
        cols = ["crd", "part_name", "package_type", "pad_count", "use_polarity"]
        if not job_name:
            return pd.DataFrame(columns=cols)
        stmt = select(
            BoardRecipe.crd,
            BoardRecipe.part_name,
            BoardRecipe.package_type,
            BoardRecipe.pad_count,
            BoardRecipe.use_polarity,
        ).where(BoardRecipe.job_name == job_name)
        return _frame(self.session, stmt)

    def list_jobs(self) -> list[str]:
        return list(
            self.session.scalars(select(BoardRecipe.job_name).distinct().order_by(BoardRecipe.job_name))
        )

    def recipes_frame(self, job_name: Optional[str] = None) -> pd.DataFrame:
        """Todas as receitas (ou de um job), com o nome do job, para consulta tabular."""
        stmt = select(
            BoardRecipe.job_name,
            BoardRecipe.crd,
            BoardRecipe.part_name,
            BoardRecipe.package_type,
            BoardRecipe.pad_count,
            BoardRecipe.use_polarity,
            BoardRecipe.updated_at,
        ).order_by(BoardRecipe.job_name, BoardRecipe.crd)
        if job_name:
            stmt = stmt.where(BoardRecipe.job_name == job_name)
        return _frame(self.session, stmt)


# --------------------------------------------------------------------------- #
# Lotes de inspeção
# --------------------------------------------------------------------------- #
class BatchRepository:
    def __init__(self, session: Session):
        self.session = session

    def get_by_hash(self, file_hash: str) -> Optional[InspectionBatch]:
        return self.session.scalar(select(InspectionBatch).where(InspectionBatch.file_hash == file_hash))

    def get(self, batch_id: int) -> Optional[InspectionBatch]:
        return self.session.get(InspectionBatch, batch_id)

    def create_with_records(
        self, batch_fields: Mapping[str, Any], records: Sequence[Mapping[str, Any]]
    ) -> InspectionBatch:
        """Persiste o lote e seus diagnósticos em lote (bulk INSERT executemany).

        Levanta `DuplicateBatchError` se o SHA-256 do par SPI+AOI já existir.
        """
        file_hash = str(batch_fields["file_hash"])
        existing = self.get_by_hash(file_hash)
        if existing is not None:
            raise DuplicateBatchError(file_hash, existing.batch_code)

        batch = InspectionBatch(**batch_fields)
        self.session.add(batch)
        try:
            self.session.flush()
        except IntegrityError as exc:  # corrida entre duas importações simultâneas
            raise DuplicateBatchError(file_hash) from exc

        if records:
            self.session.execute(
                insert(DiagnosticRecord), [{**record, "batch_id": batch.id} for record in records]
            )
        return batch

    def list_batches(self, filters: AnalyticsFilter = AnalyticsFilter()) -> list[InspectionBatch]:
        stmt = _apply_batch_filters(select(InspectionBatch), filters).order_by(
            InspectionBatch.inspected_date.desc(), InspectionBatch.id.desc()
        )
        return list(self.session.scalars(stmt))

    def delete(self, batch_id: int) -> bool:
        result = self.session.execute(delete(InspectionBatch).where(InspectionBatch.id == batch_id))
        return bool(result.rowcount)  # type: ignore[attr-defined]

    def count(self) -> int:
        return int(self.session.scalar(select(func.count(InspectionBatch.id))) or 0)

    def batches_overview_frame(self) -> pd.DataFrame:
        """Todos os lotes persistidos com metadados de importação (auditoria)."""
        stmt = select(
            InspectionBatch.id.label("batch_id"),
            InspectionBatch.batch_code,
            InspectionBatch.inspected_date,
            InspectionBatch.line_name,
            InspectionBatch.job_name,
            InspectionBatch.shift,
            InspectionBatch.total_boards,
            InspectionBatch.total_real_defects,
            InspectionBatch.false_calls_filtered,
            InspectionBatch.first_pass_yield_pct,
            InspectionBatch.defect_ppm,
            InspectionBatch.imported_by,
            InspectionBatch.imported_at,
            InspectionBatch.spi_filename,
            InspectionBatch.aoi_filename,
            InspectionBatch.file_hash,
        ).order_by(InspectionBatch.inspected_date.desc(), InspectionBatch.id.desc())
        return _frame(self.session, stmt)


# --------------------------------------------------------------------------- #
# Consultas analíticas
# --------------------------------------------------------------------------- #
BATCH_COLUMNS = (
    InspectionBatch.id.label("batch_id"),
    InspectionBatch.batch_code,
    InspectionBatch.inspected_date,
    InspectionBatch.line_name,
    InspectionBatch.job_name,
    InspectionBatch.shift,
    InspectionBatch.total_boards,
    InspectionBatch.total_spi_pads,
    InspectionBatch.total_aoi_raw,
    InspectionBatch.false_calls_filtered,
    InspectionBatch.total_real_defects,
    InspectionBatch.spi_volume_mean,
    InspectionBatch.spi_volume_std,
    InspectionBatch.defect_ppm,
    InspectionBatch.false_call_ppm,
    InspectionBatch.first_pass_yield_pct,
    InspectionBatch.execution_time_ms,
)

RECORD_COLUMNS = (
    DiagnosticRecord.id.label("record_id"),
    DiagnosticRecord.batch_id,
    InspectionBatch.batch_code,
    InspectionBatch.line_name,
    InspectionBatch.job_name,
    DiagnosticRecord.inspected_at,
    DiagnosticRecord.panel_barcode,
    DiagnosticRecord.ref_des,
    DiagnosticRecord.part_name,
    DiagnosticRecord.package_type,
    DiagnosticRecord.defect_type,
    DiagnosticRecord.spi_min_volume_pct,
    DiagnosticRecord.spi_max_volume_pct,
    DiagnosticRecord.spi_avg_height_um,
    DiagnosticRecord.spi_avg_area_pct,
    DiagnosticRecord.spi_max_offset_um,
    DiagnosticRecord.worst_pad_no,
    DiagnosticRecord.aoi_shift_x_um,
    DiagnosticRecord.aoi_shift_y_um,
    DiagnosticRecord.culprit_machine,
    DiagnosticRecord.severity,
    DiagnosticRecord.rule_code,
    DiagnosticRecord.action_detail,
)


class AnalyticsRepository:
    def __init__(self, session: Session):
        self.session = session

    def _records_base(self, *columns: Any) -> Select:  # type: ignore[type-arg]
        return select(*columns).select_from(DiagnosticRecord).join(
            InspectionBatch, DiagnosticRecord.batch_id == InspectionBatch.id
        )

    def batches_frame(self, filters: AnalyticsFilter) -> pd.DataFrame:
        stmt = _apply_batch_filters(select(*BATCH_COLUMNS), filters).order_by(
            InspectionBatch.inspected_date, InspectionBatch.id
        )
        return _frame(self.session, stmt)

    def records_frame(self, filters: AnalyticsFilter, limit: Optional[int] = None) -> pd.DataFrame:
        stmt = _apply_record_filters(self._records_base(*RECORD_COLUMNS), filters).order_by(
            DiagnosticRecord.inspected_at.desc(), DiagnosticRecord.id.desc()
        )
        if limit:
            stmt = stmt.limit(limit)
        return _frame(self.session, stmt)

    def batch_totals(self, filters: AnalyticsFilter) -> dict[str, float]:
        stmt = _apply_batch_filters(
            select(
                func.count(InspectionBatch.id).label("batches"),
                func.coalesce(func.sum(InspectionBatch.total_boards), 0).label("boards"),
                func.coalesce(func.sum(InspectionBatch.total_spi_pads), 0).label("pads"),
                func.coalesce(func.sum(InspectionBatch.total_aoi_raw), 0).label("aoi_raw"),
                func.coalesce(func.sum(InspectionBatch.false_calls_filtered), 0).label("false_calls"),
                func.coalesce(func.sum(InspectionBatch.total_real_defects), 0).label("real_defects"),
            ),
            filters,
        )
        row = self.session.execute(stmt).mappings().one()
        return {key: float(value or 0) for key, value in row.items()}

    def defective_boards_count(self, filters: AnalyticsFilter) -> int:
        """Placas distintas (lote, código de barras) com ao menos um defeito real."""
        distinct_boards = _apply_batch_filters(
            self._records_base(DiagnosticRecord.batch_id, DiagnosticRecord.panel_barcode).distinct(),
            filters,
        ).subquery()
        return int(self.session.scalar(select(func.count()).select_from(distinct_boards)) or 0)

    def daily_batch_series(self, filters: AnalyticsFilter) -> pd.DataFrame:
        stmt = _apply_batch_filters(
            select(
                InspectionBatch.inspected_date.label("date"),
                func.count(InspectionBatch.id).label("batches"),
                func.sum(InspectionBatch.total_boards).label("boards"),
                func.sum(InspectionBatch.total_spi_pads).label("pads"),
                func.sum(InspectionBatch.false_calls_filtered).label("false_calls"),
                func.sum(InspectionBatch.total_real_defects).label("real_defects"),
            ).group_by(InspectionBatch.inspected_date),
            filters,
        ).order_by(InspectionBatch.inspected_date)
        return _frame(self.session, stmt)

    def daily_defective_boards(self, filters: AnalyticsFilter) -> pd.DataFrame:
        distinct_boards = _apply_batch_filters(
            self._records_base(
                InspectionBatch.inspected_date.label("date"),
                DiagnosticRecord.batch_id,
                DiagnosticRecord.panel_barcode,
            ).distinct(),
            filters,
        ).subquery()
        stmt = select(
            distinct_boards.c.date, func.count().label("defective_boards")
        ).group_by(distinct_boards.c.date)
        return _frame(self.session, stmt)

    def count_by(self, column_name: str, filters: AnalyticsFilter) -> pd.DataFrame:
        """Contagem de registros agrupada por uma coluna de `diagnostic_records`."""
        allowed = {"culprit_machine", "ref_des", "defect_type", "severity", "rule_code", "part_name"}
        if column_name not in allowed:
            raise ValueError(f"Agrupamento não suportado: {column_name}")
        column = getattr(DiagnosticRecord, column_name)
        stmt = _apply_record_filters(
            self._records_base(column.label("category"), func.count(DiagnosticRecord.id).label("count"))
            .group_by(column),
            filters,
        ).order_by(func.count(DiagnosticRecord.id).desc())
        return _frame(self.session, stmt)

    def cross_counts(self, row_column: str, col_column: str, filters: AnalyticsFilter) -> pd.DataFrame:
        """Contagem de registros por par de colunas (ex.: defect_type × severity)."""
        allowed = {"culprit_machine", "ref_des", "defect_type", "severity", "rule_code", "part_name"}
        if not {row_column, col_column} <= allowed or row_column == col_column:
            raise ValueError(f"Agrupamento não suportado: {row_column} × {col_column}")
        first, second = getattr(DiagnosticRecord, row_column), getattr(DiagnosticRecord, col_column)
        stmt = _apply_record_filters(
            self._records_base(
                first.label("row"), second.label("col"), func.count(DiagnosticRecord.id).label("count")
            ).group_by(first, second),
            filters,
        )
        return _frame(self.session, stmt)

    def daily_counts_by(self, column_name: str, filters: AnalyticsFilter) -> pd.DataFrame:
        """Registros por dia (data de `inspected_at`) e por categoria (ex.: severidade)."""
        allowed = {"culprit_machine", "severity", "rule_code", "defect_type"}
        if column_name not in allowed:
            raise ValueError(f"Agrupamento não suportado: {column_name}")
        column = getattr(DiagnosticRecord, column_name)
        day = func.date(DiagnosticRecord.inspected_at)
        stmt = _apply_record_filters(
            self._records_base(
                day.label("date"), column.label("category"), func.count(DiagnosticRecord.id).label("count")
            ).group_by(day, column),
            filters,
        ).order_by(day)
        frame = _frame(self.session, stmt)
        if not frame.empty:
            frame["date"] = pd.to_datetime(frame["date"]).dt.date
        return frame

    def date_bounds(self) -> tuple[Optional[date], Optional[date]]:
        """Menor e maior `inspected_date` gravados (None, None se não há lotes)."""
        row = self.session.execute(
            select(func.min(InspectionBatch.inspected_date), func.max(InspectionBatch.inspected_date))
        ).one()
        return row[0], row[1]

    def distinct_values(self, column_name: str) -> list[str]:
        mapping = {
            "line_name": InspectionBatch.line_name,
            "job_name": InspectionBatch.job_name,
            "culprit_machine": DiagnosticRecord.culprit_machine,
            "severity": DiagnosticRecord.severity,
        }
        column = mapping[column_name]
        stmt = select(column).distinct().where(column.is_not(None)).order_by(column)
        return [str(v) for v in self.session.scalars(stmt)]


# --------------------------------------------------------------------------- #
# Manuais técnicos
# --------------------------------------------------------------------------- #
class ManualRepository:
    def __init__(self, session: Session):
        self.session = session

    def list_all(self) -> list[TechnicalManual]:
        return list(
            self.session.scalars(
                select(TechnicalManual).order_by(TechnicalManual.station_category, TechnicalManual.equipment_name)
            )
        )

    def get_by_filename(self, filename: str) -> Optional[TechnicalManual]:
        return self.session.scalar(select(TechnicalManual).where(TechnicalManual.filename == filename))

    def get(self, manual_id: int) -> Optional[TechnicalManual]:
        return self.session.get(TechnicalManual, manual_id)

    def upsert(self, filename: str, **fields: Any) -> TechnicalManual:
        manual = self.get_by_filename(filename)
        if manual is None:
            manual = TechnicalManual(filename=filename, **fields)
            self.session.add(manual)
        else:
            for key, value in fields.items():
                setattr(manual, key, value)
        self.session.flush()
        return manual

    def get_pdf_bytes(self, manual_id: int) -> Optional[bytes]:
        return self.session.scalar(select(TechnicalManual.pdf_bytes).where(TechnicalManual.id == manual_id))

    def delete(self, manual_id: int) -> bool:
        result = self.session.execute(delete(TechnicalManual).where(TechnicalManual.id == manual_id))
        return bool(result.rowcount)  # type: ignore[attr-defined]


# --------------------------------------------------------------------------- #
# Auditoria
# --------------------------------------------------------------------------- #
class AuditRepository:
    def __init__(self, session: Session):
        self.session = session

    def log(self, username: Optional[str], action: str, details: Optional[str] = None) -> None:
        self.session.add(AuditLog(username=username, action=action, details=details))

    def recent(self, limit: int = 100) -> list[AuditLog]:
        return list(
            self.session.scalars(select(AuditLog).order_by(AuditLog.timestamp.desc(), AuditLog.id.desc()).limit(limit))
        )

    def recent_frame(self, limit: int = 200) -> pd.DataFrame:
        stmt = (
            select(AuditLog.timestamp, AuditLog.username, AuditLog.action, AuditLog.details)
            .order_by(AuditLog.timestamp.desc(), AuditLog.id.desc())
            .limit(limit)
        )
        return _frame(self.session, stmt)
