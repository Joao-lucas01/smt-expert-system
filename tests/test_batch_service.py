from datetime import date
from io import StringIO

import pytest
from sqlalchemy import select

from database.connection import session_scope
from database.models import AuditLog, DiagnosticRecord, InspectionBatch
from services import batch_service
from services.batch_service import DuplicateBatchError
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV, make_recipe_xlsx


def _import(**kwargs):
    return batch_service.import_inspection_batch(
        StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana",
        spi_filename="spi.csv", aoi_filename="aoi.csv", **kwargs,
    )


def test_import_persists_batch_metrics_and_records():
    preview, persisted = _import(shift="A")
    assert persisted.records_saved == 5
    assert persisted.batch_code.startswith("JOB-A-20261130-")

    with session_scope() as session:
        batch = session.scalar(select(InspectionBatch))
        assert batch.file_hash == preview.ingestion.report.file_hash
        assert batch.inspected_date == date(2026, 11, 30)
        assert (batch.line_name, batch.job_name, batch.shift) == ("SMT-01", "JOB-A", "A")
        assert (batch.spi_filename, batch.aoi_filename) == ("spi.csv", "aoi.csv")
        assert batch.total_boards == 4
        assert batch.total_spi_pads == 8
        assert batch.total_aoi_raw == 7
        assert batch.false_calls_filtered == 2
        assert batch.total_real_defects == 5
        assert batch.first_pass_yield_pct == pytest.approx(25.0)
        assert batch.defect_ppm == pytest.approx(625_000.0)

        records = {r.ref_des: r for r in session.scalars(select(DiagnosticRecord))}
        assert records["R1"].rule_code == "R01_SUBDEPOSICAO"
        assert records["R1"].worst_pad_no == "2"
        assert records["R1"].spi_min_volume_pct == 42.0
        assert records["X1"].spi_min_volume_pct is None
        assert records["D1"].part_name == "DIODE"

        actions = [a.action for a in session.scalars(select(AuditLog))]
        assert "IMPORT_BATCH" in actions


def test_same_file_pair_is_rejected_as_duplicate():
    _import()
    with pytest.raises(DuplicateBatchError):
        _import()
    preview = batch_service.analyze_inspection_files(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
    assert preview.is_duplicate


def test_persist_rejects_duplicate_even_without_preview_check():
    preview = batch_service.analyze_inspection_files(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
    batch_service.persist_batch(preview, "ana")
    with pytest.raises(DuplicateBatchError):
        batch_service.persist_batch(preview, "ana")


def test_missing_inspection_time_uses_given_date():
    _, persisted = batch_service.import_inspection_batch(
        StringIO("Panel_Barcode,RefDes,Volume_Percent\nP1,R1,30\n"),
        StringIO("Panel_Barcode,RefDes,Defect_Type\nP1,R1,Missing\n"),
        imported_by="ana",
        inspected_date=date(2026, 10, 5),
    )
    with session_scope() as session:
        record = session.scalar(select(DiagnosticRecord))
        assert record.inspected_at.date() == date(2026, 10, 5)
        assert session.get(InspectionBatch, persisted.batch_id).inspected_date == date(2026, 10, 5)


def test_parameters_from_database_drive_the_engine():
    batch_service.update_process_parameters("admin", min_volume_pct=45.0)
    preview = batch_service.analyze_inspection_files(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
    records = preview.analysis.records.set_index("ref_des")
    # R1 tem pad com 42% → ainda abaixo de 45%
    assert records.loc["R1", "rule_code"] == "R01_SUBDEPOSICAO"
    batch_service.update_process_parameters("admin", min_volume_pct=40.0)
    preview = batch_service.analyze_inspection_files(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
    assert preview.analysis.records.set_index("ref_des").loc["R1", "rule_code"] == "R04_PICK_PLACE_MISSING"
    assert preview.parameters["min_volume_pct"] == 40.0


def test_import_recipe_and_use_it_in_diagnostics():
    summary = batch_service.import_recipe(make_recipe_xlsx("JOB-A"), uploaded_by="admin")
    assert summary == {"job_name": "JOB-A", "rows_read": 4, "body_rows": 3, "inserted": 3, "updated": 0}
    assert batch_service.import_recipe(make_recipe_xlsx("JOB-A"), uploaded_by="admin")["updated"] == 3

    preview = batch_service.analyze_inspection_files(
        StringIO("Panel_Barcode,RefDes,Volume_Percent,Job_Name\nP1,U1,100,JOB-A\n"),
        StringIO("Panel_Barcode,RefDes,Defect_Type,Job_Name\nP1,U1,Shift,JOB-A\n"),
    )
    assert preview.job_name == "JOB-A"
    assert preview.analysis.records.loc[0, "package_type"] == "QFN32"


def test_delete_batch():
    _, persisted = _import()
    assert batch_service.delete_batch(persisted.batch_id, "admin")
    assert not batch_service.delete_batch(persisted.batch_id, "admin")
