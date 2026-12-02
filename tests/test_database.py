from datetime import date, datetime

import pytest
from sqlalchemy import func, select

from database.connection import build_engine, session_scope
from database.models import AuditLog, DiagnosticRecord, InspectionBatch
from database.repositories import (
    AnalyticsFilter,
    BatchRepository,
    DuplicateBatchError,
    ParameterRepository,
    RecipeRepository,
)


def _batch_fields(file_hash: str = "a" * 64, code: str = "B-1", day: date = date(2026, 11, 30)) -> dict:
    return {"batch_code": code, "inspected_date": day, "file_hash": file_hash, "line_name": "SMT-01",
            "job_name": "JOB-A", "total_boards": 2, "total_spi_pads": 10, "total_real_defects": 2}


def _record(ref: str, when: datetime = datetime(2026, 11, 30, 8, 0)) -> dict:
    return {"inspected_at": when, "panel_barcode": "P1", "ref_des": ref, "defect_type": "Bridge",
            "culprit_machine": "FORNO DE REFUSÃO", "severity": "Alta",
            "rule_code": "R08_REFLOW_BRIDGE", "action_detail": "x"}


class TestBatchRepository:
    def test_bulk_insert_of_records(self):
        with session_scope() as session:
            batch = BatchRepository(session).create_with_records(_batch_fields(), [_record("R1"), _record("R2")])
            batch_id = batch.id
        with session_scope() as session:
            count = session.scalar(select(func.count()).select_from(DiagnosticRecord).where(
                DiagnosticRecord.batch_id == batch_id))
            assert count == 2

    def test_duplicate_sha256_is_blocked(self):
        with session_scope() as session:
            BatchRepository(session).create_with_records(_batch_fields(), [_record("R1")])
        with pytest.raises(DuplicateBatchError) as exc:
            with session_scope() as session:
                BatchRepository(session).create_with_records(_batch_fields(code="B-2"), [_record("R1")])
        assert exc.value.existing_batch_code == "B-1"
        with session_scope() as session:
            assert session.scalar(select(func.count()).select_from(InspectionBatch)) == 1
            assert session.scalar(select(func.count()).select_from(DiagnosticRecord)) == 1

    def test_delete_cascades_to_records(self):
        with session_scope() as session:
            batch_id = BatchRepository(session).create_with_records(_batch_fields(), [_record("R1")]).id
        with session_scope() as session:
            assert BatchRepository(session).delete(batch_id)
        with session_scope() as session:
            assert session.scalar(select(func.count()).select_from(DiagnosticRecord)) == 0

    def test_list_batches_by_date_range(self):
        with session_scope() as session:
            repo = BatchRepository(session)
            repo.create_with_records(_batch_fields("a" * 64, "B-1", date(2026, 11, 1)), [])
            repo.create_with_records(_batch_fields("b" * 64, "B-2", date(2026, 11, 15)), [])
        with session_scope() as session:
            found = BatchRepository(session).list_batches(
                AnalyticsFilter(start_date=date(2026, 11, 10), end_date=date(2026, 11, 30))
            )
            assert [b.batch_code for b in found] == ["B-2"]


class TestParameterRepository:
    def test_defaults_are_created(self):
        with session_scope() as session:
            params = ParameterRepository(session).get_or_create()
            assert (params.min_volume_pct, params.max_volume_pct) == (50.0, 150.0)
            assert (params.max_offset_um, params.min_height_um) == (100.0, 80.0)

    def test_update_validates_window(self):
        with pytest.raises(ValueError):
            with session_scope() as session:
                ParameterRepository(session).update("admin", min_volume_pct=200.0)

    def test_unknown_field_rejected(self):
        with pytest.raises(ValueError, match="desconhecidos"):
            with session_scope() as session:
                ParameterRepository(session).update("admin", foo=1.0)


class TestRecipeRepository:
    def test_upsert_inserts_then_updates(self):
        rows = [{"crd": "R1", "part_name": "RES", "package_type": "0402", "pad_count": 2, "use_polarity": False}]
        with session_scope() as session:
            assert RecipeRepository(session).upsert_recipe("JOB-A", rows) == (1, 0)
        rows[0]["part_name"] = "RES-NEW"
        with session_scope() as session:
            assert RecipeRepository(session).upsert_recipe("JOB-A", rows) == (0, 1)
        with session_scope() as session:
            frame = RecipeRepository(session).get_recipe_frame("JOB-A")
            assert frame.loc[0, "part_name"] == "RES-NEW"
            assert RecipeRepository(session).list_jobs() == ["JOB-A"]


def test_session_scope_rolls_back_on_error():
    with pytest.raises(RuntimeError):
        with session_scope() as session:
            session.add(AuditLog(username="x", action="TEST"))
            session.flush()
            raise RuntimeError("boom")
    with session_scope() as session:
        assert session.scalar(select(func.count()).select_from(AuditLog)) == 0


def test_build_engine_requires_url():
    from database.connection import DatabaseNotConfiguredError

    with pytest.raises(DatabaseNotConfiguredError):
        build_engine("")


def test_build_engine_pool_options():
    engine = build_engine("sqlite://")
    assert engine.pool._pre_ping is True
    assert engine.pool._recycle == 300
