"""Estatística descritiva e indicadores de qualidade SMT (funções puras).

Definições:
- First Pass Yield (FPY %) = placas sem defeito real / placas inspecionadas × 100
- NG PPM          = defeitos reais / oportunidades × 10⁶
- False Call PPM  = falsos chamados da AOI / oportunidades × 10⁶
  (oportunidades = pads medidos na SPI; quando a SPI vem por componente,
  cada linha conta como uma oportunidade)
- Pareto 80/20    = categorias ordenadas por frequência; as "poucas vitais"
  são as que acumulam até o limiar (inclusive a que o cruza).
"""

from __future__ import annotations

from typing import Optional

import numpy as np
import pandas as pd

from core.contracts import BatchStatistics

PPM_FACTOR = 1_000_000


def safe_ppm(occurrences: float, opportunities: float) -> float:
    return float(occurrences) / float(opportunities) * PPM_FACTOR if opportunities else 0.0


def first_pass_yield(total_boards: int, defective_boards: int) -> float:
    if total_boards <= 0:
        return 100.0
    return (total_boards - defective_boards) / total_boards * 100.0


def describe_volume(volumes: pd.Series) -> tuple[Optional[float], Optional[float]]:
    """Média e desvio padrão amostral (ddof=1) ignorando valores ausentes."""
    clean = pd.to_numeric(volumes, errors="coerce").dropna()
    if clean.empty:
        return None, None
    mean = float(clean.mean())
    std = float(clean.std(ddof=1)) if len(clean) > 1 else 0.0
    return mean, std


def pareto_table(
    data: pd.Series | pd.DataFrame,
    category_col: str = "category",
    count_col: str = "count",
    threshold_pct: float = 80.0,
) -> pd.DataFrame:
    """Tabela de Pareto a partir de uma série de ocorrências ou de contagens prontas.

    Retorna colunas: category, count, pct, cum_pct, vital_few.
    """
    columns = ["category", "count", "pct", "cum_pct", "vital_few"]
    if isinstance(data, pd.Series):
        counts = data.dropna().astype(str).value_counts()
        table = counts.rename_axis("category").reset_index(name="count")
    else:
        table = data[[category_col, count_col]].rename(
            columns={category_col: "category", count_col: "count"}
        )
        table = table.dropna(subset=["category"])
        table = table.groupby("category", as_index=False)["count"].sum()

    if table.empty or table["count"].sum() == 0:
        return pd.DataFrame(columns=columns)

    table = table.sort_values(["count", "category"], ascending=[False, True]).reset_index(drop=True)
    total = table["count"].sum()
    table["pct"] = table["count"] / total * 100.0
    table["cum_pct"] = table["pct"].cumsum()
    # Categoria entra nas "poucas vitais" se o acumulado ANTERIOR a ela ainda
    # não atingiu o limiar — garante que a categoria que cruza 80% seja incluída.
    previous_cum = table["cum_pct"].shift(1, fill_value=0.0)
    table["vital_few"] = previous_cum < threshold_pct
    table["count"] = table["count"].astype(int)
    return table[columns]


def compute_batch_statistics(
    spi_raw_df: pd.DataFrame,
    aoi_real_df: pd.DataFrame,
    false_calls: int,
    extra_boards: Optional[pd.Series] = None,
) -> BatchStatistics:
    """Calcula FPY, PPMs e estatística de volume SPI de um lote.

    `spi_raw_df` é o relatório SPI limpo na granularidade original (pad ou
    componente); `aoi_real_df` contém apenas defeitos reais (NG).
    `extra_boards` permite somar placas vistas apenas na AOI bruta (ex.: placas
    com somente falsos chamados).
    """
    board_sets = [
        spi_raw_df.get("Panel_Barcode", pd.Series(dtype=str)),
        aoi_real_df.get("Panel_Barcode", pd.Series(dtype=str)),
    ]
    if extra_boards is not None:
        board_sets.append(extra_boards)
    all_boards = pd.concat(board_sets, ignore_index=True).dropna().unique()
    total_boards = int(len(all_boards))

    defective_boards = (
        int(aoi_real_df["Panel_Barcode"].nunique()) if not aoi_real_df.empty else 0
    )
    opportunities = int(len(spi_raw_df))
    real_defects = int(len(aoi_real_df))
    mean, std = describe_volume(spi_raw_df.get("Volume_Percent", pd.Series(dtype=float)))

    return BatchStatistics(
        total_boards=total_boards,
        defective_boards=defective_boards,
        total_opportunities=opportunities,
        total_real_defects=real_defects,
        false_calls=int(false_calls),
        first_pass_yield_pct=round(first_pass_yield(total_boards, defective_boards), 4),
        defect_ppm=round(safe_ppm(real_defects, opportunities), 2),
        false_call_ppm=round(safe_ppm(false_calls, opportunities), 2),
        spi_volume_mean=None if mean is None else round(mean, 4),
        spi_volume_std=None if std is None else round(std, 4),
    )


def control_limits(means: pd.Series, sigma: float = 3.0) -> dict[str, Optional[float]]:
    """Linha central e limites (média ± kσ) para um gráfico de controle das médias."""
    clean = pd.to_numeric(means, errors="coerce").dropna()
    if clean.empty:
        return {"center": None, "ucl": None, "lcl": None}
    center = float(clean.mean())
    spread = float(clean.std(ddof=1)) if len(clean) > 1 else 0.0
    return {
        "center": center,
        "ucl": center + sigma * spread,
        "lcl": float(np.maximum(center - sigma * spread, 0.0)),
    }
