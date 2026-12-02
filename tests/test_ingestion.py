from io import BytesIO, StringIO

import pandas as pd
import pytest

from core.ingestion import (
    aggregate_spi_worst_case,
    canonicalize_columns,
    compute_pair_hash,
    ingest_inspection_datasets,
    parse_aoi_recipe_xlsx,
    split_false_calls,
    validate_and_load_aoi_data,
    validate_and_load_spi_data,
)
from tests.factories import KOHYOUNG_AOI_CSV, SAKI_SPI_CSV, make_recipe_xlsx, to_xlsx


class TestValidateAndLoadSpiData:
    def test_valid_csv_loads_and_normalizes_types(self):
        df = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\n  P1 , R1 ,85.5\n"))
        assert df.loc[0, "Panel_Barcode"] == "P1"
        assert df.loc[0, "RefDes"] == "R1"
        assert df.loc[0, "Volume_Percent"] == 85.5

    def test_missing_required_column_raises(self):
        with pytest.raises(ValueError, match="Colunas ausentes"):
            validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes\nP1,R1\n"))

    def test_non_numeric_volume_is_coerced_to_nan(self):
        df = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\nP1,R1,not-a-number\n"))
        assert pd.isna(df.loc[0, "Volume_Percent"])

    def test_formula_prefixed_barcode_is_neutralized(self):
        csv = StringIO('Panel_Barcode,RefDes,Volume_Percent\n=HYPERLINK("http://evil"),R1,50\n')
        assert validate_and_load_spi_data(csv).loc[0, "Panel_Barcode"].startswith("'=")

    @pytest.mark.parametrize("trigger", ["=cmd", "+1+1", "-1+1", "@SUM(1)"])
    def test_all_formula_trigger_characters_are_neutralized(self, trigger):
        df = validate_and_load_spi_data(StringIO(f"Panel_Barcode,RefDes,Volume_Percent\n{trigger},R1,50\n"))
        assert df.loc[0, "Panel_Barcode"] == f"'{trigger}"

    def test_normal_barcode_is_left_untouched(self):
        df = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\nPNL-12345,R1,50\n"))
        assert df.loc[0, "Panel_Barcode"] == "PNL-12345"

    def test_leading_zeros_in_barcode_are_preserved(self):
        df = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\n000123,R1,50\n"))
        assert df.loc[0, "Panel_Barcode"] == "000123"

    def test_saki_synonyms_are_mapped(self):
        df = validate_and_load_spi_data(StringIO(SAKI_SPI_CSV))
        for column in ("Panel_Barcode", "RefDes", "Volume_Percent", "Pad_No", "Height_um",
                       "Area_Pct", "Offset_X_um", "Offset_Y_um", "Job_Name", "Line_Name",
                       "Inspection_Time", "Lane"):
            assert column in df.columns
        assert pd.api.types.is_datetime64_any_dtype(df["Inspection_Time"])

    def test_semicolon_csv_with_decimal_comma(self):
        df = validate_and_load_spi_data(StringIO("Board_Barcode;Component;Volume_Pct\nP1;R1;85,5\n"))
        assert df.loc[0, "Volume_Percent"] == 85.5

    def test_rows_without_keys_are_dropped(self):
        df = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\n,R1,50\nP1,R1,60\n"))
        assert len(df) == 1

    def test_xlsx_is_supported(self):
        df = validate_and_load_spi_data(to_xlsx(SAKI_SPI_CSV, "spi.xlsx"))
        assert len(df) == 8
        assert df["Volume_Percent"].dtype == float


class TestCanonicalizeColumns:
    def test_header_matching_ignores_case_spacing_and_units(self):
        df = pd.DataFrame(columns=["board barcode", "COMPONENT", "Volume(%)", "Height (µm)"])
        renamed = canonicalize_columns(df, {
            "Panel_Barcode": ("Board_Barcode",),
            "RefDes": ("Component",),
            "Volume_Percent": ("Volume(%)",),
            "Height_um": ("Height(um)",),
        })
        assert list(renamed.columns) == ["Panel_Barcode", "RefDes", "Volume_Percent", "Height_um"]


class TestAggregateSpiWorstCase:
    def test_worst_pad_is_the_one_farthest_from_100(self):
        agg = aggregate_spi_worst_case(validate_and_load_spi_data(StringIO(SAKI_SPI_CSV))).set_index("RefDes")
        r1 = agg.loc["R1"]
        assert r1["Volume_Percent"] == 42.0
        assert r1["worst_pad_no"] == "2"
        assert r1["spi_min_volume_pct"] == 42.0
        assert r1["spi_max_volume_pct"] == 98.0
        assert r1["spi_avg_height_um"] == pytest.approx(115.0)
        assert r1["spi_avg_area_pct"] == pytest.approx(95.5)
        assert r1["spi_max_offset_um"] == pytest.approx((5**2 + 5**2) ** 0.5)
        assert r1["pad_count"] == 2

        c1 = agg.loc["C1"]
        assert c1["Volume_Percent"] == 162.0
        assert c1["spi_max_volume_pct"] == 162.0

    def test_one_row_per_component(self):
        agg = aggregate_spi_worst_case(validate_and_load_spi_data(StringIO(SAKI_SPI_CSV)))
        assert len(agg) == 5
        assert not agg.duplicated(subset=["Panel_Barcode", "RefDes"]).any()

    def test_component_level_report_without_pads(self):
        spi = validate_and_load_spi_data(StringIO("Panel_Barcode,RefDes,Volume_Percent\nP1,R1,70\nP1,R2,\n"))
        agg = aggregate_spi_worst_case(spi).set_index("RefDes")
        assert agg.loc["R1", "spi_min_volume_pct"] == 70.0
        assert pd.isna(agg.loc["R2", "Volume_Percent"])
        assert agg.loc["R1", "worst_pad_no"] is None


class TestValidateAndLoadAoiData:
    def test_valid_csv_loads_and_normalizes_types(self):
        df = validate_and_load_aoi_data(StringIO("Panel_Barcode,RefDes,Defect_Type\n P1 , R1 , Bridge \n"))
        assert (df.loc[0, "Panel_Barcode"], df.loc[0, "RefDes"], df.loc[0, "Defect_Type"]) == ("P1", "R1", "Bridge")

    def test_missing_required_column_raises(self):
        with pytest.raises(ValueError, match="Colunas ausentes"):
            validate_and_load_aoi_data(StringIO("Panel_Barcode,RefDes\nP1,R1\n"))

    def test_formula_prefixed_defect_type_is_neutralized(self):
        df = validate_and_load_aoi_data(StringIO("Panel_Barcode,RefDes,Defect_Type\nP1,R1,=cmd|'/c calc'\n"))
        assert df.loc[0, "Defect_Type"].startswith("'=")

    def test_kohyoung_crd_is_mapped_to_refdes(self):
        df = validate_and_load_aoi_data(StringIO(KOHYOUNG_AOI_CSV))
        assert {"RefDes", "Part_Name", "Package_Type", "Shift_X_um", "Judgment"} <= set(df.columns)


class TestSplitFalseCalls:
    def test_false_calls_are_separated_from_real_defects(self):
        aoi = validate_and_load_aoi_data(StringIO(KOHYOUNG_AOI_CSV))
        real, false_calls, non_defect = split_false_calls(aoi)
        assert len(real) == 5
        assert len(false_calls) == 2
        assert non_defect == 0
        assert set(real["Judgment"]) == {"NG"}

    @pytest.mark.parametrize("label", ["False Call", "FALSE_CALL", "false-call", "FC", "Falso Chamado"])
    def test_false_call_label_variants(self, label):
        aoi = validate_and_load_aoi_data(
            StringIO(f"Panel_Barcode,RefDes,Defect_Type,Judgment\nP1,R1,Bridge,{label}\n")
        )
        real, false_calls, _ = split_false_calls(aoi)
        assert real.empty and len(false_calls) == 1

    def test_ok_rows_are_neither_real_nor_false_calls(self):
        aoi = validate_and_load_aoi_data(
            StringIO("Panel_Barcode,RefDes,Defect_Type,Judgment\nP1,R1,,OK\nP1,R2,Bridge,NG\n")
        )
        real, false_calls, non_defect = split_false_calls(aoi)
        assert (len(real), len(false_calls), non_defect) == (1, 0, 1)

    def test_without_judgment_all_rows_are_real(self):
        aoi = validate_and_load_aoi_data(StringIO("Panel_Barcode,RefDes,Defect_Type\nP1,R1,Bridge\n"))
        real, false_calls, _ = split_false_calls(aoi)
        assert len(real) == 1 and false_calls.empty


class TestParseAoiRecipeXlsx:
    def test_reads_job_name_from_a2_and_filters_body_rows(self):
        recipe = parse_aoi_recipe_xlsx(make_recipe_xlsx("JOB-A"))
        assert recipe.job_name == "JOB-A"
        assert recipe.rows_read == 4
        assert recipe.body_rows == 3
        table = recipe.recipes.set_index("crd")
        assert list(table.index) == ["R1", "D1", "U1"]
        assert bool(table.loc["D1", "use_polarity"]) is True
        assert bool(table.loc["R1", "use_polarity"]) is False
        assert table.loc["U1", "pad_count"] == 33
        assert table.loc["U1", "package_type"] == "QFN32"

    def test_records_are_plain_python_values(self):
        records = parse_aoi_recipe_xlsx(make_recipe_xlsx()).records()
        assert records[0] == {
            "crd": "R1", "part_name": "RES-10K", "package_type": "0402", "pad_count": 2, "use_polarity": False,
        }

    def test_missing_job_name_raises(self):
        buffer = BytesIO()
        with pd.ExcelWriter(buffer, engine="openpyxl") as writer:
            pd.DataFrame([{"Inspection Type": "body", "CRD": "R1"}]).to_excel(writer, index=False, startrow=3)
        with pytest.raises(ValueError, match="Job Name"):
            parse_aoi_recipe_xlsx(BytesIO(buffer.getvalue()))


class TestIngestInspectionDatasets:
    def test_etl_report_metrics(self, saki_spi, kohyoung_aoi):
        result = ingest_inspection_datasets(saki_spi, kohyoung_aoi, "spi.csv", "aoi.csv")
        report = result.report
        assert report.spi_rows_read == 8
        assert report.spi_components == 5
        assert report.spi_pads_aggregated == 3
        assert report.spi_has_pad_granularity
        assert report.aoi_rows_read == 7
        assert report.aoi_false_calls_filtered == 2
        assert report.aoi_real_defects == report.valid_records == 5
        assert report.total_boards == 4
        assert report.job_name == "JOB-A"
        assert report.line_name == "SMT-01"
        assert str(report.inspected_date) == "2026-11-30"
        assert len(report.file_hash) == 64
        assert result.spi_filename == "spi.csv"

    def test_hash_depends_on_both_files_and_order(self):
        spi, aoi = SAKI_SPI_CSV.encode(), KOHYOUNG_AOI_CSV.encode()
        assert compute_pair_hash(spi, aoi) != compute_pair_hash(aoi, spi)
        assert compute_pair_hash(spi, aoi) == compute_pair_hash(spi, aoi)
        assert compute_pair_hash(spi, aoi) != compute_pair_hash(spi, aoi + b"\n")

    def test_csv_and_xlsx_produce_same_aggregation(self):
        from_csv = ingest_inspection_datasets(StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV))
        from_xlsx = ingest_inspection_datasets(
            to_xlsx(SAKI_SPI_CSV, "spi.xlsx"), to_xlsx(KOHYOUNG_AOI_CSV, "aoi.xlsx")
        )
        cols = ["Panel_Barcode", "RefDes", "spi_min_volume_pct", "spi_max_volume_pct"]
        pd.testing.assert_frame_equal(from_csv.spi_df[cols], from_xlsx.spi_df[cols])
        assert from_xlsx.report.aoi_false_calls_filtered == 2

    def test_reports_warnings_for_generic_formats(self):
        result = ingest_inspection_datasets(
            StringIO("Panel_Barcode,RefDes,Volume_Percent\nP1,R1,50\n"),
            StringIO("Panel_Barcode,RefDes,Defect_Type\nP1,R1,Bridge\n"),
        )
        assert result.report.inspected_date is None
        assert any("Pad_No" in w for w in result.report.warnings)
        assert any("Judgment" in w for w in result.report.warnings)


class TestAutomaticDateAndShift:
    def test_date_comes_from_inspection_time_not_today(self, saki_spi, kohyoung_aoi):
        report = ingest_inspection_datasets(saki_spi, kohyoung_aoi).report
        assert str(report.inspected_date) == "2026-11-30"

    @pytest.mark.parametrize("spi_name, aoi_name, expected", [
        ("SPI_JOB-A_T1.csv", "aoi.csv", "T1"),
        ("spi.csv", "AOI-t2-20261130.csv", "T2"),
        ("relatorio_T3_spi.csv", "aoi.csv", "T3"),
        ("spi_T4.csv", "aoi.csv", None),
        ("SPIT1.csv", "aoi.csv", None),
    ])
    def test_shift_from_filename(self, spi_name, aoi_name, expected):
        result = ingest_inspection_datasets(
            StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), spi_name, aoi_name
        )
        assert result.report.shift == expected

    def test_shift_from_column_wins_over_filename(self):
        spi = "Panel_Barcode,RefDes,Volume_Percent,Turno,Inspection_Time\nP1,R1,100,2,2026-12-01 07:00:00\n"
        aoi = "Panel_Barcode,RefDes,Defect_Type\nP1,R1,Bridge\n"
        result = ingest_inspection_datasets(StringIO(spi), StringIO(aoi), "spi_T1.csv", "aoi.csv")
        assert result.report.shift == "T2"
        assert str(result.report.inspected_date) == "2026-12-01"

    def test_detected_shift_is_persisted_when_not_overridden(self):
        from sqlalchemy import select

        from database.connection import session_scope
        from database.models import InspectionBatch
        from services import batch_service

        batch_service.import_inspection_batch(
            StringIO(SAKI_SPI_CSV), StringIO(KOHYOUNG_AOI_CSV), imported_by="ana",
            spi_filename="spi_T2.csv", aoi_filename="aoi_T2.csv",
        )
        with session_scope() as session:
            assert session.scalar(select(InspectionBatch)).shift == "T2"
