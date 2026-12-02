"""Views do Streamlit — adaptação mínima à plataforma persistida.

O redesign completo da interface será feito em etapa posterior; aqui apenas
ligamos as telas existentes aos novos serviços (ETL real, PostgreSQL,
analytics e catálogo de manuais), sem nenhum dado simulado.
"""

from __future__ import annotations

from datetime import date, timedelta

import streamlit as st

from config.settings import GEMINI_API_KEY
from core.engine import to_display_frame
from database.models import STATION_CATEGORIES
from services import batch_service, history_service, manual_router
from services.history_service import AnalyticsFilter
from services.llm_service import TechnicalManualAssistant
from ui.components import (
    render_diagnostic_table,
    render_distribution_chart,
    render_history_severity_chart,
    render_history_summary,
    render_history_trend_chart,
    render_metrics_summary,
)

_WRITE_ROLES = {"admin", "operator"}


def _current_user() -> dict:
    return st.session_state.get("auth") or {"username": "anônimo", "role": "visitor"}


def render_diagnostic_view() -> None:
    """Aba 1: ingestão SPI/AOI (.csv/.xlsx), diagnóstico e gravação do lote."""
    st.subheader("📊 Ingestão de Dados de Inspeção")
    st.write(
        "Carregue os relatórios de pasta de solda (SPI — SAKI 3Si-LD2 ou genérico) e de defeitos "
        "pós-refusão (AOI — Koh Young KSmart2 ou genérico), em .csv ou .xlsx."
    )

    col1, col2 = st.columns(2)
    with col1:
        spi_file = st.file_uploader("Relatório SPI", type=["csv", "xlsx"], key="upload_spi")
    with col2:
        aoi_file = st.file_uploader("Relatório AOI", type=["csv", "xlsx"], key="upload_aoi")

    if not (spi_file and aoi_file):
        st.info("Aguardando upload dos arquivos SPI e AOI.")
        return

    if st.button("⚙️ Executar Diagnóstico de Causa Raiz", type="primary"):
        try:
            with st.spinner("Executando ETL e correlacionando bases..."):
                st.session_state["batch_preview"] = batch_service.analyze_inspection_files(
                    spi_file, aoi_file, spi_file.name, aoi_file.name
                )
        except Exception as exc:
            st.session_state.pop("batch_preview", None)
            st.error(f"Falha na validação ou processamento dos dados: {exc}")
            return

    preview = st.session_state.get("batch_preview")
    if preview is None:
        return

    report = preview.ingestion.report
    st.success(
        f"ETL: SPI {report.spi_rows_read} linhas → {report.spi_components} componentes "
        f"({report.spi_pads_aggregated} pads agregados) | AOI {report.aoi_rows_read} linhas → "
        f"{report.aoi_real_defects} defeitos reais, {report.aoi_false_calls_filtered} falsos chamados filtrados."
    )
    for warning in report.warnings:
        st.caption(f"⚠️ {warning}")

    display_df = to_display_frame(preview.analysis.records)
    st.markdown("---")
    render_metrics_summary(display_df, preview.analysis.execution_time_ms)
    stats = preview.analysis.statistics
    c1, c2, c3 = st.columns(3)
    c1.metric("First Pass Yield", f"{stats.first_pass_yield_pct:.2f}%")
    c2.metric("NG PPM", f"{stats.defect_ppm:,.0f}")
    c3.metric("False Call PPM", f"{stats.false_call_ppm:,.0f}")
    st.markdown("---")

    if not display_df.empty:
        render_distribution_chart(display_df)
        render_diagnostic_table(display_df)
        st.download_button(
            label="⬇️ Baixar Relatório de Diagnóstico (.csv)",
            data=display_df.to_csv(index=False).encode("utf-8"),
            file_name="diagnostico_causa_raiz_smt.csv",
            mime="text/csv",
        )

    _render_persist_controls(preview)


def _render_persist_controls(preview: batch_service.BatchPreview) -> None:
    user = _current_user()
    if preview.is_duplicate:
        st.warning(f"Este par de arquivos já foi importado (lote {preview.duplicate_of}).")
        return
    if user["role"] not in _WRITE_ROLES:
        st.caption("🔒 Gravação no banco disponível apenas para operadores e administradores.")
        return

    report = preview.ingestion.report
    with st.form("persist_batch_form"):
        c1, c2, c3 = st.columns(3)
        line = c1.text_input("Linha", value=report.line_name or "")
        shift = c2.selectbox("Turno", ["", "A", "B", "C"])
        inspected = c3.date_input("Data da inspeção", value=report.inspected_date or date.today())
        if st.form_submit_button("💾 Salvar lote no banco", type="primary"):
            try:
                saved = batch_service.persist_batch(
                    preview, user["username"], line_name=line or None, shift=shift or None, inspected_date=inspected
                )
            except batch_service.DuplicateBatchError as exc:
                st.warning(str(exc))
            except Exception as exc:
                st.error(f"Falha ao gravar o lote: {exc}")
            else:
                st.session_state.pop("batch_preview", None)
                st.success(f"Lote {saved.batch_code} gravado ({saved.records_saved} diagnósticos).")


def render_history_view() -> None:
    """Aba 2: Analytics & séries temporais a partir do PostgreSQL."""
    st.subheader("📈 Histórico de Produção")

    today = date.today()
    c1, c2 = st.columns([2, 2])
    period = c1.date_input("Período", value=(today - timedelta(days=30), today))
    try:
        options = history_service.get_filter_options()
    except Exception as exc:
        st.error(f"Falha ao consultar o banco: {exc}")
        return
    lines = c2.multiselect("Linhas", options["line_name"])

    start, end = (period if isinstance(period, tuple) and len(period) == 2 else (period, period))
    report = history_service.build_analytics_report(
        AnalyticsFilter(start_date=start, end_date=end, line_name=lines or None)
    )
    if report.is_empty:
        st.info("Nenhum lote importado no período selecionado.")
        return

    kpis = report.kpis
    k1, k2, k3, k4 = st.columns(4)
    k1.metric("Lotes", kpis.batches)
    k2.metric("First Pass Yield", f"{kpis.first_pass_yield_pct:.2f}%")
    k3.metric("NG PPM", f"{kpis.defect_ppm:,.0f}")
    k4.metric("Falsos Chamados", f"{kpis.false_call_rate_pct:.1f}%")

    history_df = report.detail_table
    if history_df.empty:
        st.info("Sem defeitos reais registrados no período.")
        return

    st.markdown("---")
    render_history_summary(history_df)
    st.markdown("---")
    col1, col2 = st.columns(2)
    with col1:
        render_history_trend_chart(history_df)
    with col2:
        render_distribution_chart(history_df)
    render_history_severity_chart(history_df)

    with st.expander("📋 Ver ocorrências detalhadas do período"):
        render_diagnostic_table(history_df)


def render_manual_assistant_view() -> None:
    """Aba 3: assistente técnico com roteamento automático de manuais."""
    st.subheader("🤖 Assistente Técnico de Processo")
    st.write("Consulte procedimentos nos manuais do catálogo; o equipamento é identificado pela pergunta.")

    if "manuals_synced" not in st.session_state:
        try:
            manual_router.sync_manuals_from_disk()
        except Exception as exc:
            st.caption(f"⚠️ Não foi possível sincronizar a pasta manuals/: {exc}")
        st.session_state["manuals_synced"] = True

    user = _current_user()
    if user["role"] == "admin":
        _render_manual_upload(user["username"])

    catalog = manual_router.list_manuals()
    if not catalog:
        st.info("Nenhum manual no catálogo. Adicione PDFs na pasta manuals/ ou cadastre pelo formulário.")
        return

    if not GEMINI_API_KEY:
        st.error("Chave de API do Gemini não encontrada. Defina GEMINI_API_KEY no .env ou nos Secrets.")
        return

    user_query = st.text_area(
        "Descreva a falha ou informe o procedimento desejado:",
        placeholder="Ex: Como calibrar a altura de referência da SAKI 3Si-LD2?",
    )
    selected, reason = manual_router.detect_target_manuals(user_query, catalog) if user_query.strip() else ([], "")
    if user_query.strip():
        st.caption(reason)
    if user_query.strip() and not selected:
        labels = {m.label: m for m in catalog}
        chosen = st.multiselect("Selecione o(s) equipamento(s) no catálogo:", list(labels))
        selected = [labels[label] for label in chosen]

    if st.button("🔍 Consultar Manuais", type="primary", disabled=not (user_query.strip() and selected)):
        with st.spinner("Analisando manuais técnicos..."):
            try:
                pdfs = [(m.filename, manual_router.load_manual_bytes(m)) for m in selected]
                answer = TechnicalManualAssistant(api_key=GEMINI_API_KEY).query_manual(pdfs, user_query)
            except Exception as exc:
                st.error(f"Erro na consulta: {exc}")
                return
        st.markdown("### Parecer Técnico:")
        st.write(answer)


def _render_manual_upload(username: str) -> None:
    with st.expander("➕ Cadastrar manual no catálogo"):
        with st.form("manual_upload_form", clear_on_submit=True):
            pdf = st.file_uploader("Manual (.pdf)", type=["pdf"])
            c1, c2 = st.columns(2)
            equipment = c1.text_input("Equipamento", placeholder="SAKI 3Si-LD2")
            category = c2.selectbox("Estação", STATION_CATEGORIES)
            manufacturer = c1.text_input("Fabricante")
            model = c2.text_input("Modelo")
            aliases = st.text_input("Aliases (separados por vírgula)", placeholder="saki,3si,3si-ld2,spi,pasta")
            if st.form_submit_button("Salvar manual") and pdf is not None:
                try:
                    manual_router.register_manual(
                        pdf.name, pdf.getvalue(), equipment, category, username,
                        manufacturer=manufacturer, model=model, aliases=aliases,
                    )
                    st.success("Manual cadastrado.")
                except ValueError as exc:
                    st.error(str(exc))


def render_methodology_view() -> None:
    """Aba 4: Justificativa técnica e arquitetural."""
    st.subheader("🏗️ Fundamentação Arquitetural do Sistema")
    st.markdown("""
    ### Princípios de Engenharia de Software Adotados:
    * **Separação de Responsabilidades (SoC):** ETL (`core.ingestion`), Motor de Inferência (`core.engine`), Estatística (`core.statistics`), Persistência (`database/`), Serviços e Interface.
    * **Ciclo de Ciência de Dados:** Coleta (CSV/XLSX SAKI e Koh Young) → Limpeza (agregação worst-case por pad, filtro de falsos chamados, proteção contra Formula Injection) → EDA/Estatística (FPY, PPM, Pareto 80/20, média/desvio de volume) → Visualização → Comunicação.
    * **Motor Determinístico Vetorizado $O(N + M)$:** Junção relacional por chave composta e lista de decisão ordenada com regras rastreáveis (R00–R09), sem alucinações numéricas.
    * **Persistência Real:** PostgreSQL (Neon) via SQLAlchemy 2.0, com bloqueio de importação duplicada por SHA-256 do par SPI+AOI e trilha de auditoria.
    * **IA Ancorada:** Os manuais são roteados automaticamente pelo equipamento citado na pergunta e o modelo responde apenas com base nos PDFs enviados (temperatura 0.1).
    """)
