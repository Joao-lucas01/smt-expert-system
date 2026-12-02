from io import BytesIO
from types import SimpleNamespace

import pytest

from config.settings import DEFAULT_GEMINI_MODEL
from services.llm_service import NOT_FOUND_MESSAGE, SYSTEM_INSTRUCTION, TechnicalManualAssistant

PDF = b"%PDF-1.7 fake"


class FakeModels:
    def __init__(self, text="Resposta"):
        self.calls = []
        self.text = text

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(text=self.text)


def _assistant(text="Resposta"):
    models = FakeModels(text)
    return TechnicalManualAssistant(api_key="", client=SimpleNamespace(models=models)), models


def test_default_model_and_low_temperature():
    assistant, models = _assistant()
    assert assistant.query_manual([("saki.pdf", PDF)], "Como calibrar?") == "Resposta"
    call = models.calls[0]
    assert call["model"] == DEFAULT_GEMINI_MODEL
    assert call["config"].temperature == pytest.approx(0.1)
    assert call["config"].system_instruction == SYSTEM_INSTRUCTION
    assert "EXCLUSIVAMENTE" in SYSTEM_INSTRUCTION


def test_accepts_bytes_streams_and_labelled_tuples():
    assistant, models = _assistant()
    stream = BytesIO(PDF)
    stream.name = "upload.pdf"
    assistant.query_manual([PDF, stream, ("banco.pdf", PDF)], "Pergunta")
    contents = models.calls[0]["contents"]
    labels = [c for c in contents if isinstance(c, str)]
    assert "[Manual 1: Documento 1]" in labels
    assert "[Manual 2: upload.pdf]" in labels
    assert "[Manual 3: banco.pdf]" in labels
    assert contents[-1].endswith("Pergunta técnica do operador: Pergunta")


def test_empty_answer_falls_back_to_not_found_message():
    assistant, _ = _assistant(text="")
    assert assistant.query_manual([PDF], "Pergunta") == NOT_FOUND_MESSAGE


def test_validation():
    assistant, _ = _assistant()
    with pytest.raises(ValueError, match="Nenhum manual"):
        assistant.query_manual([], "Pergunta")
    with pytest.raises(ValueError, match="vazia"):
        assistant.query_manual([PDF], "  ")
    with pytest.raises(ValueError, match="Chave"):
        TechnicalManualAssistant(api_key="")
