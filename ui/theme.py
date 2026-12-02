"""Tema visual (claro industrial, alta densidade) e tokens compartilhados.

O CSS injetado aqui é 100% estático, definido pelo próprio aplicativo. Nenhum
texto vindo de usuário, de arquivo carregado ou da IA é interpolado em HTML
sem escape (`html.escape` em `badge`).
"""

from __future__ import annotations

import html
from typing import Any

import streamlit as st

# --------------------------------------------------------------------------- #
# Tokens
# --------------------------------------------------------------------------- #
PRIMARY = "#0F766E"
PRIMARY_SOFT = "#CCFBF1"
INK = "#111827"
TEXT = "#1F2937"
TEXT_MUTED = "#4B5563"
LABEL = "#374151"
BORDER = "#E2E8F0"
GRID = "#E5E7EB"
SURFACE = "#FFFFFF"
BACKGROUND = "#F4F6F9"
SLATE = "#334155"
LIMIT_LINE = "#B91C1C"

# Severidade: escala ordinal validada (CVD ΔE >= 13 entre níveis adjacentes);
# sempre acompanhada de rótulo textual (nunca cor sozinha).
SEVERITY_ORDER: tuple[str, ...] = ("Crítica", "Alta", "Média", "Baixa")
SEVERITY_COLORS: dict[str, str] = {
    "Crítica": "#B91C1C",
    "Alta": "#FB923C",
    "Média": "#92400E",
    "Baixa": "#94A3B8",
}
# Fundo de linha suave para tabelas em fundo claro.
SEVERITY_ROW_BG: dict[str, str] = {
    "Crítica": "background-color: #FEF2F2",
    "Alta": "background-color: #FFF7ED",
    "Média": "background-color: #FEFCE8",
    "Baixa": "",
}

CHART_HEIGHT = 320

PLOTLY_LAYOUT: dict[str, Any] = dict(
    template="plotly_white",
    paper_bgcolor="rgba(0,0,0,0)",
    plot_bgcolor="rgba(0,0,0,0)",
    font=dict(family="Inter, Segoe UI, Roboto, sans-serif", size=13, color=TEXT),
    margin=dict(l=8, r=8, t=8, b=8),
    height=CHART_HEIGHT,
    hoverlabel=dict(bgcolor=SURFACE, bordercolor=BORDER, font=dict(color=INK, size=13)),
    legend=dict(orientation="h", yanchor="bottom", y=1.0, xanchor="left", x=0, font=dict(size=12),
                bgcolor="rgba(0,0,0,0)", title_text=""),
    bargap=0.28,
)
AXIS_STYLE: dict[str, Any] = dict(
    gridcolor=GRID, zerolinecolor=GRID, linecolor=BORDER, tickfont=dict(size=12, color=TEXT_MUTED),
    title_font=dict(size=12, color=LABEL),
)
PLOTLY_CONFIG: dict[str, Any] = {"displayModeBar": False, "responsive": True}


# --------------------------------------------------------------------------- #
# CSS
# --------------------------------------------------------------------------- #
_CUSTOM_CSS = """
<style>
/* ---------- Área de trabalho: densidade e tipografia ---------- */
.block-container, [data-testid="stMainBlockContainer"] {
    padding-top: 1.1rem; padding-bottom: 1.5rem;
    padding-left: 1.5rem; padding-right: 1.5rem; max-width: 100%;
}
[data-testid="stMain"] p, [data-testid="stMain"] li { font-size: 14.5px; color: #1F2937; }
[data-testid="stMain"] [data-testid="stWidgetLabel"] p {
    font-size: 13.5px; font-weight: 600; color: #374151;
}
[data-testid="stMain"] [data-testid="stCaptionContainer"] p { font-size: 13px; color: #4B5563; }
[data-testid="stMain"] h1, [data-testid="stMain"] h2, [data-testid="stMain"] h3 {
    color: #111827; letter-spacing: -0.01em; padding-top: 0.15rem; padding-bottom: 0.35rem;
}
[data-testid="stMain"] [data-testid="stVerticalBlock"] { gap: 0.75rem; }
header[data-testid="stHeader"] { background: transparent; height: 2.25rem; }

/* ---------- Cabeçalho de módulo ---------- */
.smt-page-head { display: flex; align-items: baseline; gap: 0.75rem; margin: 0 0 0.15rem 0; }
.smt-page-title { font-size: 1.35rem; font-weight: 700; color: #111827; }
.smt-page-sub { font-size: 13.5px; color: #4B5563; }
.smt-section { font-size: 14.5px; font-weight: 700; color: #111827; margin: 0 0 0.1rem 0; }
.smt-section-sub { font-size: 12.5px; color: #6B7280; font-weight: 500; margin-left: 0.35rem; }

/* ---------- Cards (containers com key "card_*") ---------- */
[class*="st-key-card_"] {
    background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 8px;
    padding: 0.8rem 0.95rem 0.85rem 0.95rem;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
[class*="st-key-filterbar"] {
    background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 8px;
    padding: 0.55rem 0.85rem 0.35rem 0.85rem;
}

/* ---------- KPIs (st.metric) ---------- */
[data-testid="stMain"] [data-testid="stMetric"] {
    background: #FFFFFF; border: 1px solid #E2E8F0; border-radius: 8px;
    padding: 0.7rem 0.95rem; box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
}
[data-testid="stMetricLabel"] p { font-size: 13px !important; font-weight: 600; color: #374151 !important; }
[data-testid="stMetricValue"] { font-size: 27px !important; font-weight: 700; color: #111827; }
[data-testid="stMetricDelta"] { font-size: 12.5px; }

/* ---------- Tabelas ---------- */
[data-testid="stDataFrame"] { border: 1px solid #E2E8F0; border-radius: 6px; }

/* ---------- Abas internas compactas ---------- */
[data-testid="stMain"] button[data-baseweb="tab"] p { font-size: 14px; font-weight: 600; }
[data-testid="stMain"] [data-baseweb="tab-list"] { gap: 1.25rem; }

/* ---------- Badges tipográficos ---------- */
.smt-badge {
    display: inline-block; padding: 1px 8px; border-radius: 4px; font-size: 11.5px;
    font-weight: 700; letter-spacing: 0.04em; line-height: 1.6; border: 1px solid transparent;
    white-space: nowrap;
}
.smt-badge.ok { background: rgba(16, 185, 129, 0.14); color: #6EE7B7; border-color: rgba(110, 231, 183, 0.35); }
.smt-badge.off { background: rgba(239, 68, 68, 0.14); color: #FCA5A5; border-color: rgba(252, 165, 165, 0.35); }
.smt-badge.neutral { background: rgba(148, 163, 184, 0.14); color: #CBD5E1; border-color: rgba(203, 213, 225, 0.3); }
[data-testid="stMain"] .smt-badge.ok { background: #ECFDF5; color: #047857; border-color: #A7F3D0; }
[data-testid="stMain"] .smt-badge.off { background: #FEF2F2; color: #B91C1C; border-color: #FECACA; }
[data-testid="stMain"] .smt-badge.neutral { background: #F1F5F9; color: #334155; border-color: #E2E8F0; }
[data-testid="stMain"] .smt-badge.teal { background: #F0FDFA; color: #0F766E; border-color: #99F6E4; }

/* ---------- Sidebar grafite ---------- */
section[data-testid="stSidebar"] { border-right: 1px solid #1F2937; }
section[data-testid="stSidebar"] [data-testid="stSidebarContent"] { padding-top: 0.2rem; }
section[data-testid="stSidebar"] [data-testid="stSidebarUserContent"] { padding: 0.6rem 0.9rem 1rem 0.9rem; }
section[data-testid="stSidebar"] [data-testid="stVerticalBlock"] { gap: 0.45rem; }
section[data-testid="stSidebar"] p { font-size: 13.5px; color: #E5E7EB; }
section[data-testid="stSidebar"] [data-testid="stCaptionContainer"] p { color: #9CA3AF; font-size: 12.5px; }
.smt-brand { font-size: 1.15rem; font-weight: 800; color: #F9FAFB; letter-spacing: 0.01em; line-height: 1.2; }
.smt-brand-sub { font-size: 12px; font-weight: 600; color: #5EEAD4; letter-spacing: 0.12em; text-transform: uppercase; }
.smt-side-label { font-size: 11px; font-weight: 700; color: #9CA3AF; letter-spacing: 0.1em;
                  text-transform: uppercase; margin: 0.35rem 0 0.05rem 0; }
.smt-side-row { display: flex; justify-content: space-between; align-items: center; gap: 0.5rem;
                font-size: 13px; color: #E5E7EB; padding: 2px 0; }
.smt-side-user { font-size: 14px; font-weight: 700; color: #F9FAFB; }
.smt-side-hr { border: 0; border-top: 1px solid #1F2937; margin: 0.45rem 0; }

/* Navegação: botões alinhados à esquerda; ativo em teal */
.st-key-nav button {
    justify-content: flex-start; border: 1px solid transparent; background: transparent;
    color: #D1D5DB; font-weight: 600; padding: 0.45rem 0.7rem; min-height: 2.35rem;
}
.st-key-nav button p { font-size: 14px; color: inherit; }
.st-key-nav button:hover { background: #1F2937; color: #F9FAFB; border-color: #1F2937; }
.st-key-nav button[kind="primary"], .st-key-nav button[data-testid="stBaseButton-primary"] {
    background: #0F766E; color: #FFFFFF; border-color: #0F766E;
}
.st-key-nav button > div { justify-content: flex-start; }

/* Estado vazio */
.smt-empty { border: 1px dashed #CBD5E1; background: #FFFFFF; border-radius: 8px; padding: 1.4rem 1.5rem; }
.smt-empty-title { font-size: 15.5px; font-weight: 700; color: #111827; margin-bottom: 0.25rem; }
.smt-empty-text { font-size: 14px; color: #4B5563; }

/* Login */
.smt-login-brand { font-size: 1.6rem; font-weight: 800; color: #111827; line-height: 1.15; }
.smt-login-sub { font-size: 12.5px; font-weight: 700; color: #0F766E; letter-spacing: 0.14em; text-transform: uppercase; }
.smt-login-text { font-size: 14px; color: #4B5563; margin-top: 0.35rem; }

/* Mobile: sidebar não ultrapassa a largura útil */
@media (max-width: 640px) {
    section[data-testid="stSidebar"] { width: 85vw !important; min-width: 85vw !important; }
    .block-container, [data-testid="stMainBlockContainer"] { padding-left: 0.8rem; padding-right: 0.8rem; }
}
</style>
"""


def inject_custom_theme() -> None:
    """Aplica o CSS global estático do app."""
    st.markdown(_CUSTOM_CSS, unsafe_allow_html=True)


# --------------------------------------------------------------------------- #
# Helpers tipográficos (sempre com escape)
# --------------------------------------------------------------------------- #
def badge(text: str, kind: str = "neutral") -> str:
    """HTML de um badge tipográfico. `kind`: ok | off | neutral | teal."""
    safe_kind = kind if kind in {"ok", "off", "neutral", "teal"} else "neutral"
    return f'<span class="smt-badge {safe_kind}">{html.escape(str(text))}</span>'


def render_html(fragment: str) -> None:
    """Renderiza um fragmento HTML montado apenas com helpers que escapam dados."""
    st.markdown(fragment, unsafe_allow_html=True)


def page_header(title: str, subtitle: str = "") -> None:
    sub = f'<span class="smt-page-sub">{html.escape(subtitle)}</span>' if subtitle else ""
    render_html(
        f'<div class="smt-page-head"><span class="smt-page-title">{html.escape(title)}</span>{sub}</div>'
    )


def section_title(title: str, subtitle: str = "") -> None:
    sub = f'<span class="smt-section-sub">{html.escape(subtitle)}</span>' if subtitle else ""
    render_html(f'<div class="smt-section">{html.escape(title)}{sub}</div>')


def empty_state(title: str, text: str) -> None:
    render_html(
        f'<div class="smt-empty"><div class="smt-empty-title">{html.escape(title)}</div>'
        f'<div class="smt-empty-text">{html.escape(text)}</div></div>'
    )
