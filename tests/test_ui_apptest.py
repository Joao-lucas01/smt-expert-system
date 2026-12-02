"""Fluxos da interface via `streamlit.testing.v1.AppTest` (4 módulos + login + chat)."""

from __future__ import annotations

from pathlib import Path

import pytest
from streamlit.testing.v1 import AppTest

from services import manual_router
from services.llm_service import AssistantAnswer
from tests.test_llm_service import make_text_pdf

TIMEOUT = 30
APP = Path(__file__).resolve().parent.parent / "app.py"


def _app() -> AppTest:
    return AppTest.from_file(str(APP), default_timeout=TIMEOUT)


def _login_as(at: AppTest, role: str = "admin") -> AppTest:
    at.session_state["auth"] = {"username": "tester", "role": role}
    return at


def _texts(at: AppTest) -> str:
    parts = [m.value for m in at.markdown] + [c.value for c in at.caption]
    return "\n".join(parts)


def test_login_screen_renders_without_emojis():
    at = _app().run()
    assert not at.exception
    assert [b.label for b in at.button if "Entrar" in b.label]
    assert "Acesso à Plataforma" in _texts(at)


@pytest.mark.parametrize("module", ["painel", "ingestao", "assistente", "parametros"])
def test_each_module_renders(module):
    at = _login_as(_app())
    at.session_state["module"] = module
    at.run()
    assert not at.exception, at.exception


def test_empty_dashboard_has_cta_inside_card_and_goes_to_ingestion():
    at = _login_as(_app())
    at.session_state["module"] = "painel"
    at.run()
    cta = next(b for b in at.button if b.label == "Ir para Ingestão e Diagnóstico")
    cta.click().run()
    assert at.session_state["module"] == "ingestao"


def test_filter_bar_has_short_presets_and_tooltips():
    from datetime import date, datetime

    from database.connection import session_scope
    from database.repositories import BatchRepository

    with session_scope() as session:
        BatchRepository(session).create_with_records(
            {"batch_code": "B1", "inspected_date": date(2026, 1, 5), "file_hash": "h1", "line_name": "SMT-01",
             "job_name": "JOB-A", "total_boards": 1, "total_spi_pads": 10, "total_real_defects": 1},
            [{"inspected_at": datetime(2026, 1, 5, 8, 0), "panel_barcode": "P1", "ref_des": "R1", "defect_type": "Bridge",
              "culprit_machine": "FORNO DE REFUSÃO", "severity": "Alta", "rule_code": "R08_REFLOW_BRIDGE",
              "action_detail": "x"}],
        )
    at = _login_as(_app())
    at.session_state["module"] = "painel"
    at.run()
    assert not at.exception, at.exception
    presets = next(w for w in at.get("button_group") if "Atalhos" in str(w.proto.label))
    assert list(presets.options) == ["Tudo", "7 dias", "30 dias"]
    helps = {m.label: m.help for m in at.multiselect}
    assert "origem provável do defeito" in helps["Estação Culpada"]
    assert "criticidade do defeito" in helps["Severidade"]


# --------------------------------------------------------------------------- #
# Assistente: chat contínuo com herança do equipamento
# --------------------------------------------------------------------------- #
class _FakeAssistant:
    calls: list[tuple[list[str], str, list]] = []

    def __init__(self, api_key: str):
        pass

    def ask(self, pdfs, question, history=None):
        _FakeAssistant.calls.append(([name for name, _ in pdfs], question, list(history or [])))
        return AssistantAnswer(f"Resposta {len(_FakeAssistant.calls)}", "fake", False, ())


@pytest.fixture
def assistant_env(monkeypatch):
    import ui.views as views

    _FakeAssistant.calls = []
    monkeypatch.setattr(views, "GEMINI_API_KEY", "key")
    monkeypatch.setattr(views, "TechnicalManualAssistant", _FakeAssistant)
    manual_router.register_manual("ur20.pdf", make_text_pdf(["alcance"]), "Robo UR20", "GERAL", "t",
                                  manufacturer="Universal Robots", model="UR20", aliases="ur20")
    manual_router.register_manual("saki.pdf", make_text_pdf(["altura"]), "SAKI 3Si-LD2", "SPI", "t",
                                  aliases="saki")
    return views


def _ask(at: AppTest, text: str) -> AppTest:
    at.chat_input[0].set_value(text).run()
    assert not at.exception, at.exception
    return at


def test_chat_inherits_equipment_and_sends_history(assistant_env):
    at = _login_as(_app())
    at.session_state["module"] = "assistente"
    at.run()
    _ask(at, "Qual o peso do UR20?")
    _ask(at, "e qual o alcance em milímetros do robô?")

    assert [c[0] for c in _FakeAssistant.calls] == [["ur20.pdf"], ["ur20.pdf"]]
    _, _, history = _FakeAssistant.calls[1]
    assert [h["role"] for h in history] == ["user", "assistant"]
    assert history[0]["content"] == "Qual o peso do UR20?"
    assert len(at.chat_message) == 4
    rendered = _texts(at)
    assert "Manual consultado: ur20.pdf" in rendered
    assert "Atendido por" not in rendered and "Páginas:" not in rendered


def test_chat_without_machine_or_active_equipment_asks_for_selection(assistant_env):
    at = _login_as(_app())
    at.session_state["module"] = "assistente"
    at.run()
    _ask(at, "qual o alcance?")
    assert _FakeAssistant.calls == []
    assert any("manualmente" in w.value for w in at.warning)


def test_new_conversation_clears_history_and_active_equipment(assistant_env):
    at = _login_as(_app())
    at.session_state["module"] = "assistente"
    at.run()
    _ask(at, "Qual o peso do UR20?")
    next(b for b in at.button if b.label == "Nova conversa").click().run()
    assert at.session_state["assist_messages"] == []
    assert "assist_active" not in at.session_state
    _ask(at, "e o alcance?")
    assert len(_FakeAssistant.calls) == 1  # sem equipamento ativo: pede seleção


def test_local_mode_shows_subtle_notice(assistant_env, monkeypatch):
    def local_ask(self, pdfs, question, history=None):
        return AssistantAnswer("trecho", None, True, (), notice="Aviso local")

    monkeypatch.setattr(_FakeAssistant, "ask", local_ask)
    at = _login_as(_app())
    at.session_state["module"] = "assistente"
    at.run()
    _ask(at, "Qual o peso do UR20?")
    assert "Modo de Contingência Local: Aviso local" in _texts(at)

