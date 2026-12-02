"""Modelos ORM (SQLAlchemy 2.0) da plataforma de diagnóstico SMT."""

from __future__ import annotations

from datetime import date, datetime, timezone
from typing import Optional

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from config.settings import (
    DEFAULT_PARAM_KEY,
    MAX_OFFSET_UM,
    MAX_SOLDER_VOLUME_PERCENT,
    MIN_HEIGHT_UM,
    MIN_SOLDER_VOLUME_PERCENT,
)

USER_ROLES: tuple[str, ...] = ("admin", "operator", "visitor")
STATION_CATEGORIES: tuple[str, ...] = (
    "SPI",
    "AOI",
    "STENCIL_PRINTER",
    "PICK_AND_PLACE",
    "REFLOW",
    "GERAL",
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"
    __table_args__ = (
        CheckConstraint(f"role IN {USER_ROLES!r}", name="ck_users_role"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(80), unique=True, nullable=False)
    username_normalized: Mapped[str] = mapped_column(
        String(80), unique=True, index=True, nullable=False
    )
    role: Mapped[str] = mapped_column(String(16), nullable=False, default="operator")
    salt: Mapped[str] = mapped_column(String(64), nullable=False)
    password_hash: Mapped[str] = mapped_column(String(128), nullable=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ProcessParameter(Base):
    __tablename__ = "process_parameters"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    param_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, default=DEFAULT_PARAM_KEY
    )
    min_volume_pct: Mapped[float] = mapped_column(Float, default=MIN_SOLDER_VOLUME_PERCENT)
    max_volume_pct: Mapped[float] = mapped_column(Float, default=MAX_SOLDER_VOLUME_PERCENT)
    max_offset_um: Mapped[float] = mapped_column(Float, default=MAX_OFFSET_UM)
    min_height_um: Mapped[float] = mapped_column(Float, default=MIN_HEIGHT_UM)
    updated_by: Mapped[Optional[str]] = mapped_column(String(80))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class BoardRecipe(Base):
    """Receita/cobertura de inspeção importada do .xlsx da Koh Young AOI."""

    __tablename__ = "board_recipes"
    __table_args__ = (UniqueConstraint("job_name", "crd", name="uq_board_recipes_job_crd"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    job_name: Mapped[str] = mapped_column(String(120), index=True, nullable=False)
    crd: Mapped[str] = mapped_column(String(64), nullable=False)
    part_name: Mapped[Optional[str]] = mapped_column(String(120))
    package_type: Mapped[Optional[str]] = mapped_column(String(80))
    pad_count: Mapped[Optional[int]] = mapped_column(Integer)
    use_polarity: Mapped[bool] = mapped_column(Boolean, default=False)
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=utcnow, onupdate=utcnow
    )


class InspectionBatch(Base):
    __tablename__ = "inspection_batches"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_code: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    job_name: Mapped[Optional[str]] = mapped_column(String(120), index=True)
    line_name: Mapped[Optional[str]] = mapped_column(String(64), index=True)
    shift: Mapped[Optional[str]] = mapped_column(String(16))
    inspected_date: Mapped[date] = mapped_column(Date, index=True, nullable=False)
    imported_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    imported_by: Mapped[Optional[str]] = mapped_column(String(80))
    spi_filename: Mapped[Optional[str]] = mapped_column(String(255))
    aoi_filename: Mapped[Optional[str]] = mapped_column(String(255))
    file_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    total_boards: Mapped[int] = mapped_column(Integer, default=0)
    total_spi_pads: Mapped[int] = mapped_column(Integer, default=0)
    total_aoi_raw: Mapped[int] = mapped_column(Integer, default=0)
    false_calls_filtered: Mapped[int] = mapped_column(Integer, default=0)
    total_real_defects: Mapped[int] = mapped_column(Integer, default=0)
    spi_volume_mean: Mapped[Optional[float]] = mapped_column(Float)
    spi_volume_std: Mapped[Optional[float]] = mapped_column(Float)
    defect_ppm: Mapped[float] = mapped_column(Float, default=0.0)
    false_call_ppm: Mapped[float] = mapped_column(Float, default=0.0)
    first_pass_yield_pct: Mapped[float] = mapped_column(Float, default=100.0)
    execution_time_ms: Mapped[float] = mapped_column(Float, default=0.0)

    records: Mapped[list["DiagnosticRecord"]] = relationship(
        back_populates="batch", cascade="all, delete-orphan", passive_deletes=True
    )


class DiagnosticRecord(Base):
    __tablename__ = "diagnostic_records"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    batch_id: Mapped[int] = mapped_column(
        ForeignKey("inspection_batches.id", ondelete="CASCADE"), index=True, nullable=False
    )
    # Horário de parede da máquina (local, sem fuso), como exportado pela AOI.
    inspected_at: Mapped[datetime] = mapped_column(DateTime(timezone=False), index=True)
    panel_barcode: Mapped[str] = mapped_column(String(120), index=True)
    ref_des: Mapped[str] = mapped_column(String(64), index=True)
    part_name: Mapped[Optional[str]] = mapped_column(String(120))
    package_type: Mapped[Optional[str]] = mapped_column(String(80))
    defect_type: Mapped[str] = mapped_column(String(80))
    spi_min_volume_pct: Mapped[Optional[float]] = mapped_column(Float)
    spi_max_volume_pct: Mapped[Optional[float]] = mapped_column(Float)
    spi_avg_height_um: Mapped[Optional[float]] = mapped_column(Float)
    spi_avg_area_pct: Mapped[Optional[float]] = mapped_column(Float)
    spi_max_offset_um: Mapped[Optional[float]] = mapped_column(Float)
    worst_pad_no: Mapped[Optional[str]] = mapped_column(String(32))
    aoi_shift_x_um: Mapped[Optional[float]] = mapped_column(Float)
    aoi_shift_y_um: Mapped[Optional[float]] = mapped_column(Float)
    culprit_machine: Mapped[str] = mapped_column(String(80), index=True)
    severity: Mapped[str] = mapped_column(String(16), index=True)
    rule_code: Mapped[str] = mapped_column(String(48), index=True)
    action_detail: Mapped[str] = mapped_column(Text)

    batch: Mapped[InspectionBatch] = relationship(back_populates="records")


class TechnicalManual(Base):
    __tablename__ = "technical_manuals"
    __table_args__ = (
        CheckConstraint(
            f"station_category IN {STATION_CATEGORIES!r}", name="ck_manuals_station_category"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    filename: Mapped[str] = mapped_column(String(255), unique=True, nullable=False)
    equipment_name: Mapped[str] = mapped_column(String(120), nullable=False)
    station_category: Mapped[str] = mapped_column(String(32), nullable=False, default="GERAL")
    manufacturer: Mapped[Optional[str]] = mapped_column(String(120))
    model: Mapped[Optional[str]] = mapped_column(String(120))
    aliases: Mapped[Optional[str]] = mapped_column(Text)
    storage_path: Mapped[Optional[str]] = mapped_column(String(500))
    # `deferred`: listar o catálogo não carrega os bytes dos PDFs.
    pdf_bytes: Mapped[Optional[bytes]] = mapped_column(LargeBinary, deferred=True)
    uploaded_by: Mapped[Optional[str]] = mapped_column(String(80))
    uploaded_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AuditLog(Base):
    __tablename__ = "audit_logs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    username: Mapped[Optional[str]] = mapped_column(String(80), index=True)
    action: Mapped[str] = mapped_column(String(64), nullable=False)
    details: Mapped[Optional[str]] = mapped_column(Text)
