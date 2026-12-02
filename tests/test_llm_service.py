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


# --------------------------------------------------------------------------- #
# pypdf, cascata de modelos e contingência local
# --------------------------------------------------------------------------- #
def make_text_pdf(pages: list[str]) -> bytes:
    """PDF mínimo (Helvetica) com uma linha de texto por página, sem dependências extras."""
    objects: list[bytes] = []
    n = len(pages)
    kids = " ".join(f"{3 + 2 * i} 0 R" for i in range(n))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {n} >>".encode())
    font_id = 3 + 2 * n
    for i, text in enumerate(pages):
        content_id = 4 + 2 * i
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {content_id} 0 R "
            f"/Resources << /Font << /F1 {font_id} 0 R >> >> >>".encode()
        )
        stream = f"BT /F1 12 Tf 50 700 Td ({text}) Tj ET".encode()
        objects.append(b"<< /Length %d >>\nstream\n" % len(stream) + stream + b"\nendstream")
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = b"%PDF-1.4\n"
    offsets = []
    for index, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out += f"{index} 0 obj\n".encode() + body + b"\nendobj\n"
    xref = len(out)
    out += f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode()
    for off in offsets:
        out += f"{off:010d} 00000 n \n".encode()
    out += f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF".encode()
    return out


MANUAL = make_text_pdf([
    "Introducao geral da maquina",
    "Calibracao da altura de referencia da impressora de pasta",
    "Manutencao do forno de refusao",
    "Lista de pecas sobressalentes",
])


class UnavailableError(Exception):
    code = 503

    def __init__(self):
        super().__init__("503 UNAVAILABLE. {'error': {'code': 503, 'status': 'UNAVAILABLE'}}")


class CascadeModels:
    """Falha com 503 nos modelos listados em `failing`; os demais respondem."""

    def __init__(self, failing=()):
        self.failing = set(failing)
        self.calls: list[str] = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs["model"])
        if kwargs["model"] in self.failing or "*" in self.failing:
            raise UnavailableError()
        return SimpleNamespace(text=f"ok via {kwargs['model']}")


def _cascade_assistant(models):
    return TechnicalManualAssistant(
        api_key="", client=SimpleNamespace(models=models), model_name="primario",
        fallback_models=["primario", "reserva-1", "reserva-2"], retry_delay=0,
    )


def test_pypdf_selects_relevant_pages_with_markers():
    assistant, models = _assistant()
    assistant.query_manual([("manual.pdf", MANUAL)], "Como fazer a calibração da altura?")
    contents = models.calls[0]["contents"]
    context = next(c for c in contents if isinstance(c, str) and "[Página" in c)
    assert "[Página 2]" in context and "Calibracao" in context
    assert not any(not isinstance(c, str) for c in contents)  # PDF com texto: sem bytes brutos
    assert "Cite o número das páginas" in contents[-1]


def test_scanned_pdf_falls_back_to_raw_bytes():
    assistant, models = _assistant()
    assistant.query_manual([("scan.pdf", PDF)], "Pergunta")
    assert any(not isinstance(c, str) for c in models.calls[0]["contents"])


def test_cascade_moves_to_fallback_after_503_on_primary():
    models = CascadeModels(failing={"primario"})
    answer = _cascade_assistant(models).ask([("manual.pdf", MANUAL)], "calibração da altura")
    assert answer.model == "reserva-1" and not answer.local_mode
    assert answer.served_by == "reserva-1"
    # 1 nova tentativa no primário antes de avançar
    assert models.calls == ["primario", "primario", "reserva-1"]


def test_local_contingency_when_every_model_fails():
    models = CascadeModels(failing={"*"})
    answer = _cascade_assistant(models).ask([("manual.pdf", MANUAL)], "calibração da altura de referência")
    assert answer.local_mode and answer.model is None
    assert answer.served_by == "Modo de Contingência Local"
    assert "[Página 2]" in answer.text and "Calibracao" in answer.text
    assert answer.pages == (2,)
    assert "instabilidade temporária" in answer.notice
    for raw in ("503", "UNAVAILABLE", "{'error'"):
        assert raw not in answer.text and raw not in answer.notice
    assert len(models.calls) == 6  # 3 modelos x 2 tentativas


def test_non_transient_error_skips_retry_but_still_degrades():
    class Rejecting:
        calls = 0

        def generate_content(self, **kwargs):
            Rejecting.calls += 1
            raise RuntimeError("API key not valid")

    answer = _cascade_assistant(Rejecting()).ask([("manual.pdf", MANUAL)], "calibração")
    assert answer.local_mode
    assert Rejecting.calls == 3  # uma tentativa por modelo


def test_model_cascade_has_no_duplicates():
    from config.settings import build_model_cascade

    assert build_model_cascade("a", "b, a ,c,,b") == ("a", "b", "c")


# --------------------------------------------------------------------------- #
# Texto completo, histórico e prompt
# --------------------------------------------------------------------------- #
def _context_text(models) -> str:
    return "\n".join(c for c in models.calls[0]["contents"] if isinstance(c, str) and "[Página" in c)


def test_small_manual_is_sent_in_full_even_without_term_match():
    pages = [f"Capitulo {i} generico" for i in range(1, 16)] + ["Tabela final: reach 1750 mm"]
    assistant, models = _assistant()
    # "alcance" (pt) não existe no manual em inglês: o texto completo evita o falso negativo.
    assistant.query_manual([("ur20.pdf", make_text_pdf(pages))], "qual o alcance em milimetros?")
    text = _context_text(models)
    assert all(f"[Página {i}]" in text for i in range(1, 17))
    assert "reach 1750 mm" in text


def test_large_manual_falls_back_to_relevant_pages(monkeypatch):
    from services import llm_service

    monkeypatch.setattr(llm_service, "FULL_TEXT_CHAR_LIMIT", 100)
    pages = [f"Capitulo {i} generico sem relacao" for i in range(1, 30)] + ["Calibracao da altura"]
    assistant, models = _assistant()
    assistant.query_manual([("grande.pdf", make_text_pdf(pages))], "calibracao")
    text = _context_text(models)
    assert "[Página 30]" in text
    assert text.count("[Página") == llm_service.MIN_CONTEXT_PAGES  # 1 relevante + completada


def test_large_manual_uses_history_to_rank_pages(monkeypatch):
    from services import llm_service

    monkeypatch.setattr(llm_service, "FULL_TEXT_CHAR_LIMIT", 100)
    pages = [f"Capitulo {i} generico sem relacao" for i in range(1, 40)] + ["Dados do robo UR20 braco"]
    history = [{"role": "user", "content": "Fale do braco do UR20"}]
    assistant, models = _assistant()
    assistant.ask([("grande.pdf", make_text_pdf(pages))], "e o alcance?", history)
    assert "[Página 40]" in _context_text(models)


def test_history_is_sent_to_model_in_last_content():
    assistant, models = _assistant()
    history = [
        {"role": "user", "content": "Qual o peso do UR20?"},
        {"role": "assistant", "content": "64 kg."},
    ]
    assistant.ask([("manual.pdf", MANUAL)], "e o alcance do robô?", history)
    last = models.calls[0]["contents"][-1]
    assert "Operador: Qual o peso do UR20?" in last and "Assistente: 64 kg." in last
    assert last.endswith("Pergunta técnica do operador: e o alcance do robô?")


def test_no_history_block_without_history():
    assistant, models = _assistant()
    assistant.ask([("manual.pdf", MANUAL)], "Pergunta")
    assert "Histórico" not in models.calls[0]["contents"][-1]


def test_system_prompt_forbids_speculative_footnotes():
    assert "Nunca acrescente notas" in SYSTEM_INSTRUCTION
    assert "itálico" in SYSTEM_INSTRUCTION


# --------------------------------------------------------------------------- #
# Performance: limite de contexto, cache, busca bilíngue, timeout e skip
# --------------------------------------------------------------------------- #
def test_context_limits_and_timeout_config():
    from config import settings
    from services import llm_service

    assert llm_service.FULL_TEXT_CHAR_LIMIT == 60_000
    assert llm_service.MAX_CONTEXT_PAGES == 18
    assert llm_service.CONTEXT_CHAR_BUDGET == 45_000
    assert llm_service.RETRY_DELAY_SECONDS == 0.8
    assert settings.GEMINI_REQUEST_TIMEOUT_SECONDS == 20
    assert llm_service.REQUEST_TIMEOUT_MS == 20_000  # SDK google-genai usa milissegundos


def test_request_sends_20s_timeout():
    assistant, models = _assistant()
    assistant.query_manual([("manual.pdf", MANUAL)], "calibração")
    assert models.calls[0]["config"].http_options.timeout == 20_000


def test_pdf_extraction_is_cached(monkeypatch):
    from services import llm_service

    llm_service._PAGES_CACHE.clear()
    calls = []
    original = llm_service._parse_pages
    monkeypatch.setattr(llm_service, "_parse_pages", lambda d: calls.append(1) or original(d))
    first = llm_service.extract_pages(MANUAL)
    second = llm_service.extract_pages(bytes(MANUAL))
    assert first == second and len(calls) == 1
    second.append("mutacao")  # a cópia devolvida não corrompe o cache
    assert llm_service.extract_pages(MANUAL) == first


def test_expand_terms_is_bilingual():
    from services.llm_service import expand_terms

    assert {"reach", "payload", "axes", "joint"} <= set(expand_terms(["alcance", "carga", "eixos"]))
    assert expand_terms(["alcance"])[0] == "alcance"


def test_portuguese_question_finds_english_spec_page(monkeypatch):
    from services import llm_service

    monkeypatch.setattr(llm_service, "FULL_TEXT_CHAR_LIMIT", 100)
    pages = [f"Chapter {i} generic safety text" for i in range(1, 60)]
    pages.append("Technical data\nReach 1750 mm Payload 20 kg Weight 64 kg")
    assistant, models = _assistant()
    assistant.query_manual([("ur20.pdf", make_text_pdf(pages))], "qual o alcance do robô?")
    assert "[Página 60]" in _context_text(models)


def test_spec_pages_get_bonus():
    from services.llm_service import score_page

    spec = "Technical data: reach 1750 mm, 20 kg, 24 V, 0.05 mm, 25 mm, 10 kg, 5 kg, 3 mm"
    plain = "The reach of the arm is discussed in general terms here."
    assert score_page(spec, ["reach"]) > score_page(plain, ["reach"])


def test_rank_pages_respects_page_and_char_budget():
    from services import llm_service

    pages = ["calibracao " + "x" * 9_000 for _ in range(30)]
    ranked = llm_service.rank_pages(pages, "calibracao")
    assert 1 <= len(ranked) <= llm_service.MAX_CONTEXT_PAGES
    assert sum(len(p.text) for p in ranked) <= llm_service.CONTEXT_CHAR_BUDGET + 9_100


@pytest.mark.parametrize("error", [
    type("NotFound", (Exception,), {"code": 404})("404 NOT_FOUND model"),
    type("Forbidden", (Exception,), {"code": 403})("403 PERMISSION_DENIED"),
    type("Unauth", (Exception,), {"code": 401})("401"),
    TimeoutError("timed out"),
    type("ReadTimeout", (Exception,), {})("The read operation timed out"),
])
def test_skip_to_next_model_without_retry(error):
    class Failing:
        def __init__(self):
            self.calls = []

        def generate_content(self, **kwargs):
            self.calls.append(kwargs["model"])
            if kwargs["model"] == "primario":
                raise error
            return SimpleNamespace(text="ok")

    models = Failing()
    answer = _cascade_assistant(models).ask([("manual.pdf", MANUAL)], "calibração")
    assert models.calls == ["primario", "reserva-1"] and answer.model == "reserva-1"


@pytest.mark.parametrize("code", [429, 503])
def test_retry_only_for_503_and_429(code):
    exc = type("Err", (Exception,), {"code": code})(str(code))
    from services.llm_service import is_transient_error

    assert is_transient_error(exc)
