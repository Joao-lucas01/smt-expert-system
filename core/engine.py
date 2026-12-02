"""Motor determinístico de diagnóstico de causa raiz SPI × AOI.

Pseudocódigo (lista de decisão ordenada — a primeira regra verdadeira vence):

    PARA cada defeito real d da AOI:
        s ← medição SPI worst-case de (d.placa, d.componente)
        SE s não existe                         → R00_SEM_REGISTRO_SPI
        SENÃO SE s.vol_min < VOL_MIN            → R01_SUBDEPOSICAO        (Impressora)
        SENÃO SE s.vol_max > VOL_MAX            → R02_SOBREDEPOSICAO      (Impressora)
        SENÃO SE s.altura_média < ALTURA_MIN    → R03_ALTURA_CRITICA      (Impressora)
        SENÃO SE d.tipo = Missing               → R04_PICK_PLACE_MISSING  (Pick & Place)
        SENÃO SE d.tipo = Shift                 → R05_PICK_PLACE_SHIFT    (Pick & Place)
        SENÃO SE d.tipo = Polarity              → R06_PICK_PLACE_POLARITY (Pick & Place)
        SENÃO SE d.tipo = Tombstone             → R07_REFLOW_TOMBSTONE    (Forno/Posicionadora)
        SENÃO SE d.tipo = Bridge                → R08_REFLOW_BRIDGE       (Forno)
        SENÃO SE d.tipo = Insufficient_Solder   → R09_INSUFFICIENT_SOLDA_NOMINAL (Forno)
        SENÃO                                   → R99_PADRAO_NAO_COBERTO

A implementação é vetorizada (pandas/numpy, sem `iterrows`): cada condição
é uma máscara booleana sobre todo o lote e `numpy.select` aplica a
precedência da lista acima em O(N).
"""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any, Callable, Optional

import numpy as np
import pandas as pd

from config.settings import (
    MAX_OFFSET_UM,
    MAX_SOLDER_VOLUME_PERCENT,
    MIN_HEIGHT_UM,
    MIN_SOLDER_VOLUME_PERCENT,
)
from core.contracts import BatchStatistics, RuleOutcome
from core.statistics import compute_batch_statistics, pareto_table

if TYPE_CHECKING:
    from core.ingestion import IngestionResult


class RuleCode(str, Enum):
    R00_SEM_REGISTRO_SPI = "R00_SEM_REGISTRO_SPI"
    R01_SUBDEPOSICAO = "R01_SUBDEPOSICAO"
    R02_SOBREDEPOSICAO = "R02_SOBREDEPOSICAO"
    R03_ALTURA_CRITICA = "R03_ALTURA_CRITICA"
    R04_PICK_PLACE_MISSING = "R04_PICK_PLACE_MISSING"
    R05_PICK_PLACE_SHIFT = "R05_PICK_PLACE_SHIFT"
    R06_PICK_PLACE_POLARITY = "R06_PICK_PLACE_POLARITY"
    R07_REFLOW_TOMBSTONE = "R07_REFLOW_TOMBSTONE"
    R08_REFLOW_BRIDGE = "R08_REFLOW_BRIDGE"
    R09_INSUFFICIENT_SOLDA_NOMINAL = "R09_INSUFFICIENT_SOLDA_NOMINAL"
    R99_PADRAO_NAO_COBERTO = "R99_PADRAO_NAO_COBERTO"


class Machine:
    STENCIL_PRINTER = "IMPRESSORA DE PASTA (STENCIL PRINTER)"
    PICK_AND_PLACE = "POSICIONADORA (PICK & PLACE)"
    REFLOW_OR_PLACEMENT = "FORNO DE REFUSÃO / POSICIONADORA"
    REFLOW = "FORNO DE REFUSÃO"
    PROCESS = "AVALIAÇÃO DE PROCESSO"
    UNKNOWN = "NÃO IDENTIFICADO"


class Severity:
    CRITICAL = "Crítica"
    HIGH = "Alta"
    MEDIUM = "Média"
    LOW = "Baixa"


SEVERITY_ORDER = (Severity.CRITICAL, Severity.HIGH, Severity.MEDIUM, Severity.LOW)


class DefectCategory(str, Enum):
    INSUFFICIENT_SOLDER = "Insufficient_Solder"
    BRIDGE = "Bridge"
    SHIFT = "Shift"
    MISSING = "Missing"
    TOMBSTONE = "Tombstone"
    POLARITY = "Polarity"
    OTHER = "Other"


_DEFECT_SYNONYMS: dict[DefectCategory, frozenset[str]] = {
    DefectCategory.INSUFFICIENT_SOLDER: frozenset({
        "insufficient_solder", "insufficient", "solda_insuficiente", "insuficiente",
        "pouca_solda", "low_solder", "insufficient_paste",
    }),
    DefectCategory.BRIDGE: frozenset({
        "bridge", "bridging", "solder_bridge", "curto", "curto_circuito", "short", "ponte",
    }),
    DefectCategory.SHIFT: frozenset({
        "shift", "deslocamento", "desalinhado", "misalignment", "misaligned", "offset", "skew",
    }),
    DefectCategory.MISSING: frozenset({
        "missing", "ausente", "ausencia", "faltante", "missing_part", "missing_component",
    }),
    DefectCategory.TOMBSTONE: frozenset({
        "tombstone", "tombstoning", "tombamento", "levantado", "manhattan",
    }),
    DefectCategory.POLARITY: frozenset({
        "polarity", "polaridade", "reverse", "reversed", "inverted", "invertido", "wrong_polarity",
    }),
}
_DEFECT_LOOKUP: dict[str, DefectCategory] = {
    alias: category for category, aliases in _DEFECT_SYNONYMS.items() for alias in aliases
}


def normalize_defect(defect_type: Any) -> DefectCategory:
    """Mapeia o rótulo de defeito da AOI (PT/EN, qualquer caixa/acentuação)."""
    if defect_type is None or (isinstance(defect_type, float) and np.isnan(defect_type)):
        return DefectCategory.OTHER
    decomposed = unicodedata.normalize("NFKD", str(defect_type).lstrip("'"))
    text = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    key = re.sub(r"[^a-z0-9]+", "_", text).strip("_")
    return _DEFECT_LOOKUP.get(key, DefectCategory.OTHER)


# --------------------------------------------------------------------------- #
# Tabela de regras
# --------------------------------------------------------------------------- #
DetailBuilder = Callable[[pd.DataFrame, "SMTDeterministicEngine"], pd.Series]


def _num(series: pd.Series, decimals: int = 1) -> pd.Series:
    return series.map(lambda v: "N/D" if pd.isna(v) else f"{v:.{decimals}f}")


def _volume_window(df: pd.DataFrame) -> pd.Series:
    low, high = _num(df["spi_min_volume_pct"]), _num(df["spi_max_volume_pct"])
    window = low + "%–" + high + "%"
    return window.where(low != high, low + "%")


@dataclass(frozen=True)
class Rule:
    code: RuleCode
    culprit: str
    severity: str
    detail: DetailBuilder


RULES: dict[RuleCode, Rule] = {
    rule.code: rule
    for rule in (
        Rule(
            RuleCode.R00_SEM_REGISTRO_SPI, Machine.UNKNOWN, Severity.HIGH,
            lambda df, e: pd.Series(
                "Sem registro de inspeção correspondente na base SPI (componente não medido).",
                index=df.index,
            ),
        ),
        Rule(
            RuleCode.R01_SUBDEPOSICAO, Machine.STENCIL_PRINTER, Severity.CRITICAL,
            lambda df, e: "Subdeposição crítica (" + _num(df["spi_min_volume_pct"])
            + f"% < {e.min_vol:.0f}%). Causa: entupimento de abertura do estêncil, "
            "pressão insuficiente do rodo ou pasta ressecada.",
        ),
        Rule(
            RuleCode.R02_SOBREDEPOSICAO, Machine.STENCIL_PRINTER, Severity.CRITICAL,
            lambda df, e: "Sobredeposição crítica (" + _num(df["spi_max_volume_pct"])
            + f"% > {e.max_vol:.0f}%). Causa: vazamento de pasta sob o estêncil, vedação "
            "(gasketing) ou snap-off inadequados. Risco de curto.",
        ),
        Rule(
            RuleCode.R03_ALTURA_CRITICA, Machine.STENCIL_PRINTER, Severity.HIGH,
            lambda df, e: "Altura média de depósito crítica (" + _num(df["spi_avg_height_um"])
            + f" µm < {e.min_height_um:.0f} µm). Causa: espessura/desgaste do estêncil, "
            "velocidade de separação ou suporte inadequado da placa.",
        ),
        Rule(
            RuleCode.R04_PICK_PLACE_MISSING, Machine.PICK_AND_PLACE, Severity.MEDIUM,
            lambda df, e: "Volume de pasta conforme (" + _volume_window(df)
            + "). Causa: falha de sucção no bocal, alimentação de fita (feeder) ou perda de "
            "peça no transporte.",
        ),
        Rule(
            RuleCode.R05_PICK_PLACE_SHIFT, Machine.PICK_AND_PLACE, Severity.MEDIUM,
            lambda df, e: "Volume de pasta conforme (" + _volume_window(df)
            + "). Deslocamento AOI " + _num(df["_aoi_shift_um"])
            + f" µm (limite {e.max_offset_um:.0f} µm). Causa: calibração de visão do cabeçote, "
            "coordenadas de montagem ou desaceleração mecânica inadequada.",
        ),
        Rule(
            RuleCode.R06_PICK_PLACE_POLARITY, Machine.PICK_AND_PLACE, Severity.HIGH,
            lambda df, e: "Volume de pasta conforme (" + _volume_window(df)
            + "). Polaridade invertida. Causa: orientação da peça na fita/bandeja, ângulo de "
            "montagem no programa ou teaching de polaridade."
            + df["_polarity_note"],
        ),
        Rule(
            RuleCode.R07_REFLOW_TOMBSTONE, Machine.REFLOW_OR_PLACEMENT, Severity.HIGH,
            lambda df, e: "Volume de pasta aceitável (" + _volume_window(df)
            + "). Causa: desbalanceamento térmico entre terminais no refluxo ou assimetria "
            "mecânica de pad/posicionamento.",
        ),
        Rule(
            RuleCode.R08_REFLOW_BRIDGE, Machine.REFLOW, Severity.HIGH,
            lambda df, e: "Volume nominal aceitável (" + _volume_window(df)
            + "). Causa: rampa de aquecimento excessiva provocando slump/esparramamento "
            "de pasta antes da refusão.",
        ),
        Rule(
            RuleCode.R09_INSUFFICIENT_SOLDA_NOMINAL, Machine.REFLOW, Severity.MEDIUM,
            lambda df, e: "Solda insuficiente com volume de pasta nominal (" + _volume_window(df)
            + "). Causa provável: molhabilidade deficiente (oxidação de terminais/pads), "
            "tempo acima do liquidus insuficiente ou coplanaridade do componente.",
        ),
        Rule(
            RuleCode.R99_PADRAO_NAO_COBERTO, Machine.PROCESS, Severity.LOW,
            lambda df, e: "Volume medido (" + _volume_window(df) + "). Padrão de defeito '"
            + df["defect_type"].astype(str) + "' não coberto por regras estáticas.",
        ),
    )
}


@dataclass(frozen=True)
class DiagnosticRun:
    records: pd.DataFrame
    execution_time_ms: float


@dataclass(frozen=True)
class BatchAnalysis:
    records: pd.DataFrame
    statistics: BatchStatistics
    root_cause_pareto: pd.DataFrame
    component_pareto: pd.DataFrame
    execution_time_ms: float


RECORD_COLUMNS: tuple[str, ...] = (
    "inspected_at", "panel_barcode", "ref_des", "part_name", "package_type", "defect_type",
    "spi_min_volume_pct", "spi_max_volume_pct", "spi_avg_height_um", "spi_avg_area_pct",
    "spi_max_offset_um", "worst_pad_no", "aoi_shift_x_um", "aoi_shift_y_um",
    "culprit_machine", "severity", "rule_code", "action_detail",
)


def _column(df: pd.DataFrame, name: str, default: Any = np.nan) -> pd.Series:
    return df[name] if name in df.columns else pd.Series(default, index=df.index)


class SMTDeterministicEngine:
    """Sistema especialista determinístico de causa raiz (SPI × AOI)."""

    min_vol: float
    max_vol: float
    max_offset_um: float
    min_height_um: float

    def __init__(
        self,
        min_vol: float = MIN_SOLDER_VOLUME_PERCENT,
        max_vol: float = MAX_SOLDER_VOLUME_PERCENT,
        max_offset_um: float = MAX_OFFSET_UM,
        min_height_um: float = MIN_HEIGHT_UM,
    ):
        if min_vol >= max_vol:
            raise ValueError("min_vol deve ser menor que max_vol.")
        self.min_vol = float(min_vol)
        self.max_vol = float(max_vol)
        self.max_offset_um = float(max_offset_um)
        self.min_height_um = float(min_height_um)

    @classmethod
    def from_parameters(cls, params: Any) -> "SMTDeterministicEngine":
        """Constrói a partir de um registro `process_parameters` (ou objeto equivalente)."""
        return cls(
            min_vol=params.min_volume_pct,
            max_vol=params.max_volume_pct,
            max_offset_um=params.max_offset_um,
            min_height_um=params.min_height_um,
        )

    # ------------------------------------------------------------------ #
    # Núcleo vetorizado
    # ------------------------------------------------------------------ #
    def classify(self, df: pd.DataFrame) -> pd.DataFrame:
        """Aplica a lista de decisão a um DataFrame já correlacionado.

        Colunas lidas: defect_type, spi_min_volume_pct, spi_max_volume_pct,
        spi_avg_height_um, aoi_shift_x_um, aoi_shift_y_um, use_polarity (opcionais
        exceto defect_type). Retorna rule_code, culprit_machine, severity e
        action_detail alinhados ao índice de entrada.
        """
        work = pd.DataFrame(index=df.index)
        work["defect_type"] = _column(df, "defect_type", "")
        for name in ("spi_min_volume_pct", "spi_max_volume_pct", "spi_avg_height_um",
                     "aoi_shift_x_um", "aoi_shift_y_um"):
            work[name] = pd.to_numeric(_column(df, name), errors="coerce").astype(float)

        shift_x, shift_y = work["aoi_shift_x_um"], work["aoi_shift_y_um"]
        work["_aoi_shift_um"] = np.hypot(shift_x.fillna(0.0), shift_y.fillna(0.0)).where(
            ~(shift_x.isna() & shift_y.isna())
        )
        use_polarity = _column(df, "use_polarity", None)
        work["_polarity_note"] = np.where(
            use_polarity.eq(False),
            " Atenção: receita AOI não marca inspeção de polaridade para este componente.",
            "",
        )

        category = work["defect_type"].map(normalize_defect)
        min_v, max_v = work["spi_min_volume_pct"], work["spi_max_volume_pct"]

        decision_list: list[tuple[pd.Series, RuleCode]] = [
            (min_v.isna() & max_v.isna(), RuleCode.R00_SEM_REGISTRO_SPI),
            (min_v < self.min_vol, RuleCode.R01_SUBDEPOSICAO),
            (max_v > self.max_vol, RuleCode.R02_SOBREDEPOSICAO),
            (work["spi_avg_height_um"] < self.min_height_um, RuleCode.R03_ALTURA_CRITICA),
            (category == DefectCategory.MISSING, RuleCode.R04_PICK_PLACE_MISSING),
            (category == DefectCategory.SHIFT, RuleCode.R05_PICK_PLACE_SHIFT),
            (category == DefectCategory.POLARITY, RuleCode.R06_PICK_PLACE_POLARITY),
            (category == DefectCategory.TOMBSTONE, RuleCode.R07_REFLOW_TOMBSTONE),
            (category == DefectCategory.BRIDGE, RuleCode.R08_REFLOW_BRIDGE),
            (category == DefectCategory.INSUFFICIENT_SOLDER, RuleCode.R09_INSUFFICIENT_SOLDA_NOMINAL),
        ]
        codes = pd.Series(
            np.select(
                [cond.fillna(False).to_numpy(dtype=bool) for cond, _ in decision_list],
                [code.value for _, code in decision_list],
                default=RuleCode.R99_PADRAO_NAO_COBERTO.value,
            ),
            index=df.index,
            dtype=object,
        )

        out = pd.DataFrame(index=df.index)
        out["rule_code"] = codes
        out["culprit_machine"] = codes.map(lambda c: RULES[RuleCode(c)].culprit)
        out["severity"] = codes.map(lambda c: RULES[RuleCode(c)].severity)
        out["action_detail"] = ""
        for code in codes.unique():
            mask = codes == code
            out.loc[mask, "action_detail"] = RULES[RuleCode(code)].detail(work.loc[mask], self)

        # Escalonamento: deslocamento acima do limite configurado agrava R05.
        severe_shift = (codes == RuleCode.R05_PICK_PLACE_SHIFT.value) & (
            work["_aoi_shift_um"] > self.max_offset_um
        )
        out.loc[severe_shift, "severity"] = Severity.HIGH
        return out

    def evaluate_root_cause(
        self,
        defect_type: str,
        min_volume_pct: Optional[float],
        max_volume_pct: Optional[float] = None,
        avg_height_um: Optional[float] = None,
        shift_x_um: Optional[float] = None,
        shift_y_um: Optional[float] = None,
    ) -> RuleOutcome:
        """Avalia um único defeito (mesmo caminho de código do lote vetorizado)."""
        row = pd.DataFrame([{
            "defect_type": defect_type,
            "spi_min_volume_pct": min_volume_pct,
            "spi_max_volume_pct": min_volume_pct if max_volume_pct is None else max_volume_pct,
            "spi_avg_height_um": avg_height_um,
            "aoi_shift_x_um": shift_x_um,
            "aoi_shift_y_um": shift_y_um,
        }])
        result = self.classify(row).iloc[0]
        return RuleOutcome(
            rule_code=str(result["rule_code"]),
            culprit_machine=str(result["culprit_machine"]),
            severity=str(result["severity"]),
            action_detail=str(result["action_detail"]),
        )

    # ------------------------------------------------------------------ #
    # Correlação SPI × AOI
    # ------------------------------------------------------------------ #
    def run_diagnostics(
        self,
        spi_df: pd.DataFrame,
        aoi_df: pd.DataFrame,
        recipe_df: Optional[pd.DataFrame] = None,
    ) -> DiagnosticRun:
        """Correlaciona defeitos reais da AOI com o SPI agregado (worst-case pad)
        por chave composta (Panel_Barcode, RefDes) e classifica cada defeito.

        `spi_df` deve vir de `aggregate_spi_worst_case`; um SPI por componente
        sem as colunas agregadas também é aceito (min = max = Volume_Percent).
        """
        start = time.perf_counter()
        keys = ["Panel_Barcode", "RefDes"]

        spi = spi_df.copy()
        if "spi_min_volume_pct" not in spi.columns:
            spi["spi_min_volume_pct"] = spi["Volume_Percent"]
            spi["spi_max_volume_pct"] = spi["Volume_Percent"]
        spi_cols = [c for c in (
            "Volume_Percent", "spi_min_volume_pct", "spi_max_volume_pct", "spi_avg_height_um",
            "spi_avg_area_pct", "spi_max_offset_um", "worst_pad_no", "Inspection_Time",
        ) if c in spi.columns]
        spi = spi[keys + spi_cols].drop_duplicates(subset=keys).rename(
            columns={"Inspection_Time": "_spi_time", "Volume_Percent": "spi_worst_volume_pct"}
        )

        merged = aoi_df.merge(spi, on=keys, how="left")

        if recipe_df is not None and not recipe_df.empty:
            recipe = recipe_df.rename(
                columns={"crd": "RefDes", "part_name": "_recipe_part", "package_type": "_recipe_pkg"}
            )[["RefDes", "_recipe_part", "_recipe_pkg", "use_polarity"]].drop_duplicates("RefDes")
            merged = merged.merge(recipe, on="RefDes", how="left")

        def text(name: str, fallback: Optional[str] = None) -> pd.Series:
            series = _column(merged, name, None).astype(object)
            series = series.where(series.notna() & (series != ""), None)
            if fallback and fallback in merged.columns:
                series = series.where(series.notna(), merged[fallback])
            return series.astype(object).where(series.notna(), None)

        aoi_time = _column(merged, "Inspection_Time", pd.NaT)
        spi_time = _column(merged, "_spi_time", pd.NaT)
        records = pd.DataFrame({
            "inspected_at": pd.to_datetime(aoi_time).fillna(pd.to_datetime(spi_time)),
            "panel_barcode": merged["Panel_Barcode"],
            "ref_des": merged["RefDes"],
            "part_name": text("Part_Name", "_recipe_part"),
            "package_type": text("Package_Type", "_recipe_pkg"),
            "defect_type": merged["Defect_Type"].replace("", "Não informado"),
            "spi_worst_volume_pct": _column(merged, "spi_worst_volume_pct"),
            "spi_min_volume_pct": _column(merged, "spi_min_volume_pct"),
            "spi_max_volume_pct": _column(merged, "spi_max_volume_pct"),
            "spi_avg_height_um": _column(merged, "spi_avg_height_um"),
            "spi_avg_area_pct": _column(merged, "spi_avg_area_pct"),
            "spi_max_offset_um": _column(merged, "spi_max_offset_um"),
            "worst_pad_no": text("worst_pad_no"),
            "aoi_shift_x_um": _column(merged, "Shift_X_um"),
            "aoi_shift_y_um": _column(merged, "Shift_Y_um"),
            "use_polarity": _column(merged, "use_polarity", None),
        })
        verdict = self.classify(records)
        records = pd.concat([records.drop(columns=["use_polarity"]), verdict], axis=1)

        return DiagnosticRun(records=records, execution_time_ms=(time.perf_counter() - start) * 1000)

    def analyze_batch(
        self, ingestion: "IngestionResult", recipe_df: Optional[pd.DataFrame] = None
    ) -> BatchAnalysis:
        """Diagnóstico + estatística do lote (FPY, PPMs, volume SPI e Pareto)."""
        run = self.run_diagnostics(ingestion.spi_df, ingestion.aoi_df, recipe_df)
        stats = compute_batch_statistics(
            ingestion.spi_raw_df,
            ingestion.aoi_df,
            false_calls=ingestion.report.aoi_false_calls_filtered,
            extra_boards=ingestion.aoi_raw_df["Panel_Barcode"],
        )
        return BatchAnalysis(
            records=run.records,
            statistics=stats,
            root_cause_pareto=pareto_table(run.records["culprit_machine"]),
            component_pareto=pareto_table(run.records["ref_des"]),
            execution_time_ms=run.execution_time_ms,
        )


DISPLAY_COLUMNS: dict[str, str] = {
    "inspected_at": "Data/Hora",
    "panel_barcode": "Código de Barras",
    "ref_des": "Posição (RefDes)",
    "part_name": "Componente",
    "package_type": "Encapsulamento",
    "defect_type": "Defeito na AOI",
    "spi_min_volume_pct": "Vol. Mín (%)",
    "spi_max_volume_pct": "Vol. Máx (%)",
    "worst_pad_no": "Pior Pad",
    "spi_avg_height_um": "Altura Média (µm)",
    "culprit_machine": "Máquina Culpada",
    "severity": "Severidade",
    "rule_code": "Regra",
    "action_detail": "Diagnóstico Técnico",
}


def to_display_frame(records: pd.DataFrame) -> pd.DataFrame:
    """Converte registros (snake_case) em tabela pt-BR para a interface/exportação."""
    display = records[[c for c in DISPLAY_COLUMNS if c in records.columns]].rename(columns=DISPLAY_COLUMNS)
    worst = records["spi_worst_volume_pct"] if "spi_worst_volume_pct" in records.columns else (
        records.get("spi_min_volume_pct", pd.Series(np.nan, index=records.index))
    )
    display.insert(
        min(6, len(display.columns)),
        "Volume SPI (%)",
        worst.map(lambda v: "N/A" if pd.isna(v) else f"{v:.1f}%"),
    )
    if "inspected_at" in records.columns:
        display.insert(0, "Data", pd.to_datetime(records["inspected_at"]).dt.normalize())
    return display.reset_index(drop=True)
