"""Os 4 módulos funcionais da plataforma.

1. Painel Executivo          — consultas reais no PostgreSQL (history_service)
2. Ingestão e Diagnóstico    — ETL + motor determinístico + gravação (batch_service)
3. Assistente Técnico        — roteamento de manuais + Gemini (manual_router, llm_service)
4. Parâmetros e Auditoria    — limites do motor, lotes e trilha de auditoria
"""

from __future__ import annotations

import hashlib
import html
from datetime import date, timedelta
from typing import Any, Optional

import pandas as pd
import streamlit as st

from config.settings import GEMINI_API_KEY
from core.engine import RULES, to_display_frame
from core.ingestion import ingest_inspection_datasets
from database.models import STATION_CATEGORIES
from services import batch_service, history_service, manual_router
from services.history_service import AnalyticsFilter
from services.llm_service import LOCAL_MODE_LABEL, AssistantAnswer, TechnicalManualAssistant
from ui.auth_views import current_user
from ui.components import (
    SHORT_MACHINE_NAMES,
    audit_table,
    chart_card,
    csv_download,
    daily_spi_volume,
    filter_by_search,
    fmt_float,
    fmt_int,
    kpi_row,
    pareto_chart,
    prepare_audit_table,
    severity_donut_chart,
    severity_totals_caption,
    short_machine,
    top_offenders_chart,
    trend_chart,
)
from ui.theme import SEVERITY_ORDER, badge, empty_state, page_header, render_html, section_title

WRITE_ROLES = {"admin", "operator"}
GRID_WIDE = [1.25, 1]
AUTO_DETECT = "Detecção Automática pela Pergunta"
SHIFTS = ["", "T1", "T2", "T3"]


def _role() -> str:
    return str(current_user()["role"])


def _username() -> str:
    return str(current_user()["username"])


def _db_error(exc: Exception) -> None:
    st.error(f"Falha ao consultar o banco de dados: {exc}", icon=":material/error:")


# =========================================================================== #
# 1. Painel Executivo
# =========================================================================== #
_PRESETS = ("Tudo", "7 dias", "30 dias")


def _apply_preset(bounds: tuple[date, date]) -> None:
    preset = st.session_state.get("f_preset")
    first, last = bounds
    if preset == "Tudo":
        st.session_state["f_start"], st.session_state["f_end"] = first, last
    elif preset in ("7 dias", "30 dias"):
        days = 7 if preset == "7 dias" else 30
        st.session_state["f_start"] = max(first, last - timedelta(days=days - 1))
        st.session_state["f_end"] = last
    st.session_state["f_preset"] = None


def _init_period(bounds: tuple[date, date]) -> None:
    """Inicializa (ou reancora) o período com o intervalo real do banco."""
    if st.session_state.get("f_bounds") != bounds:
        st.session_state["f_bounds"] = bounds
        st.session_state["f_start"], st.session_state["f_end"] = bounds


def _filter_bar(bounds: tuple[date, date], options: dict[str, list[str]]) -> Optional[AnalyticsFilter]:
    _init_period(bounds)
    with st.container(key="filterbar"):
        cols = st.columns([1, 1, 1.45, 1.55, 1.2, 1.05], gap="small", vertical_alignment="bottom")
        start = cols[0].date_input("Data Inicial", key="f_start", format="DD/MM/YYYY")
        end = cols[1].date_input("Data Final", key="f_end", format="DD/MM/YYYY")
        cols[2].segmented_control(
            "Atalhos", _PRESETS, key="f_preset", on_change=_apply_preset, args=(bounds,),
            help=f"Tudo, ou os últimos 7/30 dias a partir da última data gravada ({bounds[1]:%d/%m/%Y}).",
        )
        machines = cols[3].multiselect(
            "Estação Culpada", options["culprit_machine"], key="f_machine", placeholder="Todas",
            format_func=short_machine,
            help="Equipamento da linha SMT identificado pelo motor determinístico como origem provável do "
                 "defeito (ex.: Impressora de Pasta, Pick & Place, Forno de Refusão).",
        )
        severity_options = [s for s in SEVERITY_ORDER if s in options["severity"]] or list(SEVERITY_ORDER)
        severities = cols[4].multiselect("Severidade", severity_options, key="f_sev", placeholder="Todas",
            help="Nível de criticidade do defeito (Crítica, Alta, Média ou Baixa), calculado a partir das "
                 "medições de SPI e do tipo de falha detectada na AOI.",
        )
        with cols[5].popover("Mais filtros", icon=":material/filter_list:", width="stretch"):
            lines = st.multiselect("Linha", options["line_name"], key="f_line", placeholder="Todas")
            jobs = st.multiselect("Placa (Job)", options["job_name"], key="f_job", placeholder="Todas")

    if not isinstance(start, date) or not isinstance(end, date):
        st.warning("Informe Data Inicial e Data Final.", icon=":material/warning:")
        return None
    if start > end:
        st.warning("A Data Inicial deve ser anterior ou igual à Data Final.", icon=":material/warning:")
        return None
    return AnalyticsFilter(
        start_date=start, end_date=end, line_name=lines or None, job_name=jobs or None,
        culprit_machine=machines or None, severity=severities or None,
    )


def render_executive_dashboard() -> None:
    page_header("Painel Executivo", "Indicadores de qualidade SMT consolidados do PostgreSQL")
    try:
        first, last = history_service.get_date_bounds()
        options = history_service.get_filter_options() if first else {}
    except Exception as exc:
        _db_error(exc)
        return

    if first is None or last is None:
        with st.container(key="card_empty"):
            empty_state(
                "Nenhum lote gravado no banco",
                "Importe os relatórios SPI (SAKI) e AOI (Koh Young) em Ingestão e Diagnóstico, "
                "confirme a gravação do lote e os indicadores aparecerão aqui.",
            )
            if st.button("Ir para Ingestão e Diagnóstico", type="primary", icon=":material/upload_file:"):
                st.session_state["module"] = "ingestao"
                st.rerun()
        return

    filters = _filter_bar((first, last), options)
    if filters is None:
        return
    try:
        report = history_service.build_analytics_report(filters, detail_limit=5000)
        cross = history_service.get_cross_counts(filters, "defect_type", "severity")
        limits = batch_service.get_process_parameters()
    except Exception as exc:
        _db_error(exc)
        return

    if report.is_empty:
        empty_state("Sem lotes no recorte", "Nenhum lote corresponde aos filtros selecionados. Amplie o período ou remova filtros.")
        return

    k = report.kpis
    kpi_row([
        ("Placas Inspecionadas", fmt_int(k.boards), f"{k.batches} lote(s) no período"),
        ("Defeitos Reais (NG)", fmt_int(k.real_defects), f"{k.defective_boards} placa(s) com defeito"),
        ("First Pass Yield (%)", fmt_float(k.first_pass_yield_pct, 2), "Placas sem defeito real / placas inspecionadas"),
        ("Defeitos (PPM)", fmt_int(k.defect_ppm), f"Defeitos por milhão de oportunidades ({fmt_int(k.opportunities)} pads)"),
        ("Falsos Chamados Filtrados", fmt_int(k.false_calls), f"{fmt_float(k.false_call_rate_pct, 1)}% das chamadas AOI"),
    ])
    if filters.has_record_filters:
        st.caption("KPIs de produção consideram período, linha e placa; estação e severidade filtram gráficos e tabela.")

    left, right = st.columns(GRID_WIDE, gap="small")
    with left, chart_card("Evolução Diária de Defeitos (NG) e Volume Médio SPI (%)",
                          "limites IPC-A-610 tracejados", key="trend"):
        trend_chart(report.daily_series, daily_spi_volume(report.spi_volume_by_batch), limits, key="dash_trend")
    with right, chart_card("Pareto 80/20 de Causas Raiz por Equipamento", key="pareto"):
        pareto_chart(report.root_cause_pareto, key="dash_pareto", label_map=SHORT_MACHINE_NAMES)

    left, right = st.columns([1, 1], gap="small")
    with left, chart_card("Top Componentes Ofensores (RefDes)", "10 maiores do período", key="offenders"):
        top_offenders_chart(report.component_pareto, key="dash_offenders")
    with right, chart_card("Distribuição por Severidade", key="severity"):
        severity_donut_chart(cross, key="dash_severity")
        severity_totals_caption(cross)

    _occurrences_table(report.detail_table, total=k.filtered_records)


def _occurrences_table(detail: pd.DataFrame, total: int) -> None:
    with st.container(key="card_occurrences"):
        head, search_col, export_col = st.columns([2.2, 1.6, 0.8], vertical_alignment="bottom", gap="small")
        with head:
            shown = min(len(detail), total)
            section_title("Ocorrências Auditáveis", f"{fmt_int(shown)} de {fmt_int(total)} registro(s)")
        query = search_col.text_input(
            "Buscar RefDes / Barcode", key="occ_search", placeholder="Ex.: R12 ou PNL0001",
            label_visibility="collapsed",
        )
        table = filter_by_search(prepare_audit_table(detail), query)
        with export_col:
            csv_download(table, "ocorrencias_smt.csv", key="occ_csv")
        audit_table(table, key="occ_table", height=400)
        if total > len(detail):
            st.caption("A tabela exibe as 5.000 ocorrências mais recentes; refine os filtros para auditar o restante.")


# =========================================================================== #
# 2. Ingestão e Diagnóstico
# =========================================================================== #
def _files_signature(*files: Any) -> str:
    digest = hashlib.sha256()
    for f in files:
        digest.update(f"{f.name}:{f.size}:".encode())
        digest.update(f.getvalue())
    return digest.hexdigest()


def _prefill_metadata(spi_file: Any, aoi_file: Any) -> None:
    """Lê os arquivos uma vez por par e extrai Linha, Job, Data e Turno automaticamente."""
    signature = _files_signature(spi_file, aoi_file)
    if st.session_state.get("ing_signature") == signature:
        return
    st.session_state["ing_signature"] = signature
    st.session_state.pop("batch_preview", None)
    st.session_state.pop("ing_saved", None)
    try:
        sniff = ingest_inspection_datasets(spi_file, aoi_file, spi_file.name, aoi_file.name)
    except Exception as exc:
        st.session_state["ing_sniff_error"] = str(exc)
        return
    st.session_state.pop("ing_sniff_error", None)
    report = sniff.report
    st.session_state["ing_line"] = report.line_name or ""
    st.session_state["ing_job"] = report.job_name or ""
    # Data real do arquivo; None => sem timestamps (o usuário informa nos metadados opcionais).
    st.session_state["ing_date"] = report.inspected_date
    st.session_state["ing_shift"] = report.shift or ""


def render_ingestion_view() -> None:
    page_header("Ingestão e Diagnóstico", "ETL SPI x AOI, motor determinístico e gravação do lote")
    role = _role()

    with st.container(key="card_uploads"):
        section_title("Envie 1 par de arquivos por lote (1 relatório SPI + 1 relatório AOI)", ".csv ou .xlsx")
        c_spi, c_aoi = st.columns([1, 1], gap="medium")
        spi_file = c_spi.file_uploader("SPI — SAKI 3Si-LD2", type=["csv", "xlsx"], key="upload_spi")
        aoi_file = c_aoi.file_uploader("AOI — Koh Young", type=["csv", "xlsx"], key="upload_aoi")

        if spi_file and aoi_file:
            _prefill_metadata(spi_file, aoi_file)
        if st.session_state.get("ing_sniff_error"):
            st.error(f"Arquivos inválidos: {st.session_state['ing_sniff_error']}", icon=":material/error:")

        run = st.button(
            "Executar Prévia de Diagnóstico", type="primary", icon=":material/play_arrow:",
            disabled=not (spi_file and aoi_file),
        )

        with st.expander("Ajustar metadados manualmente (opcional)", expanded=False):
            c1, c2 = st.columns(2, gap="small")
            line = c1.text_input("Linha", key="ing_line", placeholder="Ex.: SMT-01")
            job = c2.text_input("Placa / Job", key="ing_job", placeholder="Ex.: JOB-A")
            c3, c4 = st.columns(2, gap="small")
            shift = c3.selectbox("Turno", SHIFTS, key="ing_shift", format_func=lambda s: s or "Automático / não informado")
            inspected = c4.date_input("Data da Inspeção", key="ing_date", format="DD/MM/YYYY")
            st.caption("Linha, job, data e turno são extraídos dos arquivos; preencha apenas para sobrescrever.")

    if run and spi_file and aoi_file:
        try:
            with st.spinner("Executando ETL e correlacionando SPI x AOI..."):
                st.session_state["batch_preview"] = batch_service.analyze_inspection_files(
                    spi_file, aoi_file, spi_file.name, aoi_file.name, job_name=(job or "").strip() or None
                )
            st.session_state.pop("ing_saved", None)
        except Exception as exc:
            st.session_state.pop("batch_preview", None)
            st.error(f"Falha na validação ou processamento dos dados: {exc}", icon=":material/error:")
            return

    preview: Optional[batch_service.BatchPreview] = st.session_state.get("batch_preview")
    if preview is None:
        if not (spi_file and aoi_file):
            st.caption("Carregue os dois relatórios para habilitar a prévia de diagnóstico.")
        return

    _render_preview(preview, role, line, shift, inspected if isinstance(inspected, date) else None)


def _render_preview(
    preview: batch_service.BatchPreview, role: str, line: str, shift: str, inspected: Optional[date]
) -> None:
    report = preview.ingestion.report
    analysis = preview.analysis
    section_title("Resumo do Pipeline ETL", f"Job {preview.job_name or 'não identificado'}")
    kpi_row([
        ("Pads SPI -> Componentes", f"{fmt_int(report.spi_rows_read)} -> {fmt_int(report.spi_components)}",
         f"{fmt_int(report.spi_pads_aggregated)} pads agregados no pior caso por componente"),
        ("AOI Bruto", fmt_int(report.aoi_rows_read), "Linhas lidas do relatório AOI"),
        ("False Calls Filtrados", fmt_int(report.aoi_false_calls_filtered), "Chamadas AOI confirmadas como OK"),
        ("Defeitos Reais (NG)", fmt_int(report.aoi_real_defects), "Defeitos encaminhados ao motor de regras"),
        ("Latência (ms)", fmt_float(analysis.execution_time_ms, 2), "Correlação + classificação vetorizada"),
    ])
    for warning in report.warnings:
        st.caption(f"Aviso do ETL: {warning}")

    _render_persist_controls(preview, role, line, shift, inspected)

    records = analysis.records
    display = to_display_frame(records)
    if display.empty:
        empty_state("Nenhum defeito real no lote", "Todas as chamadas AOI foram classificadas como falso chamado ou OK.")
        return

    severity_cross = (
        records.groupby(["defect_type", "severity"]).size().reset_index(name="count")
        .rename(columns={"defect_type": "row", "severity": "col"})
    )
    left, right = st.columns(GRID_WIDE, gap="small")
    with left, chart_card("Pareto de Causas Raiz do Lote", key="lot_pareto"):
        pareto_chart(analysis.root_cause_pareto, key="lot_pareto_chart", label_map=SHORT_MACHINE_NAMES)
    with right, chart_card("Distribuição por Severidade", key="lot_severity"):
        severity_donut_chart(severity_cross, key="lot_severity_chart")
        severity_totals_caption(severity_cross)

    with st.container(key="card_lot_table"):
        head, export_col = st.columns([3, 0.8], vertical_alignment="bottom", gap="small")
        with head:
            section_title("Diagnóstico Detalhado do Lote", f"{len(display)} defeito(s) com regra e pior pad SPI")
        table = prepare_audit_table(display)
        with export_col:
            csv_download(table, "diagnostico_lote_smt.csv", key="lot_csv")
        audit_table(table, key="lot_table", height=380)


def _render_persist_controls(
    preview: batch_service.BatchPreview, role: str, line: str, shift: str, inspected: Optional[date]
) -> None:
    saved = st.session_state.get("ing_saved")
    c1, c2 = st.columns([1.1, 2], vertical_alignment="center", gap="small")
    blocked = preview.is_duplicate or role not in WRITE_ROLES or saved is not None
    clicked = c1.button(
        "Confirmar e Salvar Lote no PostgreSQL", type="primary", icon=":material/database:",
        width="stretch", disabled=blocked, key="persist_batch",
    )
    with c2:
        if saved:
            st.success(f"Lote {saved} gravado no PostgreSQL.", icon=":material/check_circle:")
        elif preview.is_duplicate:
            st.warning(
                f"Gravação bloqueada: o par de arquivos (SHA-256 {preview.ingestion.report.file_hash[:12]}...) "
                f"já existe no banco como lote {preview.duplicate_of}.",
                icon=":material/warning:",
            )
        elif role not in WRITE_ROLES:
            st.info("Perfil somente leitura: a gravação é restrita a operadores e administradores.",
                    icon=":material/lock:")
        else:
            st.caption("Revise a prévia abaixo antes de confirmar. Linha, turno e data vêm dos metadados do lote.")

    if clicked and not blocked:
        try:
            persisted = batch_service.persist_batch(
                preview, _username(), line_name=(line or "").strip() or None, shift=shift or None,
                inspected_date=inspected,
            )
        except batch_service.DuplicateBatchError as exc:
            st.warning(str(exc), icon=":material/warning:")
        except Exception as exc:
            st.error(f"Falha ao gravar o lote: {exc}", icon=":material/error:")
        else:
            st.session_state["ing_saved"] = persisted.batch_code
            st.toast(f"Lote {persisted.batch_code} gravado ({persisted.records_saved} diagnósticos).",
                     icon=":material/check_circle:")
            st.rerun()


# =========================================================================== #
# 3. Assistente Técnico
# =========================================================================== #
def _quick_pick(label: str) -> None:
    st.session_state["assist_equipment"] = label
    st.session_state["assist_run"] = True


def _new_conversation() -> None:
    for key in ("assist_messages", "assist_active", "assist_pending", "assist_need_pick"):
        st.session_state.pop(key, None)


def render_assistant_view() -> None:
    page_header("Assistente Técnico", "Consulta ancorada nos manuais cadastrados no PostgreSQL")
    if "manuals_synced" not in st.session_state:
        try:
            manual_router.sync_manuals_from_disk()
        except Exception as exc:
            st.caption(f"Não foi possível sincronizar a pasta manuals/: {exc}")
        st.session_state["manuals_synced"] = True

    try:
        catalog = manual_router.list_manuals()
    except Exception as exc:
        _db_error(exc)
        return

    left, right = st.columns([2.1, 1], gap="small")
    with left:
        _render_consultation(catalog)
    with right:
        _render_library(catalog)


def _render_message(message: dict[str, Any]) -> None:
    if message["role"] == "user":
        with st.chat_message("user", avatar=":material/person:"):
            st.markdown(message["content"])
        return
    with st.chat_message("assistant", avatar=":material/precision_manufacturing:"):
        # Saída da IA renderizada como Markdown puro (sem HTML).
        st.markdown(message["content"])
        if message.get("manual"):
            st.caption(f"Manual consultado: {message['manual']}")
        if message.get("local"):
            st.caption(f"{LOCAL_MODE_LABEL}: {message.get('notice', '')}")


def _render_consultation(catalog: list[manual_router.ManualDescriptor]) -> None:
    labels = {m.label: m for m in catalog}
    if st.session_state.get("assist_equipment") not in [AUTO_DETECT, *labels]:
        st.session_state["assist_equipment"] = AUTO_DETECT
    messages: list[dict[str, Any]] = st.session_state.setdefault("assist_messages", [])

    with st.container(key="card_consult"):
        head, reset = st.columns([4, 1.1], vertical_alignment="center", gap="small")
        with head:
            section_title("Consulta Técnica")
        reset.button("Nova conversa", key="assist_reset", type="tertiary", icon=":material/add_comment:",
                     width="stretch", on_click=_new_conversation)
        equipment = st.selectbox("Equipamento", [AUTO_DETECT, *labels], key="assist_equipment")
        if not GEMINI_API_KEY:
            st.warning("API Gemini OFFLINE: defina GEMINI_API_KEY no ambiente ou em Secrets para habilitar consultas.",
                       icon=":material/warning:")
        chat_box = st.container()
        prompt = st.chat_input(
            "Pergunte sobre o equipamento (Enter envia, Shift+Enter quebra linha)",
            key="assist_input", disabled=not (GEMINI_API_KEY and catalog),
        )

        question = (prompt or "").strip()
        retry = False
        if not question and st.session_state.pop("assist_run", False):
            question, retry = str(st.session_state.pop("assist_pending", "") or ""), True

        with chat_box:
            for message in messages:
                _render_message(message)
            if question and GEMINI_API_KEY:
                _answer_question(question, catalog, labels, equipment, messages, retry)
            elif not messages:
                st.caption("Ex.: Como calibrar a altura de referência da SAKI 3Si-LD2? "
                           "Perguntas seguintes mantêm o equipamento da conversa.")
            pending = st.session_state.get("assist_need_pick")
            if pending:
                _render_quick_pick(catalog, pending)


def _answer_question(
    question: str,
    catalog: list[manual_router.ManualDescriptor],
    labels: dict[str, manual_router.ManualDescriptor],
    equipment: str,
    messages: list[dict[str, Any]],
    retry: bool,
) -> None:
    """Roteia (com herança do equipamento ativo), consulta o Gemini e acrescenta o turno ao chat."""
    st.session_state.pop("assist_need_pick", None)
    user_turn = {"role": "user", "content": question}
    already_shown = retry and bool(messages) and messages[-1] == user_turn  # reenvio após escolha manual
    history = [dict(m) for m in (messages[:-1] if already_shown else messages)]
    if not already_shown:
        messages.append(user_turn)
        _render_message(user_turn)

    if equipment == AUTO_DETECT:
        selected, reason, _ = manual_router.resolve_target_manuals(
            question, catalog, st.session_state.get("assist_active", [])
        )
        if not selected:  # sem máquina na pergunta e sem equipamento ativo: pede seleção
            st.session_state["assist_pending"] = question
            st.session_state["assist_need_pick"] = reason
            return
    else:
        selected = [labels[equipment]]

    result = _run_query(selected, question, history)
    if result is None:
        messages.pop()
        return
    st.session_state["assist_active"] = [m.filename for m in selected]
    reply = {
        "role": "assistant", "content": result.text, "manual": ", ".join(m.filename for m in selected),
        "local": result.local_mode, "notice": result.notice,
    }
    messages.append(reply)
    _render_message(reply)


def _render_quick_pick(catalog: list[manual_router.ManualDescriptor], reason: str) -> None:
    with st.container(key="card_quickpick"):
        st.warning(reason, icon=":material/warning:")
        st.caption("Selecione o equipamento para consultar com 1 clique:")
        cols = st.columns(min(len(catalog), 3) or 1, gap="small")
        for index, manual in enumerate(catalog):
            cols[index % len(cols)].button(
                manual.equipment_name, key=f"pick_{manual.id}", width="stretch",
                on_click=_quick_pick, args=(manual.label,), help=manual.label,
            )


def _run_query(
    selected: list[manual_router.ManualDescriptor], question: str, history: list[dict[str, Any]]
) -> Optional[AssistantAnswer]:
    try:
        with st.spinner("Consultando manuais técnicos..."):
            pdfs = [(m.filename, manual_router.load_manual_bytes(m)) for m in selected]
            return TechnicalManualAssistant(api_key=GEMINI_API_KEY).ask(pdfs, question, history)
    except ValueError as exc:
        st.warning(str(exc), icon=":material/warning:")
    except Exception:
        # Falha inesperada (ex.: manual ilegível): mensagem limpa, sem detalhes técnicos da API.
        st.error("Não foi possível concluir a consulta agora. Tente novamente em instantes.",
                 icon=":material/error:")
    return None


def _render_library(catalog: list[manual_router.ManualDescriptor]) -> None:
    is_admin = _role() == "admin"
    with st.container(key="card_library"):
        section_title("Biblioteca Técnica", f"{len(catalog)} manual(is)")
        if not catalog:
            st.caption("Nenhum manual cadastrado.")
        for manual in catalog:
            info, action = st.columns([5, 1], vertical_alignment="center", gap="small")
            with info:
                vendor = " ".join(p for p in (manual.manufacturer, manual.model) if p) or "Fabricante não informado"
                render_html(
                    f"{badge(manual.station_category.replace('_', ' '), 'teal')} "
                    f"<b>{_esc(manual.equipment_name)}</b><br>"
                    f'<span style="font-size:12.5px;color:#4B5563">{_esc(vendor)} | {_esc(manual.filename)}</span>'
                )
                if manual.aliases:
                    st.caption("Aliases: " + ", ".join(manual.aliases))
            if is_admin and manual.id is not None:
                if action.button("", key=f"del_manual_{manual.id}", icon=":material/delete:",
                                 help=f"Remover {manual.filename}", type="tertiary"):
                    manual_router.delete_manual(manual.id, _username())
                    st.rerun()

    if is_admin:
        _render_manual_upload()


def _esc(text: Any) -> str:
    return html.escape(str(text))


def _render_manual_upload() -> None:
    with st.expander("Cadastrar Novo Manual PDF", icon=":material/menu_book:"):
        with st.form("manual_upload_form", clear_on_submit=True, border=False):
            equipment = st.text_input("Equipamento", placeholder="SAKI 3Si-LD2")
            category = st.selectbox("Categoria", STATION_CATEGORIES, format_func=lambda c: c.replace("_", " "))
            c1, c2 = st.columns(2, gap="small")
            manufacturer = c1.text_input("Fabricante")
            model = c2.text_input("Modelo")
            aliases = st.text_input("Palavras-chave / Aliases", placeholder="saki, 3si, spi, pasta")
            pdf = st.file_uploader("Manual (.pdf)", type=["pdf"])
            submitted = st.form_submit_button("Salvar no Banco", type="primary", width="stretch")
        if submitted:
            if pdf is None or not equipment.strip():
                st.warning("Informe o equipamento e selecione o PDF.", icon=":material/warning:")
                return
            try:
                manual_router.register_manual(
                    pdf.name, pdf.getvalue(), equipment, str(category), _username(),
                    manufacturer=manufacturer, model=model, aliases=aliases,
                )
            except ValueError as exc:
                st.error(str(exc), icon=":material/error:")
            else:
                st.success("Manual cadastrado no PostgreSQL.", icon=":material/check_circle:")
                st.rerun()


# =========================================================================== #
# 4. Parâmetros e Auditoria
# =========================================================================== #
_RULE_CONDITIONS = {
    "R00": "Defeito AOI sem medição SPI correspondente",
    "R01": "Volume mínimo SPI < limite mínimo",
    "R02": "Volume máximo SPI > limite máximo",
    "R03": "Altura média SPI < altura mínima",
    "R04": "Volume conforme + defeito Missing",
    "R05": "Volume conforme + defeito Shift (agrava se deslocamento > limite)",
    "R06": "Volume conforme + defeito Polarity",
    "R07": "Volume conforme + defeito Tombstone",
    "R08": "Volume conforme + defeito Bridge",
    "R09": "Volume conforme + defeito Insufficient Solder",
    "R99": "Padrão de defeito não coberto pelas regras",
}


def rules_reference_table() -> pd.DataFrame:
    rows = []
    for code, rule in RULES.items():
        short = code.value.split("_", 1)[0]
        rows.append({
            "Código": short,
            "Regra": code.value,
            "Condição": _RULE_CONDITIONS.get(short, ""),
            "Estação Culpada": short_machine(rule.culprit),
            "Severidade": rule.severity,
        })
    return pd.DataFrame(rows)


def render_parameters_view() -> None:
    page_header("Parâmetros e Auditoria", "Limites do motor, lotes importados e trilha de auditoria")
    tab_audit, tab_rules = st.tabs([
        ":material/history: Lotes e Auditoria",
        ":material/tune: Limites do Motor",
    ])
    with tab_audit:
        _render_audit_tab()
    with tab_rules:
        _render_rules_tab()


def _render_rules_tab() -> None:
    is_admin = _role() == "admin"
    try:
        params = batch_service.get_process_parameters()
    except Exception as exc:
        _db_error(exc)
        return

    with st.container(key="card_params"):
        section_title("Limites de Processo", "" if is_admin else "somente leitura")
        st.write("Calibre os limites aceitáveis de pasta de solda (SPI) e posicionamento (AOI) usados pelo "
                 "motor na classificação automática de defeitos.")
        with st.form("params_form", border=False):
            c1, c2, c3, c4 = st.columns(4, gap="small")
            min_vol = c1.number_input("Volume mínimo (%)", 0.0, 500.0, params["min_volume_pct"], 1.0,
                                      disabled=not is_admin)
            max_vol = c2.number_input("Volume máximo (%)", 0.0, 500.0, params["max_volume_pct"], 1.0,
                                      disabled=not is_admin)
            min_h = c3.number_input("Altura mínima (µm)", 0.0, 1000.0, params["min_height_um"], 1.0,
                                    disabled=not is_admin)
            max_off = c4.number_input("Deslocamento máximo (µm)", 0.0, 2000.0, params["max_offset_um"], 1.0,
                                      disabled=not is_admin)
            saved = st.form_submit_button("Salvar Parâmetros", type="primary",
                                          disabled=not is_admin, icon=":material/check_circle:")
        if saved and is_admin:
            try:
                batch_service.update_process_parameters(
                    _username(), min_volume_pct=min_vol, max_volume_pct=max_vol,
                    min_height_um=min_h, max_offset_um=max_off,
                )
            except ValueError as exc:
                st.error(str(exc), icon=":material/warning:")
            else:
                st.success("Parâmetros atualizados. Novas prévias usarão os novos limites.",
                           icon=":material/check_circle:")
        if not is_admin:
            st.caption("Edição restrita ao perfil administrador.")

    with st.expander("Consultar critérios de classificação do motor", expanded=False):
        st.dataframe(rules_reference_table(), hide_index=True, width="stretch", height=420,
                     column_config={"Condição": st.column_config.TextColumn(width="large")})


def _render_audit_tab() -> None:
    is_admin = _role() == "admin"
    try:
        batches = batch_service.list_batches_overview()
        audit = batch_service.get_audit_log(limit=200)
    except Exception as exc:
        _db_error(exc)
        return

    with st.container(key="card_batches"):
        section_title("Lotes Persistidos", f"{len(batches)} lote(s)")
        if batches.empty:
            st.caption("Nenhum lote gravado.")
        else:
            batches = batches.assign(shift=batches["shift"].map(lambda v: "—" if pd.isna(v) or not str(v).strip() else v))
            st.dataframe(
                batches.drop(columns=["batch_id"]), hide_index=True, width="stretch", height=300,
                column_config={
                    "batch_code": "Lote", "inspected_date": st.column_config.DateColumn("Data", format="DD/MM/YYYY"),
                    "line_name": "Linha", "job_name": "Job", "shift": "Turno", "total_boards": "Placas",
                    "total_real_defects": "NG", "false_calls_filtered": "Falsos Chamados",
                    "first_pass_yield_pct": st.column_config.NumberColumn("FPY (%)", format="%.2f"),
                    "defect_ppm": st.column_config.NumberColumn("Defeitos (PPM)", format="%.0f"),
                    "imported_by": "Importado por",
                    "imported_at": st.column_config.DatetimeColumn("Importado em", format="DD/MM/YYYY HH:mm"),
                    "spi_filename": "Arquivo SPI", "aoi_filename": "Arquivo AOI", "file_hash": "SHA-256",
                },
            )
            if is_admin:
                _render_batch_delete(batches)

    with st.container(key="card_audit"):
        section_title("Eventos Recentes", "200 mais recentes")
        st.dataframe(
            audit, hide_index=True, width="stretch", height=300,
            column_config={
                "timestamp": st.column_config.DatetimeColumn("Data/Hora", format="DD/MM/YYYY HH:mm:ss"),
                "username": "Usuário", "action": "Ação",
                "details": st.column_config.TextColumn("Detalhes", width="large"),
            },
        )


def _render_batch_delete(batches: pd.DataFrame) -> None:
    codes = dict(zip(batches["batch_code"], batches["batch_id"]))
    c1, c2, c3 = st.columns([2, 1.4, 1], vertical_alignment="bottom", gap="small")
    code = c1.selectbox("Excluir lote", list(codes), index=None, placeholder="Selecione o lote", key="del_batch")
    confirm = c2.checkbox("Confirmo a exclusão (diagnósticos em cascata)", key="del_confirm")
    if c3.button("Excluir Lote", icon=":material/delete:", disabled=not (code and confirm), width="stretch"):
        if code and batch_service.delete_batch(int(codes[code]), _username()):
            st.session_state.pop("del_batch", None)
            st.session_state.pop("del_confirm", None)
            st.toast(f"Lote {code} excluído.", icon=":material/check_circle:")
            st.rerun()
        st.warning("Lote não encontrado (já pode ter sido excluído).", icon=":material/warning:")


__all__ = [
    "render_assistant_view",
    "render_executive_dashboard",
    "render_ingestion_view",
    "render_parameters_view",
    "rules_reference_table",
]
