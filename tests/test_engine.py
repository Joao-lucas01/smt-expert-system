from io import StringIO

import pandas as pd
import pytest

from core.engine import (
    DefectCategory,
    Machine,
    RuleCode,
    Severity,
    SMTDeterministicEngine,
    normalize_defect,
    to_display_frame,
)
from core.ingestion import ingest_inspection_datasets, parse_aoi_recipe_xlsx
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV, make_recipe_xlsx


@pytest.fixture
def engine() -> SMTDeterministicEngine:
    return SMTDeterministicEngine(min_vol=50.0, max_vol=150.0, max_offset_um=100.0, min_height_um=80.0)


class TestNormalizeDefect:
    @pytest.mark.parametrize("label, expected", [
        ("Insufficient_Solder", DefectCategory.INSUFFICIENT_SOLDER),
        ("insufficient solder", DefectCategory.INSUFFICIENT_SOLDER),
        ("Bridge", DefectCategory.BRIDGE),
        ("curto-circuito", DefectCategory.BRIDGE),
        ("SHIFT", DefectCategory.SHIFT),
        ("Missing", DefectCategory.MISSING),
        ("AUSÊNCIA", DefectCategory.MISSING),
        ("Tombstone", DefectCategory.TOMBSTONE),
        ("Polarity", DefectCategory.POLARITY),
        ("Voiding", DefectCategory.OTHER),
        (None, DefectCategory.OTHER),
    ])
    def test_labels(self, label, expected):
        assert normalize_defect(label) is expected


class TestEvaluateRootCause:
    def test_r00_missing_spi_measurement(self, engine):
        outcome = engine.evaluate_root_cause("Bridge", None)
        assert outcome.rule_code == RuleCode.R00_SEM_REGISTRO_SPI
        assert outcome.culprit_machine == Machine.UNKNOWN
        assert outcome.severity == Severity.HIGH

    def test_r00_nan_volume(self, engine):
        assert engine.evaluate_root_cause("Bridge", float("nan")).rule_code == RuleCode.R00_SEM_REGISTRO_SPI

    def test_r01_underdeposition_uses_min_volume(self, engine):
        outcome = engine.evaluate_root_cause("Missing", min_volume_pct=30.0, max_volume_pct=110.0)
        assert outcome.rule_code == RuleCode.R01_SUBDEPOSICAO
        assert outcome.culprit_machine == Machine.STENCIL_PRINTER
        assert outcome.severity == Severity.CRITICAL
        assert "30.0%" in outcome.action_detail

    def test_r02_overdeposition_uses_max_volume(self, engine):
        outcome = engine.evaluate_root_cause("Bridge", min_volume_pct=90.0, max_volume_pct=175.0)
        assert outcome.rule_code == RuleCode.R02_SOBREDEPOSICAO
        assert outcome.severity == Severity.CRITICAL
        assert "175.0%" in outcome.action_detail

    def test_r01_has_precedence_over_r02(self, engine):
        outcome = engine.evaluate_root_cause("Bridge", min_volume_pct=30.0, max_volume_pct=175.0)
        assert outcome.rule_code == RuleCode.R01_SUBDEPOSICAO

    def test_thresholds_are_exclusive(self, engine):
        assert engine.evaluate_root_cause("Bridge", 50.0).rule_code == RuleCode.R08_REFLOW_BRIDGE
        assert engine.evaluate_root_cause("Bridge", 150.0).rule_code == RuleCode.R08_REFLOW_BRIDGE

    def test_r03_critical_height(self, engine):
        outcome = engine.evaluate_root_cause("Bridge", 100.0, avg_height_um=60.0)
        assert outcome.rule_code == RuleCode.R03_ALTURA_CRITICA
        assert outcome.culprit_machine == Machine.STENCIL_PRINTER
        assert "60.0 µm" in outcome.action_detail

    def test_missing_height_does_not_trigger_r03(self, engine):
        assert engine.evaluate_root_cause("Bridge", 100.0, avg_height_um=None).rule_code == RuleCode.R08_REFLOW_BRIDGE

    @pytest.mark.parametrize("defect", ["missing", "Ausente", "AUSÊNCIA"])
    def test_r04_missing(self, engine, defect):
        outcome = engine.evaluate_root_cause(defect, 90.0)
        assert outcome.rule_code == RuleCode.R04_PICK_PLACE_MISSING
        assert outcome.culprit_machine == Machine.PICK_AND_PLACE
        assert outcome.severity == Severity.MEDIUM

    @pytest.mark.parametrize("defect", ["shift", "Deslocamento", "desalinhado"])
    def test_r05_shift_within_limit_is_medium(self, engine, defect):
        outcome = engine.evaluate_root_cause(defect, 90.0, shift_x_um=30.0, shift_y_um=40.0)
        assert outcome.rule_code == RuleCode.R05_PICK_PLACE_SHIFT
        assert outcome.severity == Severity.MEDIUM
        assert "50.0 µm" in outcome.action_detail

    def test_r05_shift_beyond_max_offset_escalates_to_high(self, engine):
        outcome = engine.evaluate_root_cause("Shift", 90.0, shift_x_um=150.0, shift_y_um=0.0)
        assert outcome.severity == Severity.HIGH

    def test_r06_polarity(self, engine):
        outcome = engine.evaluate_root_cause("Polarity", 100.0)
        assert outcome.rule_code == RuleCode.R06_PICK_PLACE_POLARITY
        assert outcome.culprit_machine == Machine.PICK_AND_PLACE
        assert outcome.severity == Severity.HIGH

    @pytest.mark.parametrize("defect", ["tombstone", "Tombamento", "levantado"])
    def test_r07_tombstone(self, engine, defect):
        outcome = engine.evaluate_root_cause(defect, 90.0)
        assert outcome.rule_code == RuleCode.R07_REFLOW_TOMBSTONE
        assert outcome.culprit_machine == Machine.REFLOW_OR_PLACEMENT

    @pytest.mark.parametrize("defect", ["bridge", "Curto", "curto-circuito"])
    def test_r08_bridge(self, engine, defect):
        outcome = engine.evaluate_root_cause(defect, 90.0)
        assert outcome.rule_code == RuleCode.R08_REFLOW_BRIDGE
        assert outcome.culprit_machine == Machine.REFLOW

    def test_r09_insufficient_with_nominal_volume(self, engine):
        outcome = engine.evaluate_root_cause("Insufficient_Solder", 95.0, 105.0)
        assert outcome.rule_code == RuleCode.R09_INSUFFICIENT_SOLDA_NOMINAL
        assert outcome.culprit_machine == Machine.REFLOW
        assert outcome.severity == Severity.MEDIUM

    def test_insufficient_with_underdeposition_blames_printer(self, engine):
        assert engine.evaluate_root_cause("Insufficient_Solder", 35.0).rule_code == RuleCode.R01_SUBDEPOSICAO

    def test_r99_unknown_pattern(self, engine):
        outcome = engine.evaluate_root_cause("Voiding", 90.0)
        assert outcome.rule_code == RuleCode.R99_PADRAO_NAO_COBERTO
        assert outcome.culprit_machine == Machine.PROCESS
        assert outcome.severity == Severity.LOW

    def test_invalid_thresholds_raise(self):
        with pytest.raises(ValueError):
            SMTDeterministicEngine(min_vol=150, max_vol=50)


class TestClassifyVectorized:
    def test_vectorized_result_matches_scalar_path(self, engine):
        frame = pd.DataFrame([
            {"defect_type": "Bridge", "spi_min_volume_pct": None, "spi_max_volume_pct": None},
            {"defect_type": "Missing", "spi_min_volume_pct": 20.0, "spi_max_volume_pct": 90.0},
            {"defect_type": "Bridge", "spi_min_volume_pct": 90.0, "spi_max_volume_pct": 190.0},
            {"defect_type": "Shift", "spi_min_volume_pct": 90.0, "spi_max_volume_pct": 100.0},
            {"defect_type": "Voiding", "spi_min_volume_pct": 90.0, "spi_max_volume_pct": 100.0},
        ])
        out = engine.classify(frame)
        assert list(out["rule_code"]) == [
            "R00_SEM_REGISTRO_SPI", "R01_SUBDEPOSICAO", "R02_SOBREDEPOSICAO",
            "R05_PICK_PLACE_SHIFT", "R99_PADRAO_NAO_COBERTO",
        ]
        for i, row in frame.iterrows():
            scalar = engine.evaluate_root_cause(
                row["defect_type"], row["spi_min_volume_pct"], row["spi_max_volume_pct"]
            )
            assert scalar.rule_code == out.loc[i, "rule_code"]
            assert scalar.action_detail == out.loc[i, "action_detail"]


class TestRunDiagnostics:
    def test_component_level_spi_still_supported(self, engine):
        spi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Volume_Percent": 30.0}])
        aoi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Defect_Type": "Missing"}])
        run = engine.run_diagnostics(spi, aoi)
        assert len(run.records) == 1
        assert run.records.loc[0, "rule_code"] == RuleCode.R01_SUBDEPOSICAO
        assert run.execution_time_ms >= 0

    def test_unmatched_defect_is_r00(self, engine):
        spi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Volume_Percent": 90.0}])
        aoi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R2", "Defect_Type": "Bridge"}])
        records = engine.run_diagnostics(spi, aoi).records
        assert records.loc[0, "culprit_machine"] == Machine.UNKNOWN
        assert to_display_frame(records).loc[0, "Volume SPI (%)"] == "N/A"

    def test_no_defects_produces_empty_report(self, engine):
        spi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Volume_Percent": 90.0}])
        aoi = pd.DataFrame(columns=["Panel_Barcode", "RefDes", "Defect_Type"])
        assert engine.run_diagnostics(spi, aoi).records.empty

    def test_full_pipeline_with_worst_case_pad(self, engine):
        ingestion = ingest_inspection_datasets(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
        records = engine.run_diagnostics(ingestion.spi_df, ingestion.aoi_df).records.set_index("ref_des")
        assert records.loc["R1", "rule_code"] == RuleCode.R01_SUBDEPOSICAO      # pad 2 = 42%
        assert records.loc["R1", "worst_pad_no"] == "2"
        assert records.loc["C1", "rule_code"] == RuleCode.R02_SOBREDEPOSICAO    # pad 2 = 162%
        assert records.loc["U1", "rule_code"] == RuleCode.R03_ALTURA_CRITICA    # 60 µm
        assert records.loc["D1", "rule_code"] == RuleCode.R06_PICK_PLACE_POLARITY
        assert records.loc["X1", "rule_code"] == RuleCode.R00_SEM_REGISTRO_SPI
        assert "Q1" not in records.index  # falso chamado filtrado no ETL
        assert str(records.loc["R1", "inspected_at"]) == "2026-11-30 08:01:00"

    def test_recipe_enriches_part_data_and_polarity_note(self, engine):
        spi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Volume_Percent": 100.0}])
        aoi = pd.DataFrame([{"Panel_Barcode": "P1", "RefDes": "R1", "Defect_Type": "Polarity"}])
        recipe = parse_aoi_recipe_xlsx(make_recipe_xlsx()).recipes
        record = engine.run_diagnostics(spi, aoi, recipe).records.iloc[0]
        assert record["part_name"] == "RES-10K"
        assert record["package_type"] == "0402"
        assert "não marca inspeção de polaridade" in record["action_detail"]


class TestAnalyzeBatch:
    def test_batch_statistics(self, engine):
        ingestion = ingest_inspection_datasets(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
        analysis = engine.analyze_batch(ingestion)
        stats = analysis.statistics
        assert stats.total_boards == 4               # PNL-001..003 + PNL-009 (só AOI)
        assert stats.defective_boards == 3
        assert stats.first_pass_yield_pct == pytest.approx(25.0)
        assert stats.total_opportunities == 8        # pads SPI
        assert stats.total_real_defects == 5
        assert stats.defect_ppm == pytest.approx(5 / 8 * 1e6)
        assert stats.false_call_ppm == pytest.approx(2 / 8 * 1e6)
        volumes = [98, 42, 100, 162, 101, 100, 99, 100]
        assert stats.spi_volume_mean == pytest.approx(sum(volumes) / 8, abs=1e-3)
        assert stats.spi_volume_std == pytest.approx(pd.Series(volumes).std(), abs=1e-3)

    def test_paretos(self, engine):
        ingestion = ingest_inspection_datasets(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
        analysis = engine.analyze_batch(ingestion)
        top = analysis.root_cause_pareto.iloc[0]
        assert top["category"] == Machine.STENCIL_PRINTER
        assert top["count"] == 3
        assert analysis.root_cause_pareto["cum_pct"].iloc[-1] == pytest.approx(100.0)
        assert analysis.component_pareto["count"].sum() == 5


def test_from_parameters_uses_db_thresholds():
    class Params:
        min_volume_pct, max_volume_pct, max_offset_um, min_height_um = 60.0, 140.0, 50.0, 90.0

    engine = SMTDeterministicEngine.from_parameters(Params())
    assert (engine.min_vol, engine.max_vol, engine.max_offset_um, engine.min_height_um) == (60, 140, 50, 90)
    assert engine.evaluate_root_cause("Bridge", 55.0).rule_code == RuleCode.R01_SUBDEPOSICAO
