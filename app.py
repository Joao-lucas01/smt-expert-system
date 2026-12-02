import streamlit as st

from config.settings import GEMINI_API_KEY
from database.connection import get_engine
from ui.auth_views import render_account_sidebar, render_login_view
from ui.theme import inject_custom_theme
from ui.views import (
    render_diagnostic_view,
    render_history_view,
    render_manual_assistant_view,
    render_methodology_view,
)


def _render_sidebar() -> None:
    with st.sidebar:
        st.markdown("## 🏭 Painel do Sistema")
        st.caption("Diagnóstico de Causa Raiz SMT")
        st.divider()

        render_account_sidebar()
        st.divider()

        ia_status = "🟢 Online" if GEMINI_API_KEY else "🔴 Offline"
        st.metric("Assistente de IA", ia_status)
        st.metric("Motor Determinístico", "🟢 Ativo")
        st.metric("Banco de Dados", "🟢 PostgreSQL" if get_engine().dialect.name == "postgresql" else "🟡 Local")
        if not GEMINI_API_KEY:
            st.caption("⚠️ Configure `GEMINI_API_KEY` no `.env` para habilitar a consulta a manuais.")

        st.divider()
        st.markdown("### Navegação")
        st.caption("📊 **Diagnóstico de Linha** — ETL SPI × AOI, diagnóstico e gravação do lote.")
        st.caption("📈 **Histórico** — KPIs, tendência e Pareto a partir do banco.")
        st.caption("📖 **Consulta a Manuais** — assistente técnico com roteamento automático de PDFs.")
        st.caption("🔬 **Arquitetura & Metodologia** — fundamentação técnica do sistema.")

        st.divider()
        st.caption("v2.0 · PostgreSQL + motor determinístico + IA ancorada")


def main() -> None:
    st.set_page_config(
        page_title="Sistema de Diagnóstico SMT",
        page_icon="🏭",
        layout="wide",
        # "auto": expandida em telas grandes, recolhida automaticamente em
        # telas pequenas (celular/tablet) — evita a sidebar cobrir o conteúdo.
        initial_sidebar_state="auto",
    )
    inject_custom_theme()

    try:
        get_engine()
    except Exception as exc:
        st.error(f"Banco de dados indisponível: {exc}")
        st.stop()

    if "auth" not in st.session_state:
        render_login_view()
        return

    _render_sidebar()

    st.title("🏭 Sistema Especialista de Diagnóstico SMT")
    st.caption(
        "Diagnóstico de Causa Raiz por Correlação Determinística SPI-AOI e Assistência Técnica Contextual"
    )

    # Divisão das abas principais
    tab_diagnostics, tab_history, tab_manuals, tab_arch = st.tabs([
        "📊 Diagnóstico de Linha",
        "📈 Histórico",
        "📖 Consulta a Manuais",
        "🔬 Arquitetura & Metodologia",
    ])

    with tab_diagnostics:
        render_diagnostic_view()

    with tab_history:
        render_history_view()

    with tab_manuals:
        render_manual_assistant_view()

    with tab_arch:
        render_methodology_view()


if __name__ == "__main__":
    main()
