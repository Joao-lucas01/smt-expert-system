"""Assistente técnico (Gemini) ancorado estritamente nos manuais fornecidos."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, BinaryIO, Optional, Union

from google import genai
from google.genai import types

from config.settings import DEFAULT_GEMINI_MODEL, GEMINI_TEMPERATURE

# Bytes vindos do banco/disco, um stream (upload do Streamlit) ou (rótulo, bytes).
PdfInput = Union[bytes, bytearray, BinaryIO, tuple[str, bytes]]

NOT_FOUND_MESSAGE = "Os manuais fornecidos não contemplam essa instrução."

SYSTEM_INSTRUCTION = (
    "Você é um engenheiro sênior especialista em processos de manufatura eletrônica SMT. "
    "Responda à dúvida técnica do operador usando EXCLUSIVAMENTE o conteúdo dos manuais em anexo. "
    "Regras obrigatórias:\n"
    "1. Não use conhecimento externo nem suposições; não invente parâmetros, valores, códigos de erro ou passos.\n"
    "2. Cite o documento (nome do arquivo) e, quando disponível, a seção, página ou parâmetro de origem.\n"
    "3. Se a resposta não constar nos documentos, responda exatamente: "
    f"\"{NOT_FOUND_MESSAGE}\" e, se útil, indique qual tipo de manual conteria a informação.\n"
    "4. Seja direto e prático: procedimento em passos numerados, com alertas de segurança presentes no manual.\n"
    "5. Responda em português do Brasil."
)


def _read_pdf(source: PdfInput, index: int) -> tuple[str, bytes]:
    if isinstance(source, tuple):
        label, data = source
        return str(label), bytes(data)
    if isinstance(source, (bytes, bytearray)):
        return f"Documento {index}", bytes(source)
    if hasattr(source, "seek"):
        source.seek(0)
    label = str(getattr(source, "name", "") or f"Documento {index}")
    return label, source.read()


class TechnicalManualAssistant:
    """Consulta a manuais técnicos via Gemini, sem persistir o conteúdo enviado."""

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        temperature: float = GEMINI_TEMPERATURE,
        client: Optional[Any] = None,
    ):
        if not api_key and client is None:
            raise ValueError("Chave de API do Gemini não informada.")
        self.client = client if client is not None else genai.Client(api_key=api_key)
        self.model_name = model_name
        self.temperature = temperature

    def build_contents(self, pdf_sources: Sequence[PdfInput], user_query: str) -> list[Any]:
        if not pdf_sources:
            raise ValueError("Nenhum manual selecionado para a consulta.")
        if not user_query.strip():
            raise ValueError("A pergunta técnica está vazia.")

        contents: list[Any] = []
        labels: list[str] = []
        for index, source in enumerate(pdf_sources, start=1):
            label, data = _read_pdf(source, index)
            labels.append(label)
            contents.append(f"[Manual {index}: {label}]")
            contents.append(types.Part.from_bytes(data=data, mime_type="application/pdf"))
        contents.append(
            "Manuais disponíveis: " + "; ".join(labels) + f"\n\nPergunta técnica do operador: {user_query.strip()}"
        )
        return contents

    def query_manual(self, pdf_sources: Sequence[PdfInput], user_query: str) -> str:
        """Envia os PDFs (bytes do banco/disco ou uploads) e a dúvida do operador."""
        response = self.client.models.generate_content(
            model=self.model_name,
            contents=self.build_contents(pdf_sources, user_query),
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=self.temperature,
            ),
        )
        return (getattr(response, "text", None) or "").strip() or NOT_FOUND_MESSAGE
