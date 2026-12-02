"""Consultas de apoio à interface (Fase 2) e micro-ajustes de backend."""

from datetime import date, datetime, time
from io import StringIO

import pytest

from config import settings
from database.connection import session_scope
from database.repositories import AnalyticsFilter, BatchRepository, day_end_exclusive, day_start
from services import batch_service, history_service
from services.batch_service import import_inspection_batch
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV


def _record(ref: str, when: datetime) -> dict:
    return {"inspected_at": when, "panel_barcode": "P1", "ref_des": ref, "defect_type": "Bridge",
            "culprit_machine": "FORNO DE REFUSÃO", "severity": "Alta",
            "rule_code": "R08_REFLOW_BRIDGE", "action_detail": "x"}


def _batch(file_hash: str, code: str, day: date) -> dict:
    return {"batch_code": code, "inspected_date": day, "file_hash": file_hash, "line_name": "SMT-01",
            "job_name": "JOB-A", "total_boards": 1, "total_spi_pads": 10, "total_real_defects": 1}


# --------------------------------------------------------------------------- #
# Filtro de data final inclui o dia inteiro
# --------------------------------------------------------------------------- #
def test_day_bounds_cover_whole_day():
    day = date(2026, 11, 30)
    assert day_start(day) == datetime(2026, 11, 30, 0, 0)
    assert day_end_exclusive(day) == datetime(2026, 12, 1, 0, 0)
    assert datetime.combine(day, time.max) < day_end_exclusive(day)


def test_end_date_includes_records_until_last_microsecond():
    last_instant = datetime.combine(date(2026, 11, 30), time.max)  # 23:59:59.999999
    with session_scope() as session:
        BatchRepository(session).create_with_records(
            _batch("a" * 64, "B-1", date(2026, 11, 30)),
            [_record("R1", datetime(2026, 11, 30, 0, 0)), _record("R2", last_instant),
             _record("R3", datetime(2026, 12, 1, 0, 0))],
        )
    flt = AnalyticsFilter(start_date=date(2026, 11, 30), end_date=date(2026, 11, 30))
    refs = set(history_service.get_detail_table(flt, display=False)["ref_des"])
    assert refs == {"R1", "R2"}


# --------------------------------------------------------------------------- #
# .env não sobrescreve variáveis reais
# --------------------------------------------------------------------------- #
def test_dotenv_does_not_override_real_environment(tmp_path, monkeypatch):
    from dotenv import load_dotenv

    env_file = tmp_path / ".env"
    env_file.write_text("SMT_TEST_OVERRIDE=from_dotenv\n", encoding="utf-8")
    monkeypatch.setenv("SMT_TEST_OVERRIDE", "from_environment")
    load_dotenv(dotenv_path=env_file, override=False)
    assert settings.get_secret("SMT_TEST_OVERRIDE") == "from_environment"


def test_settings_module_uses_override_false():
    source = (settings.BASE_DIR / "config" / "settings.py").read_text(encoding="utf-8")
    assert "override=False" in source
    assert "override=True" not in source


# --------------------------------------------------------------------------- #
# Consultas de apoio
# --------------------------------------------------------------------------- #
def test_date_bounds_and_batch_count():
    assert history_service.get_date_bounds() == (None, None)
    assert history_service.count_batches() == 0
    import_inspection_batch(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana")
    spi2 = SAKI_SPI_CSV.replace("2026-11-30", "2026-12-03")
    aoi2 = KOHYOUNG_AOI_CSV.replace("2026-11-30", "2026-12-03")
    import_inspection_batch(StringIO(spi2), StringIO(aoi2), imported_by="ana")
    assert history_service.get_date_bounds() == (date(2026, 11, 30), date(2026, 12, 3))
    assert history_service.count_batches() == 2


def test_batches_overview_and_audit_log():
    import_inspection_batch(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana")
    overview = batch_service.list_batches_overview()
    assert len(overview) == 1
    assert {"batch_code", "file_hash", "imported_by", "first_pass_yield_pct"} <= set(overview.columns)
    assert overview.iloc[0]["imported_by"] == "ana"

    audit = batch_service.get_audit_log(limit=10)
    assert list(audit.columns) == ["timestamp", "username", "action", "details"]
    assert "IMPORT_BATCH" in set(audit["action"])

    assert batch_service.delete_batch(int(overview.iloc[0]["batch_id"]), "admin")
    assert batch_service.list_batches_overview().empty
    assert batch_service.get_audit_log(limit=1).iloc[0]["action"] == "DELETE_BATCH"


def test_recipes_table_lists_all_jobs():
    from database.repositories import RecipeRepository

    with session_scope() as session:
        repo = RecipeRepository(session)
        repo.upsert_recipe("JOB-A", [{"crd": "R1", "part_name": "10K", "package_type": "0402",
                                      "pad_count": 2, "use_polarity": False}])
        repo.upsert_recipe("JOB-B", [{"crd": "U1", "part_name": "MCU", "package_type": "QFN32",
                                      "pad_count": 33, "use_polarity": True}])
    assert batch_service.list_recipe_jobs() == ["JOB-A", "JOB-B"]
    table = batch_service.get_recipes_table()
    assert list(table["crd"]) == ["R1", "U1"]
    only_b = batch_service.get_recipes_table("JOB-B")
    assert list(only_b["job_name"]) == ["JOB-B"]
    assert bool(only_b.iloc[0]["use_polarity"]) is True


@pytest.mark.parametrize("module", ["ui.theme", "ui.components", "ui.auth_views", "ui.views", "app"])
def test_ui_modules_import_without_database_access(module):
    import importlib

    imported = importlib.import_module(module)
    assert imported is not None


def test_cross_counts_defect_type_by_severity():
    import_inspection_batch(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana")
    cross = history_service.get_cross_counts(AnalyticsFilter(), "defect_type", "severity")
    assert list(cross.columns) == ["row", "col", "count"]
    assert int(cross["count"].sum()) == 5
    with pytest.raises(ValueError):
        history_service.get_cross_counts(AnalyticsFilter(), "batch_code", "severity")
