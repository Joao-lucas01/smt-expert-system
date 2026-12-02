"""Componentes visuais reutilizáveis: KPIs, gráficos Plotly e tabela auditável.

Convenções:
- Um eixo y por painel. O gráfico de tendência usa dois painéis empilhados
  com o mesmo eixo de tempo; apenas o Pareto mantém o eixo secundário de
  % acumulado (convenção da ferramenta da qualidade).
- Texto (rótulos, valores, legendas) sempre na cor de texto; a cor da marca
  identifica a série. Severidade sempre com rótulo, nunca cor sozinha.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, Optional

import numpy as np
import pandas as pd
import plotly.graph_objects as go
import streamlit as st
from plotly.subplots import make_subplots

from ui.theme import (
    AXIS_STYLE,
    LIMIT_LINE,
    PLOTLY_CONFIG,
    PLOTLY_LAYOUT,
    PRIMARY,
    SEVERITY_COLORS,
    SEVERITY_ORDER,
    SEVERITY_ROW_BG,
    SLATE,
    TEXT,
    TEXT_MUTED,
    empty_state,
    section_title,
)

SHORT_MACHINE_NAMES: dict[str, str] = {
    "IMPRESSORA DE PASTA (STENCIL PRINTER)": "Impressora de Pasta",
    "POSICIONADORA (PICK & PLACE)": "Pick & Place",
    "FORNO DE REFUSÃO / POSICIONADORA": "Forno / Posicionadora",
    "FORNO DE REFUSÃO": "Forno de Refusão",
    "AVALIAÇÃO DE PROCESSO": "Avaliação de Processo",
    "NÃO IDENTIFICADO": "Não Identificado",
}


def short_machine(name: Any) -> str:
    return SHORT_MACHINE_NAMES.get(str(name), str(name))


def rule_short_code(rule: Any) -> str:
    """'R01_SUBDEPOSICAO' -> 'R01'."""
    text = str(rule or "")
    return text.split("_", 1)[0] if text else ""


# --------------------------------------------------------------------------- #
# KPIs
# --------------------------------------------------------------------------- #
def fmt_int(value: float) -> str:
    return f"{int(round(value)):,}".replace(",", ".")


def fmt_float(value: float, decimals: int = 1) -> str:
    text = f"{value:,.{decimals}f}"
    return text.replace(",", "X").replace(".", ",").replace("X", ".")


def kpi_row(items: Sequence[tuple[str, str, Optional[str]]]) -> None:
    """Linha de KPIs em cards brancos: (rótulo, valor formatado, ajuda)."""
    for column, (label, value, help_text) in zip(st.columns(len(items), gap="small"), items):
        column.metric(label, value, help=help_text)


# --------------------------------------------------------------------------- #
# Infraestrutura de gráficos
# --------------------------------------------------------------------------- #
def _show(fig: go.Figure, key: str) -> None:
    st.plotly_chart(fig, width="stretch", theme=None, config=PLOTLY_CONFIG, key=key)


def _style_axes(fig: go.Figure) -> None:
    fig.update_xaxes(**AXIS_STYLE)
    fig.update_yaxes(**AXIS_STYLE)


def chart_card(title: str, subtitle: str = "", key: str = "") -> Any:
    """Container branco com título de seção; use como context manager."""
    card = st.container(key=f"card_{key or title}")
    with card:
        section_title(title, subtitle)
    return card


# --------------------------------------------------------------------------- #
# Tendência: NG por dia + volume médio SPI com limites IPC
# --------------------------------------------------------------------------- #
def daily_spi_volume(spi_by_batch: pd.DataFrame) -> pd.DataFrame:
    """Média diária do volume SPI ponderada pelo número de pads de cada lote."""
    if spi_by_batch.empty:
        return pd.DataFrame(columns=["date", "spi_volume_mean"])
    frame = spi_by_batch.copy()
    frame["date"] = pd.to_datetime(frame["inspected_date"]).dt.date
    frame["spi_volume_mean"] = pd.to_numeric(frame["spi_volume_mean"], errors="coerce")
    frame["w"] = pd.to_numeric(frame["total_spi_pads"], errors="coerce").fillna(0).clip(lower=0)
    frame = frame.dropna(subset=["spi_volume_mean"])
    if frame.empty:
        return pd.DataFrame(columns=["date", "spi_volume_mean"])
    frame["w"] = frame["w"].where(frame["w"] > 0, 1)
    frame["wv"] = frame["spi_volume_mean"] * frame["w"]
    grouped = frame.groupby("date", as_index=False)[["wv", "w"]].sum()
    grouped["spi_volume_mean"] = grouped["wv"] / grouped["w"]
    return grouped[["date", "spi_volume_mean"]]


def trend_chart(
    daily: pd.DataFrame, spi_daily: pd.DataFrame, limits: Mapping[str, float], key: str
) -> None:
    """Painel superior: defeitos NG por dia. Painel inferior: volume médio SPI (%)
    com limites normativos tracejados (`process_parameters`). Eixo de tempo comum."""
    if daily.empty:
        st.caption("Sem lotes no período.")
        return
    fig = make_subplots(rows=2, cols=1, shared_xaxes=True, vertical_spacing=0.09, row_heights=[0.56, 0.44])
    dates = pd.to_datetime(daily["date"])
    fig.add_trace(
        go.Bar(
            x=dates, y=daily["real_defects"], name="Defeitos NG", marker_color=PRIMARY,
            marker_line_width=0,
            hovertemplate="<b>%{x|%d/%m/%Y}</b><br>Defeitos NG: %{y}<extra></extra>",
        ),
        row=1, col=1,
    )
    if not spi_daily.empty:
        fig.add_trace(
            go.Scatter(
                x=pd.to_datetime(spi_daily["date"]), y=spi_daily["spi_volume_mean"], name="Volume médio SPI",
                mode="lines+markers", line=dict(color=SLATE, width=2), marker=dict(size=8, color=SLATE),
                hovertemplate="<b>%{x|%d/%m/%Y}</b><br>Volume médio: %{y:.1f}%<extra></extra>",
            ),
            row=2, col=1,
        )
    low, high = limits.get("min_volume_pct"), limits.get("max_volume_pct")
    for value, label in ((high, "Máx"), (low, "Mín")):
        if value is None:
            continue
        fig.add_hline(
            y=value, row=2, col=1, line=dict(color=LIMIT_LINE, width=1.5, dash="dash"),
            annotation_text=f"{label} IPC {value:.0f}%", annotation_position="top left",
            annotation_font=dict(size=11, color=TEXT),
        )
    volumes = [v for v in (low, high) if v is not None]
    if not spi_daily.empty:
        volumes += [float(spi_daily["spi_volume_mean"].min()), float(spi_daily["spi_volume_mean"].max())]
    if volumes:
        pad = max((max(volumes) - min(volumes)) * 0.12, 5.0)
        fig.update_yaxes(range=[max(min(volumes) - pad, 0), max(volumes) + pad], row=2, col=1)
    fig.update_layout(**PLOTLY_LAYOUT)
    fig.update_layout(bargap=0.35 if len(daily) > 3 else 0.6)
    _style_axes(fig)
    fig.update_yaxes(title_text="NG", row=1, col=1)
    fig.update_yaxes(title_text="Volume (%)", row=2, col=1)
    fig.update_xaxes(tickformat="%d/%m", row=2, col=1)
    _show(fig, key)


# --------------------------------------------------------------------------- #
# Pareto 80/20
# --------------------------------------------------------------------------- #
def pareto_chart(pareto: pd.DataFrame, key: str, label_map: Optional[Mapping[str, str]] = None) -> None:
    """Barras ordenadas + linha de % acumulado (saída de `core.statistics.pareto_table`)."""
    if pareto.empty:
        st.caption("Sem defeitos no recorte selecionado.")
        return
    labels = [label_map.get(str(c), str(c)) if label_map else str(c) for c in pareto["category"]]
    colors = [PRIMARY if vital else "#99C9C3" for vital in pareto["vital_few"]]
    fig = make_subplots(specs=[[{"secondary_y": True}]])
    fig.add_trace(
        go.Bar(
            x=labels, y=pareto["count"], name="Ocorrências", marker_color=colors, marker_line_width=0,
            text=pareto["count"], textposition="outside", textfont=dict(color=TEXT, size=12),
            customdata=np.stack([pareto["pct"], pareto["cum_pct"]], axis=-1),
            hovertemplate="<b>%{x}</b><br>Ocorrências: %{y}<br>Participação: %{customdata[0]:.1f}%"
                          "<br>Acumulado: %{customdata[1]:.1f}%<extra></extra>",
        ),
        secondary_y=False,
    )
    fig.add_trace(
        go.Scatter(
            x=labels, y=pareto["cum_pct"], name="% acumulado", mode="lines+markers",
            line=dict(color=SLATE, width=2), marker=dict(size=8, color=SLATE),
            hovertemplate="<b>%{x}</b><br>Acumulado: %{y:.1f}%<extra></extra>",
        ),
        secondary_y=True,
    )
    fig.add_hline(y=80, secondary_y=True, line=dict(color=LIMIT_LINE, width=1.2, dash="dot"),
                  annotation_text="80%", annotation_position="top left",
                  annotation_font=dict(size=11, color=TEXT))
    fig.update_layout(**PLOTLY_LAYOUT)
    _style_axes(fig)
    top = float(pareto["count"].max())
    fig.update_yaxes(title_text="Ocorrências", range=[0, top * 1.18], secondary_y=False)
    fig.update_yaxes(title_text="% acumulado", range=[0, 105], ticksuffix="%", showgrid=False, secondary_y=True)
    fig.update_xaxes(tickangle=0 if len(labels) <= 4 else -25)
    _show(fig, key)


# --------------------------------------------------------------------------- #
# Top ofensores (barras horizontais)
# --------------------------------------------------------------------------- #
def top_offenders_chart(pareto: pd.DataFrame, key: str, top_n: int = 10) -> None:
    if pareto.empty:
        st.caption("Sem componentes com defeito no recorte selecionado.")
        return
    top = pareto.head(top_n).iloc[::-1]
    leader = top["count"].max()
    colors = [PRIMARY if c == leader else "#5EAAA0" for c in top["count"]]
    fig = go.Figure(
        go.Bar(
            x=top["count"], y=top["category"].astype(str), orientation="h", marker_color=colors,
            marker_line_width=0, text=top["count"], textposition="outside",
            textfont=dict(color=TEXT, size=12), customdata=top["pct"],
            hovertemplate="<b>%{y}</b><br>Ocorrências: %{x}<br>Participação: %{customdata:.1f}%<extra></extra>",
        )
    )
    fig.update_layout(**PLOTLY_LAYOUT)
    fig.update_layout(showlegend=False, bargap=0.3)
    _style_axes(fig)
    fig.update_xaxes(title_text="Ocorrências", range=[0, float(top["count"].max()) * 1.15])
    fig.update_yaxes(showgrid=False, tickfont=dict(size=12.5, color=TEXT))
    _show(fig, key)


# --------------------------------------------------------------------------- #
# Severidade × tipo de defeito (barras horizontais empilhadas)
# --------------------------------------------------------------------------- #
def severity_by_defect_chart(cross: pd.DataFrame, key: str, top_n: int = 8) -> None:
    """`cross` com colunas row (tipo de defeito), col (severidade), count."""
    if cross.empty:
        st.caption("Sem defeitos no recorte selecionado.")
        return
    pivot = cross.pivot_table(index="row", columns="col", values="count", aggfunc="sum", fill_value=0)
    pivot = pivot.reindex(columns=[s for s in SEVERITY_ORDER if s in pivot.columns])
    pivot["_total"] = pivot.sum(axis=1)
    pivot = pivot.sort_values("_total", ascending=True).tail(top_n)
    fig = go.Figure()
    for severity in SEVERITY_ORDER:
        if severity not in pivot.columns:
            continue
        fig.add_trace(
            go.Bar(
                x=pivot[severity], y=pivot.index.astype(str), orientation="h", name=severity,
                marker=dict(color=SEVERITY_COLORS[severity], line=dict(color="#FFFFFF", width=2)),
                hovertemplate="<b>%{y}</b><br>" + severity + ": %{x}<extra></extra>",
            )
        )
    fig.add_trace(
        go.Scatter(
            x=pivot["_total"], y=pivot.index.astype(str), mode="text", text=pivot["_total"],
            textposition="middle right", textfont=dict(color=TEXT, size=12), showlegend=False,
            hoverinfo="skip",
        )
    )
    fig.update_layout(**PLOTLY_LAYOUT)
    fig.update_layout(barmode="stack", bargap=0.3)
    _style_axes(fig)
    fig.update_xaxes(title_text="Ocorrências", range=[0, float(pivot["_total"].max()) * 1.15])
    fig.update_yaxes(showgrid=False, tickfont=dict(size=12.5, color=TEXT))
    _show(fig, key)


def severity_totals_caption(cross: pd.DataFrame) -> None:
    if cross.empty:
        return
    totals = cross.groupby("col")["count"].sum()
    parts = [f"{s}: {int(totals.get(s, 0))}" for s in SEVERITY_ORDER]
    st.caption("Total por severidade — " + " | ".join(parts))


# --------------------------------------------------------------------------- #
# Tabela auditável
# --------------------------------------------------------------------------- #
_TABLE_ORDER = (
    "Data/Hora", "Lote", "Linha", "Código de Barras", "Posição (RefDes)", "Componente", "Encapsulamento",
    "Defeito na AOI", "Severidade", "Código", "Máquina Culpada", "Volume SPI (%)", "Vol. Mín (%)",
    "Vol. Máx (%)", "Pior Pad", "Altura Média (µm)", "Regra", "Diagnóstico Técnico",
)


def prepare_audit_table(display_df: pd.DataFrame) -> pd.DataFrame:
    """Acrescenta o código curto da regra e reordena as colunas para leitura."""
    table = display_df.copy()
    if "Regra" in table.columns:
        table.insert(0, "Código", table["Regra"].map(rule_short_code))
    if "Máquina Culpada" in table.columns:
        table["Máquina Culpada"] = table["Máquina Culpada"].map(short_machine)
    table = table.drop(columns=[c for c in ("Data",) if c in table.columns])
    ordered = [c for c in _TABLE_ORDER if c in table.columns]
    return table[ordered + [c for c in table.columns if c not in ordered]]


def filter_by_search(table: pd.DataFrame, query: str) -> pd.DataFrame:
    """Filtro textual (sem regex) por RefDes ou código de barras."""
    text = (query or "").strip().lower()
    if not text or table.empty:
        return table
    mask = pd.Series(False, index=table.index)
    for column in ("Posição (RefDes)", "Código de Barras"):
        if column in table.columns:
            mask |= table[column].astype(str).str.lower().str.contains(text, regex=False, na=False)
    return table[mask]


def audit_table(table: pd.DataFrame, key: str, height: int = 380) -> None:
    if table.empty:
        st.caption("Nenhuma ocorrência no recorte.")
        return

    def _row_style(row: pd.Series) -> list[str]:
        return [SEVERITY_ROW_BG.get(str(row.get("Severidade")), "")] * len(row)

    styled = table.style.apply(_row_style, axis=1)
    st.dataframe(
        styled,
        width="stretch",
        height=height,
        hide_index=True,
        key=key,
        column_config={
            "Data/Hora": st.column_config.DatetimeColumn("Data/Hora", format="DD/MM/YYYY HH:mm:ss"),
            "Código": st.column_config.TextColumn("Código", width="small"),
            "Severidade": st.column_config.TextColumn("Severidade", width="small"),
            "Vol. Mín (%)": st.column_config.NumberColumn("Vol. Mín (%)", format="%.1f"),
            "Vol. Máx (%)": st.column_config.NumberColumn("Vol. Máx (%)", format="%.1f"),
            "Altura Média (µm)": st.column_config.NumberColumn("Altura Média (µm)", format="%.1f"),
            "Diagnóstico Técnico": st.column_config.TextColumn("Diagnóstico Técnico", width="large"),
        },
    )


def csv_download(table: pd.DataFrame, file_name: str, key: str, label: str = "Exportar .csv") -> None:
    st.download_button(
        label,
        data=table.to_csv(index=False, sep=";", decimal=",").encode("utf-8-sig"),
        file_name=file_name,
        mime="text/csv",
        icon=":material/download:",
        key=key,
        disabled=table.empty,
        width="stretch",
    )


__all__ = [
    "SHORT_MACHINE_NAMES",
    "TEXT_MUTED",
    "audit_table",
    "chart_card",
    "csv_download",
    "daily_spi_volume",
    "empty_state",
    "filter_by_search",
    "fmt_float",
    "fmt_int",
    "kpi_row",
    "pareto_chart",
    "prepare_audit_table",
    "rule_short_code",
    "section_title",
    "severity_by_defect_chart",
    "severity_totals_caption",
    "short_machine",
    "top_offenders_chart",
    "trend_chart",
]
