"""SMT Analytics — PLATAFORMA ACR (ponto de entrada Streamlit)."""

from __future__ import annotations

from collections.abc import Callable

import streamlit as st

from config.settings import GEMINI_API_KEY
from database.connection import get_engine
from services import history_service
from ui.auth_views import render_account_actions, render_account_block, render_login_view
from ui.theme import badge, inject_custom_theme, render_html
from ui.views import (
    render_assistant_view,
    render_executive_dashboard,
    render_ingestion_view,
    render_parameters_view,
)

# (chave, rótulo, ícone Material, renderizador)
MODULES: tuple[tuple[str, str, str, Callable[[], None]], ...] = (
    ("painel", "Painel Executivo", ":material/dashboard:", render_executive_dashboard),
    ("ingestao", "Ingestão e Diagnóstico", ":material/upload_file:", render_ingestion_view),
    ("assistente", "Assistente Técnico", ":material/menu_book:", render_assistant_view),
    ("parametros", "Parâmetros e Auditoria", ":material/tune:", render_parameters_view),
)
_MODULE_KEYS = {key for key, *_ in MODULES}


def _select_module(key: str) -> None:
    st.session_state["module"] = key


def _database_status() -> tuple[str, str, str]:
    """(rótulo do banco, badge, tipo do badge) com o total real de lotes."""
    try:
        dialect = get_engine().dialect.name
        total = history_service.count_batches()
    except Exception:
        return "PostgreSQL", "INDISPONÍVEL", "off"
    label = "PostgreSQL" if dialect == "postgresql" else dialect.upper()
    return label, f"CONECTADO · {total} lote(s)", "ok"


def _render_sidebar(active: str) -> None:
    with st.sidebar:
        render_html('<div class="smt-brand">SMT Analytics</div><div class="smt-brand-sub">PLATAFORMA ACR</div>'
                    '<hr class="smt-side-hr">')

        with st.container(key="nav"):
            for key, label, icon, _ in MODULES:
                st.button(
                    label, icon=icon, key=f"nav_{key}", width="stretch",
                    type="primary" if key == active else "secondary",
                    on_click=_select_module, args=(key,),
                )

        render_html('<hr class="smt-side-hr">')
        render_account_block()

        db_label, db_text, db_kind = _database_status()
        gemini = badge("ONLINE", "ok") if GEMINI_API_KEY else badge("OFFLINE", "off")
        render_html(
            '<div class="smt-side-label">Status</div>'
            f'<div class="smt-side-row"><span>{db_label}</span>{badge(db_text, db_kind)}</div>'
            f'<div class="smt-side-row"><span>API Gemini</span>{gemini}</div>'
            '<hr class="smt-side-hr">'
        )
        render_account_actions()


def main() -> None:
    st.set_page_config(
        page_title="SMT Analytics | PLATAFORMA ACR",
        page_icon=":material/precision_manufacturing:",
        layout="wide",
        initial_sidebar_state="auto",
    )
    inject_custom_theme()

    try:
        get_engine()
    except Exception as exc:
        st.error(f"Banco de dados indisponível: {exc}", icon=":material/error:")
        st.stop()

    if "auth" not in st.session_state:
        render_login_view()
        return

    active = st.session_state.get("module", "painel")
    if active not in _MODULE_KEYS:
        active = "painel"
    st.session_state["module"] = active

    _render_sidebar(active)
    renderer = next(render for key, _, _, render in MODULES if key == active)
    renderer()


if __name__ == "__main__":
    main()
