"""Pipeline ETL heterogêneo de relatórios de inspeção SMT (.csv / .xlsx).

Etapas (ciclo de Ciência de Dados):
1. Coleta   — leitura de CSV/XLSX, mapeamento de sinônimos de colunas
              (SAKI 3Si-LD2, Koh Young KSmart2 e formato genérico).
2. Limpeza  — tipagem, descarte de linhas sem chave, neutralização de
              CSV/Formula Injection, agregação worst-case por pad (SPI) e
              remoção de falsos chamados (AOI).
O resultado é um `IngestionResult` com os DataFrames limpos e um `ETLReport`.
"""

from __future__ import annotations

import hashlib
import io
import re
import unicodedata
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Optional, TextIO, Union

import numpy as np
import pandas as pd

from config.settings import REQUIRED_AOI_COLUMNS, REQUIRED_SPI_COLUMNS
from core.contracts import ETLReport

FileSource = Union[str, Path, BinaryIO, TextIO]

# Caracteres que o Excel/LibreOffice interpretam como início de fórmula.
_FORMULA_TRIGGER_CHARS = ("=", "+", "-", "@", "\t", "\r")
_EXCEL_EXTENSIONS = (".xlsx", ".xlsm", ".xls")
_ZIP_MAGIC = b"PK\x03\x04"

SPI_COLUMN_SYNONYMS: Mapping[str, tuple[str, ...]] = {
    "Panel_Barcode": ("Panel_Barcode", "Board_Barcode", "Barcode", "Panel_ID", "Board_ID", "PCB_Barcode"),
    "RefDes": ("RefDes", "Ref_Des", "Component", "Component_Name", "CRD", "Location"),
    "Volume_Percent": ("Volume_Percent", "Volume_Pct", "Volume(%)", "Volume", "Vol_Pct"),
    "Area_Pct": ("Area_Pct", "Area_Percent", "Area(%)", "Area"),
    "Height_um": ("Height_um", "Height(um)", "Height_µm", "Height"),
    "Offset_X_um": ("Offset_X_um", "Offset_X", "OffsetX", "X_Offset", "Offset_X(um)"),
    "Offset_Y_um": ("Offset_Y_um", "Offset_Y", "OffsetY", "Y_Offset", "Offset_Y(um)"),
    "Pad_No": ("Pad_No", "Pad_Number", "Pad_ID", "Pad", "Pin_No"),
    "Job_Name": ("Job_Name", "Job", "Program_Name", "Model_Name"),
    "Line_Name": ("Line_Name", "Line"),
    "Inspection_Time": ("Inspection_Time", "Inspection_DateTime", "Inspected_At", "DateTime", "Date_Time", "Timestamp"),
    "Lane": ("Lane",),
    "Work_Shift": ("Work_Shift", "Turno", "Shift_Name", "Shift_Code", "Shift_No"),
}

AOI_COLUMN_SYNONYMS: Mapping[str, tuple[str, ...]] = {
    "Panel_Barcode": ("Panel_Barcode", "Board_Barcode", "Barcode", "Panel_ID", "Board_ID", "PCB_Barcode"),
    "RefDes": ("RefDes", "Ref_Des", "CRD", "Component", "Component_Name", "Location"),
    "Part_Name": ("Part_Name", "Part", "Part_Number", "Part_No"),
    "Package_Type": ("Package_Type", "Package", "PKG"),
    "Defect_Type": ("Defect_Type", "Defect", "Defect_Name", "Defect_Code", "Error_Type"),
    "Shift_X_um": ("Shift_X_um", "Shift_X", "ShiftX", "Offset_X_um", "Offset_X"),
    "Shift_Y_um": ("Shift_Y_um", "Shift_Y", "ShiftY", "Offset_Y_um", "Offset_Y"),
    "Judgment": ("Judgment", "Judgement", "Result", "Review_Result", "Operator_Judgment"),
    "Inspection_Time": ("Inspection_Time", "Inspection_DateTime", "Inspected_At", "DateTime", "Date_Time", "Timestamp"),
    "Job_Name": ("Job_Name", "Job", "Program_Name", "Model_Name"),
    "Line_Name": ("Line_Name", "Line"),
    "Work_Shift": ("Work_Shift", "Turno", "Shift_Name", "Shift_Code", "Shift_No"),
}

RECIPE_COLUMN_SYNONYMS: Mapping[str, tuple[str, ...]] = {
    "Inspection_Type": ("Inspection_Type", "Insp_Type", "Inspection Type"),
    "CRD": ("CRD", "RefDes", "Component", "Location"),
    "Part_Name": ("Part_Name", "Part Name", "Part_Number", "Part"),
    "Package_Type": ("Package_Type", "Package Type", "Package"),
    "Pad_Count": ("Pad_Count", "Pad Count", "Pads", "Pin_Count", "Pins"),
    "Use_Polarity": ("Use_Polarity", "Use Polarity", "Polarity"),
}

_SPI_TEXT_COLUMNS = ("Panel_Barcode", "RefDes", "Pad_No", "Job_Name", "Line_Name", "Lane", "Work_Shift")
_SPI_NUMERIC_COLUMNS = ("Volume_Percent", "Area_Pct", "Height_um", "Offset_X_um", "Offset_Y_um")
_AOI_TEXT_COLUMNS = ("Panel_Barcode", "RefDes", "Part_Name", "Package_Type", "Defect_Type", "Job_Name", "Line_Name", "Work_Shift")
_AOI_NUMERIC_COLUMNS = ("Shift_X_um", "Shift_Y_um")

_FALSE_CALL_LABELS = frozenset({"falsecall", "false", "fc", "falsochamado", "falsoalarme", "falsealarm", "pseudo"})
_NG_LABELS = frozenset({"ng", "nogood", "defect", "defeito", "fail", "real", "realdefect", "reject", "repair"})
_TRUE_LABELS = frozenset({"y", "yes", "true", "1", "o", "use", "used", "sim", "s", "on", "x"})


# --------------------------------------------------------------------------- #
# Utilitários
# --------------------------------------------------------------------------- #
def _neutralize_formula_injection(series: pd.Series) -> pd.Series:
    """Neutraliza CSV/Formula Injection (CWE-1236) prefixando com aspas simples
    qualquer valor que comece com um caractere interpretado como fórmula pelo
    Excel/LibreOffice. Protege relatórios exportados (`to_csv`) e o banco
    contra valores vindos de arquivos de origem não totalmente confiável.
    """
    return series.apply(
        lambda value: f"'{value}" if isinstance(value, str) and value.startswith(_FORMULA_TRIGGER_CHARS) else value
    )


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _column_key(name: object) -> str:
    """Chave canônica de cabeçalho: minúsculo, sem acento, µ→u, separadores → '_'."""
    text = _strip_accents(str(name).replace("µ", "u").replace("μ", "u")).lower().strip()
    return re.sub(r"[^a-z0-9%]+", "_", text).strip("_")


def canonicalize_columns(df: pd.DataFrame, synonyms: Mapping[str, Iterable[str]]) -> pd.DataFrame:
    """Renomeia colunas de origem para o nome canônico usando a tabela de sinônimos.
    A primeira coluna de origem compatível vence; colunas desconhecidas são mantidas."""
    source_by_key: dict[str, str] = {}
    for column in df.columns:
        source_by_key.setdefault(_column_key(column), column)

    rename: dict[str, str] = {}
    used: set[str] = set()
    for canonical, aliases in synonyms.items():
        for alias in (canonical, *aliases):
            source = source_by_key.get(_column_key(alias))
            if source is not None and source not in used:
                rename[source] = canonical
                used.add(source)
                break
    return df.rename(columns=rename)


def _read_source(file_source: FileSource, filename: Optional[str] = None) -> tuple[bytes, str]:
    """Lê todos os bytes da fonte (caminho, upload do Streamlit ou buffer)."""
    if isinstance(file_source, (str, Path)):
        path = Path(file_source)
        return path.read_bytes(), filename or path.name
    if hasattr(file_source, "seek"):
        file_source.seek(0)
    content = file_source.read()
    raw = content.encode("utf-8") if isinstance(content, str) else bytes(content)
    return raw, filename or str(getattr(file_source, "name", "") or "")


def _source_name(file_source: FileSource, filename: Optional[str] = None) -> Optional[str]:
    if filename:
        return filename
    if isinstance(file_source, (str, Path)):
        return Path(file_source).name
    name = getattr(file_source, "name", None)
    return Path(str(name)).name if name else None


def _is_excel(raw: bytes, filename: str) -> bool:
    return filename.lower().endswith(_EXCEL_EXTENSIONS) or raw.startswith(_ZIP_MAGIC)


def _decode_csv(raw: bytes) -> str:
    for encoding in ("utf-8-sig", "cp1252", "latin-1"):
        try:
            return raw.decode(encoding)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", errors="replace")


def _read_tabular(raw: bytes, filename: str) -> pd.DataFrame:
    """Lê CSV (delimitador `,` `;` ou TAB) ou XLSX preservando identificadores como texto."""
    if _is_excel(raw, filename):
        df = pd.read_excel(io.BytesIO(raw), dtype=str)
    else:
        text = _decode_csv(raw)
        header = text.splitlines()[0] if text else ""
        separator = ","
        if header.count(",") == 0:
            separator = ";" if header.count(";") > header.count("\t") else ("\t" if "\t" in header else ",")
        df = pd.read_csv(io.StringIO(text), sep=separator, dtype=str, skipinitialspace=False)
    df.columns = [str(c).strip() for c in df.columns]
    return df.dropna(how="all")


def _clean_text(series: pd.Series) -> pd.Series:
    return series.fillna("").astype(str).str.strip()


def _to_number(series: pd.Series) -> pd.Series:
    if pd.api.types.is_numeric_dtype(series):
        return series.astype(float)
    text = series.astype("string").str.strip().str.replace("%", "", regex=False).str.replace(",", ".", regex=False)
    return pd.to_numeric(text, errors="coerce").astype(float)


def _to_datetime(series: pd.Series) -> pd.Series:
    return pd.to_datetime(series, errors="coerce", format="mixed")


def compute_pair_hash(spi_bytes: bytes, aoi_bytes: bytes) -> str:
    """SHA-256 do par SPI+AOI (ordem fixa e sem ambiguidade de concatenação)."""
    digest = hashlib.sha256()
    digest.update(hashlib.sha256(spi_bytes).digest())
    digest.update(hashlib.sha256(aoi_bytes).digest())
    return digest.hexdigest()


def _prepare(
    df: pd.DataFrame,
    required: set[str],
    text_columns: Iterable[str],
    numeric_columns: Iterable[str],
    label: str,
) -> tuple[pd.DataFrame, int]:
    missing = required - set(df.columns)
    if missing:
        raise ValueError(f"Relatório {label} inválido. Colunas ausentes: {sorted(missing)}")

    df = df.copy()
    for column in text_columns:
        if column in df.columns:
            df[column] = _clean_text(df[column])
    for column in numeric_columns:
        if column in df.columns:
            df[column] = _to_number(df[column])
    if "Inspection_Time" in df.columns:
        df["Inspection_Time"] = _to_datetime(df["Inspection_Time"])

    valid_keys = (df["Panel_Barcode"] != "") & (df["RefDes"] != "")
    dropped = int((~valid_keys).sum())
    df = df.loc[valid_keys].reset_index(drop=True)

    for column in text_columns:
        if column in df.columns:
            df[column] = _neutralize_formula_injection(df[column])
    return df, dropped


_SHIFT_IN_FILENAME = re.compile(r"(?<![A-Za-z0-9])T([123])(?![A-Za-z0-9])", re.IGNORECASE)
_SHIFT_VALUE = re.compile(r"^\s*(?:T|TURNO|SHIFT)?\s*0*([123])\s*$", re.IGNORECASE)


def normalize_shift(value: object) -> Optional[str]:
    """'T1', 't2', 'Turno 3', '1' -> 'T1' | 'T2' | 'T3'; demais valores -> None."""
    match = _SHIFT_VALUE.match(str(value)) if value is not None else None
    return f"T{match.group(1)}" if match else None


def detect_shift_from_filename(*names: Optional[str]) -> Optional[str]:
    """Extrai o turno de nomes como 'SPI_JOB_T1.csv' ou 'aoi-t2-20261130.xlsx'."""
    for name in names:
        stem = Path(name).stem if name else ""
        # '_' conta como separador (o lookbehind/lookahead de \w o trataria como letra).
        match = _SHIFT_IN_FILENAME.search(stem.replace("_", " "))
        if match:
            return f"T{match.group(1)}"
    return None


def _most_frequent(*series: Optional[pd.Series]) -> Optional[str]:
    parts = [s for s in series if s is not None]
    if not parts:
        return None
    values = pd.concat(parts, ignore_index=True).dropna().astype(str).str.strip()
    values = values[values != ""]
    return None if values.empty else str(values.mode().iloc[0])


# --------------------------------------------------------------------------- #
# Adaptador SPI (SAKI 3Si-LD2 / genérico)
# --------------------------------------------------------------------------- #
def _load_spi(file_source: FileSource, filename: Optional[str] = None) -> tuple[pd.DataFrame, bytes, int, int]:
    raw, name = _read_source(file_source, filename)
    df = canonicalize_columns(_read_tabular(raw, name), SPI_COLUMN_SYNONYMS)
    rows_read = len(df)
    df, dropped = _prepare(df, REQUIRED_SPI_COLUMNS, _SPI_TEXT_COLUMNS, _SPI_NUMERIC_COLUMNS, "SPI")
    return df, raw, rows_read, dropped


def validate_and_load_spi_data(file_source: FileSource, filename: Optional[str] = None) -> pd.DataFrame:
    """Lê e valida o relatório SPI na granularidade original (pad ou componente)."""
    return _load_spi(file_source, filename)[0]


def aggregate_spi_worst_case(spi_df: pd.DataFrame) -> pd.DataFrame:
    """Agrega medições por pad em um registro por (Panel_Barcode, RefDes).

    Worst-case pad: o pad cujo volume está mais distante de 100% define
    `Volume_Percent` e `worst_pad_no`. São preservados o volume mínimo
    (subdeposição), o máximo (sobredeposição), as médias de altura/área e o
    deslocamento máximo (módulo do vetor X/Y).
    """
    keys = ["Panel_Barcode", "RefDes"]
    df = spi_df.copy()
    for column in ("Height_um", "Area_Pct", "Offset_X_um", "Offset_Y_um"):
        if column not in df.columns:
            df[column] = np.nan
    if "Pad_No" not in df.columns:
        df["Pad_No"] = None

    offset_x, offset_y = df["Offset_X_um"], df["Offset_Y_um"]
    both_missing = offset_x.isna() & offset_y.isna()
    df["_offset"] = np.hypot(offset_x.fillna(0.0), offset_y.fillna(0.0)).where(~both_missing)
    # NaN recebe -1 para que `idxmax` funcione mesmo em grupos sem volume medido.
    df["_deviation"] = (df["Volume_Percent"] - 100.0).abs().fillna(-1.0)

    grouped = df.groupby(keys, sort=False)
    worst = df.loc[grouped["_deviation"].idxmax(), keys + ["Volume_Percent", "Pad_No"]].rename(
        columns={"Pad_No": "worst_pad_no"}
    )

    aggregations: dict[str, tuple[str, str]] = {
        "spi_min_volume_pct": ("Volume_Percent", "min"),
        "spi_max_volume_pct": ("Volume_Percent", "max"),
        "spi_avg_height_um": ("Height_um", "mean"),
        "spi_avg_area_pct": ("Area_Pct", "mean"),
        "spi_max_offset_um": ("_offset", "max"),
        "pad_count": ("Volume_Percent", "size"),
    }
    for column in ("Job_Name", "Line_Name", "Lane"):
        if column in df.columns:
            aggregations[column] = (column, "first")
    if "Inspection_Time" in df.columns:
        aggregations["Inspection_Time"] = ("Inspection_Time", "min")

    stats = grouped.agg(**aggregations).reset_index()
    result = worst.merge(stats, on=keys, how="left").reset_index(drop=True)
    result["worst_pad_no"] = result["worst_pad_no"].where(result["worst_pad_no"].notna(), None)
    return result


# --------------------------------------------------------------------------- #
# Adaptador AOI (Koh Young KSmart2 / genérico)
# --------------------------------------------------------------------------- #
def _load_aoi(file_source: FileSource, filename: Optional[str] = None) -> tuple[pd.DataFrame, bytes, int, int]:
    raw, name = _read_source(file_source, filename)
    df = canonicalize_columns(_read_tabular(raw, name), AOI_COLUMN_SYNONYMS)
    rows_read = len(df)
    df, dropped = _prepare(df, REQUIRED_AOI_COLUMNS, _AOI_TEXT_COLUMNS, _AOI_NUMERIC_COLUMNS, "AOI")
    if "Judgment" in df.columns:
        df["Judgment"] = _clean_text(df["Judgment"])
    return df, raw, rows_read, dropped


def validate_and_load_aoi_data(file_source: FileSource, filename: Optional[str] = None) -> pd.DataFrame:
    """Lê e valida o relatório AOI completo (inclui falsos chamados, se houver)."""
    return _load_aoi(file_source, filename)[0]


def _judgment_key(series: pd.Series) -> pd.Series:
    return series.fillna("").astype(str).map(_strip_accents).str.lower().str.replace(r"[^a-z0-9]", "", regex=True)


def split_false_calls(aoi_df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, int]:
    """Separa defeitos reais (NG) de falsos chamados da AOI.

    Retorna (defeitos_reais, falsos_chamados, linhas_sem_defeito). Sem coluna
    `Judgment`, todas as linhas são tratadas como defeitos reais. Julgamento
    vazio com `Defect_Type` preenchido é tratado conservadoramente como NG.
    """
    if "Judgment" not in aoi_df.columns:
        return aoi_df.reset_index(drop=True), aoi_df.iloc[0:0].copy(), 0

    judgment = _judgment_key(aoi_df["Judgment"])
    false_mask = judgment.isin(_FALSE_CALL_LABELS)
    real_mask = judgment.isin(_NG_LABELS) | ((judgment == "") & (aoi_df["Defect_Type"] != ""))
    non_defect = int((~false_mask & ~real_mask).sum())
    return (
        aoi_df.loc[real_mask].reset_index(drop=True),
        aoi_df.loc[false_mask].reset_index(drop=True),
        non_defect,
    )


# --------------------------------------------------------------------------- #
# Adaptador de Receita AOI (cobertura Koh Young .xlsx)
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class RecipeImport:
    job_name: str
    recipes: pd.DataFrame  # crd, part_name, package_type, pad_count, use_polarity
    rows_read: int
    body_rows: int

    def records(self) -> list[dict[str, object]]:
        frame = self.recipes.astype(object).where(self.recipes.notna(), None)
        return frame.to_dict(orient="records")  # type: ignore[return-value]


def _parse_bool(series: pd.Series) -> pd.Series:
    return _judgment_key(series).isin(_TRUE_LABELS)


def _extract_job_name(header_block: pd.DataFrame) -> str:
    if header_block.shape[0] < 2:
        return ""
    cell = header_block.iat[1, 0]
    text = "" if pd.isna(cell) else str(cell).strip()
    cleaned = re.sub(r"^\s*job\s*name\s*[:=\-]?\s*", "", text, flags=re.IGNORECASE).strip()
    if not cleaned and header_block.shape[1] > 1 and pd.notna(header_block.iat[1, 1]):
        cleaned = str(header_block.iat[1, 1]).strip()
    return cleaned


def parse_aoi_recipe_xlsx(file_source: FileSource, filename: Optional[str] = None) -> RecipeImport:
    """Lê a planilha de cobertura da Koh Young.

    Layout esperado: `Job Name` na célula A2 e cabeçalho da tabela na linha 4
    (`header=3`). Mantém apenas linhas com `Inspection Type == 'body'`.
    """
    raw, _ = _read_source(file_source, filename)
    header_block = pd.read_excel(io.BytesIO(raw), header=None, nrows=3, dtype=str)
    job_name = _neutralize_formula_injection(pd.Series([_extract_job_name(header_block)])).iloc[0]
    if not job_name:
        raise ValueError("Receita AOI inválida: 'Job Name' não encontrado na célula A2.")

    table = pd.read_excel(io.BytesIO(raw), header=3, dtype=str)
    table.columns = [str(c).strip() for c in table.columns]
    table = canonicalize_columns(table.dropna(how="all"), RECIPE_COLUMN_SYNONYMS)
    missing = {"Inspection_Type", "CRD"} - set(table.columns)
    if missing:
        raise ValueError(f"Receita AOI inválida. Colunas ausentes: {sorted(missing)}")

    rows_read = len(table)
    body = table.loc[_clean_text(table["Inspection_Type"]).str.lower() == "body"].copy()
    body["CRD"] = _clean_text(body["CRD"])
    body = body.loc[body["CRD"] != ""].drop_duplicates(subset="CRD", keep="first")

    def text_or_none(column: str) -> pd.Series:
        if column not in body.columns:
            return pd.Series([None] * len(body), index=body.index, dtype=object)
        cleaned = _neutralize_formula_injection(_clean_text(body[column]))
        return cleaned.where(cleaned != "", None)

    if "Pad_Count" in body.columns:
        pad_count: list[Optional[int]] = [
            None if pd.isna(v) else int(round(v)) for v in _to_number(body["Pad_Count"])
        ]
    else:
        pad_count = [None] * len(body)
    use_polarity = (
        _parse_bool(body["Use_Polarity"])
        if "Use_Polarity" in body.columns
        else pd.Series(False, index=body.index)
    )
    recipes = pd.DataFrame(
        {
            "crd": _neutralize_formula_injection(body["CRD"]).to_numpy(),
            "part_name": text_or_none("Part_Name").to_numpy(),
            "package_type": text_or_none("Package_Type").to_numpy(),
            "pad_count": pd.Series(pad_count, dtype=object).to_numpy(),
            "use_polarity": use_polarity.astype(bool).to_numpy(),
        }
    )
    return RecipeImport(job_name=str(job_name), recipes=recipes, rows_read=rows_read, body_rows=len(recipes))


# --------------------------------------------------------------------------- #
# Ponto de entrada do ETL
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class IngestionResult:
    spi_raw_df: pd.DataFrame       # SPI limpo na granularidade original (pad/componente)
    spi_df: pd.DataFrame           # SPI agregado worst-case por componente
    aoi_raw_df: pd.DataFrame       # AOI limpo completo (NG + falsos chamados + OK)
    aoi_df: pd.DataFrame           # AOI apenas com defeitos reais (NG)
    aoi_false_call_df: pd.DataFrame
    report: ETLReport
    spi_filename: Optional[str] = None
    aoi_filename: Optional[str] = None


def ingest_inspection_datasets(
    spi_source: FileSource,
    aoi_source: FileSource,
    spi_filename: Optional[str] = None,
    aoi_filename: Optional[str] = None,
) -> IngestionResult:
    """Coleta + limpeza dos relatórios SPI e AOI de um mesmo lote."""
    spi_raw, spi_bytes, spi_rows, spi_dropped = _load_spi(spi_source, spi_filename)
    aoi_all, aoi_bytes, aoi_rows, aoi_dropped = _load_aoi(aoi_source, aoi_filename)

    spi_agg = aggregate_spi_worst_case(spi_raw)
    aoi_real, aoi_false, non_defect = split_false_calls(aoi_all)

    warnings: list[str] = []
    has_pads = "Pad_No" in spi_raw.columns
    if not has_pads:
        warnings.append("SPI sem coluna Pad_No: cada linha tratada como um componente.")
    if "Judgment" not in aoi_all.columns:
        warnings.append("AOI sem coluna Judgment: todos os registros tratados como defeitos reais (NG).")
    nan_volumes = int(spi_raw["Volume_Percent"].isna().sum())
    if nan_volumes:
        warnings.append(f"{nan_volumes} medição(ões) SPI com volume não numérico.")

    times = [df["Inspection_Time"] for df in (spi_raw, aoi_all) if "Inspection_Time" in df.columns]
    valid_times = pd.concat(times).dropna() if times else pd.Series(dtype="datetime64[ns]")
    if valid_times.empty:
        warnings.append("Sem Inspection_Time nos relatórios: data do lote deverá ser informada.")
        inspected_date = None
    else:
        # Dia mais frequente (empate: o mais antigo): robusto a registros fora de turno.
        inspected_date = pd.to_datetime(valid_times).dt.date.value_counts().sort_index().idxmax()

    shift = normalize_shift(_most_frequent(aoi_all.get("Work_Shift"), spi_raw.get("Work_Shift")))
    if shift is None:
        shift = detect_shift_from_filename(spi_filename, aoi_filename, _source_name(spi_source), _source_name(aoi_source))

    boards = pd.concat([spi_raw["Panel_Barcode"], aoi_all["Panel_Barcode"]], ignore_index=True)
    report = ETLReport(
        file_hash=compute_pair_hash(spi_bytes, aoi_bytes),
        spi_rows_read=spi_rows,
        spi_invalid_rows_dropped=spi_dropped,
        spi_components=len(spi_agg),
        spi_pads_aggregated=len(spi_raw) - len(spi_agg),
        spi_has_pad_granularity=has_pads,
        aoi_rows_read=aoi_rows,
        aoi_invalid_rows_dropped=aoi_dropped,
        aoi_false_calls_filtered=len(aoi_false),
        aoi_non_defect_rows=non_defect,
        aoi_real_defects=len(aoi_real),
        total_boards=int(boards.nunique()),
        job_name=_most_frequent(aoi_all.get("Job_Name"), spi_raw.get("Job_Name")),
        line_name=_most_frequent(aoi_all.get("Line_Name"), spi_raw.get("Line_Name")),
        inspected_date=inspected_date,
        shift=shift,
        warnings=tuple(warnings),
    )
    return IngestionResult(
        spi_raw_df=spi_raw,
        spi_df=spi_agg,
        aoi_raw_df=aoi_all,
        aoi_df=aoi_real,
        aoi_false_call_df=aoi_false,
        report=report,
        spi_filename=_source_name(spi_source, spi_filename),
        aoi_filename=_source_name(aoi_source, aoi_filename),
    )
