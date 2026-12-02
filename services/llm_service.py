"""Assistente técnico (Gemini) ancorado estritamente nos manuais fornecidos.

Resiliência:
- Pré-seleção de páginas relevantes via `pypdf` (contexto compacto, menos tokens).
- Cascata de modelos com 1 nova tentativa curta por modelo em falhas transitórias.
- Modo de Contingência Local: se a nuvem falhar, devolve os trechos mais
  relevantes extraídos localmente, nunca erros técnicos crus.
"""

from __future__ import annotations

import io
import logging
import re
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Optional, Union

from google import genai
from google.genai import types

from config.settings import DEFAULT_GEMINI_MODEL, GEMINI_FALLBACK_MODELS, GEMINI_TEMPERATURE

logger = logging.getLogger(__name__)

# Bytes vindos do banco/disco, um stream (upload do Streamlit) ou (rótulo, bytes).
PdfInput = Union[bytes, bytearray, BinaryIO, tuple[str, bytes]]

NOT_FOUND_MESSAGE = "Os manuais fornecidos não contemplam essa instrução."
LOCAL_MODE_LABEL = "Modo de Contingência Local"
LOCAL_MODE_NOTICE = (
    "Atendimento realizado localmente devido à instabilidade temporária da API. "
    "Os trechos abaixo foram extraídos diretamente do manual, sem interpretação da IA."
)
MAX_CONTEXT_PAGES = 12
MIN_CONTEXT_PAGES = 10
RETRY_DELAY_SECONDS = 1.0
_TRANSIENT_MARKERS = (
    "503", "429", "500", "404", "unavailable", "resource_exhausted", "timeout", "timed out",
    "deadline", "overloaded", "not_found", "internal",
)

SYSTEM_INSTRUCTION = (
    "Você é um engenheiro sênior especialista em processos de manufatura eletrônica SMT. "
    "Responda à dúvida técnica do operador usando EXCLUSIVAMENTE o conteúdo dos manuais em anexo. "
    "Regras obrigatórias:\n"
    "1. Não use conhecimento externo nem suposições; não invente parâmetros, valores, códigos de erro ou passos.\n"
    "2. Cite o documento (nome do arquivo) e o número das páginas consultadas (ex.: [Página 12]).\n"
    "3. Se a resposta não constar nos documentos, responda exatamente: "
    f"\"{NOT_FOUND_MESSAGE}\" e, se útil, indique qual tipo de manual conteria a informação.\n"
    "4. Seja direto e prático: procedimento em passos numerados, com alertas de segurança presentes no manual.\n"
    "5. Responda em português do Brasil."
)


# --------------------------------------------------------------------------- #
# Leitura e pontuação de páginas
# --------------------------------------------------------------------------- #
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


def normalize_text(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text.lower())
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


_STOPWORDS = frozenset(
    "a o as os um uma de da do das dos em na no nas nos para por com sem e ou que como qual quais "
    "se ao aos e eh ser sao foi the of to and is in on for".split()
)


def query_terms(query: str) -> list[str]:
    tokens = re.findall(r"[a-z0-9]+", normalize_text(query))
    return list(dict.fromkeys(t for t in tokens if len(t) > 2 and t not in _STOPWORDS))


def extract_pages(data: bytes) -> list[str]:
    """Texto por página (lista vazia se o PDF for ilegível ou escaneado)."""
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page in reader.pages:
            try:
                pages.append((page.extract_text() or "").strip())
            except Exception:  # página corrompida não derruba as demais
                pages.append("")
        return pages
    except Exception as exc:
        logger.warning("Falha ao extrair texto do PDF: %s", exc)
        return []


def score_page(text: str, terms: Sequence[str]) -> float:
    """Relevância léxica: termos distintos presentes (peso alto) + frequência (peso baixo)."""
    if not text or not terms:
        return 0.0
    normalized = normalize_text(text)
    words = re.findall(r"[a-z0-9]+", normalized)
    counts: dict[str, int] = {}
    for word in words:
        counts[word] = counts.get(word, 0) + 1
    distinct = sum(1 for t in terms if t in counts or t in normalized)
    frequency = sum(counts.get(t, 0) for t in terms)
    return distinct * 10.0 + min(frequency, 50) * 0.5


@dataclass(frozen=True)
class RankedPage:
    number: int
    text: str
    score: float


def rank_pages(pages: Sequence[str], query: str, limit: int = MAX_CONTEXT_PAGES) -> list[RankedPage]:
    """Páginas mais relevantes (score > 0), devolvidas em ordem de página."""
    terms = query_terms(query)
    scored = [RankedPage(i, text, score_page(text, terms)) for i, text in enumerate(pages, start=1)]
    best = sorted((p for p in scored if p.score > 0), key=lambda p: (-p.score, p.number))[:limit]
    return sorted(best, key=lambda p: p.number)


@dataclass(frozen=True)
class ManualContext:
    label: str
    data: bytes
    pages: tuple[RankedPage, ...]
    scanned: bool  # sem texto extraível: enviar PDF bruto


@dataclass(frozen=True)
class AssistantAnswer:
    text: str
    model: Optional[str]          # None => Modo de Contingência Local
    local_mode: bool
    sources: tuple[str, ...]
    pages: tuple[int, ...] = ()
    notice: str = ""
    attempts: tuple[str, ...] = field(default_factory=tuple)

    @property
    def served_by(self) -> str:
        return LOCAL_MODE_LABEL if self.local_mode else str(self.model)


def is_transient_error(exc: BaseException) -> bool:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    if isinstance(code, int) and code in (429, 500, 503, 404):
        return True
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    message = f"{type(exc).__name__} {exc}".lower()
    return any(marker in message for marker in _TRANSIENT_MARKERS)


class TechnicalManualAssistant:
    """Consulta a manuais técnicos via Gemini, sem persistir o conteúdo enviado."""

    def __init__(
        self,
        api_key: str,
        model_name: str = DEFAULT_GEMINI_MODEL,
        temperature: float = GEMINI_TEMPERATURE,
        client: Optional[Any] = None,
        fallback_models: Optional[Sequence[str]] = None,
        retry_delay: float = RETRY_DELAY_SECONDS,
    ):
        if not api_key and client is None:
            raise ValueError("Chave de API do Gemini não informada.")
        self.client = client if client is not None else genai.Client(api_key=api_key)
        self.model_name = model_name
        self.temperature = temperature
        self.retry_delay = retry_delay
        fallbacks = GEMINI_FALLBACK_MODELS if fallback_models is None else tuple(fallback_models)
        self.cascade: tuple[str, ...] = tuple(dict.fromkeys([model_name, *fallbacks]))

    # ------------------------------------------------------------------ #
    def prepare_contexts(self, pdf_sources: Sequence[PdfInput], user_query: str) -> list[ManualContext]:
        if not pdf_sources:
            raise ValueError("Nenhum manual selecionado para a consulta.")
        if not user_query.strip():
            raise ValueError("A pergunta técnica está vazia.")
        contexts: list[ManualContext] = []
        for index, source in enumerate(pdf_sources, start=1):
            label, data = _read_pdf(source, index)
            pages = extract_pages(data)
            scanned = not any(pages)
            ranked = () if scanned else tuple(rank_pages(pages, user_query))
            if not scanned and len(ranked) < MIN_CONTEXT_PAGES:
                # Completa com as primeiras páginas com texto para dar contexto ao modelo.
                have = {p.number for p in ranked}
                extra = [RankedPage(i, t, 0.0) for i, t in enumerate(pages, start=1) if t and i not in have]
                ranked = tuple(sorted([*ranked, *extra[: MIN_CONTEXT_PAGES - len(ranked)]], key=lambda p: p.number))
            contexts.append(ManualContext(label, data, ranked, scanned))
        return contexts

    def build_contents(self, pdf_sources: Sequence[PdfInput], user_query: str) -> list[Any]:
        return self._contents_from(self.prepare_contexts(pdf_sources, user_query), user_query)

    @staticmethod
    def _contents_from(contexts: Sequence[ManualContext], user_query: str) -> list[Any]:
        contents: list[Any] = []
        for index, ctx in enumerate(contexts, start=1):
            contents.append(f"[Manual {index}: {ctx.label}]")
            if ctx.scanned:
                contents.append(types.Part.from_bytes(data=ctx.data, mime_type="application/pdf"))
            else:
                contents.append("\n\n".join(f"[Página {p.number}]\n{p.text}" for p in ctx.pages))
        labels = "; ".join(c.label for c in contexts)
        contents.append(
            f"Manuais disponíveis: {labels}\n\nCite o número das páginas consultadas."
            f"\n\nPergunta técnica do operador: {user_query.strip()}"
        )
        return contents

    # ------------------------------------------------------------------ #
    def _call(self, model: str, contents: list[Any]) -> str:
        response = self.client.models.generate_content(
            model=model,
            contents=contents,
            config=types.GenerateContentConfig(
                system_instruction=SYSTEM_INSTRUCTION,
                temperature=self.temperature,
            ),
        )
        return (getattr(response, "text", None) or "").strip() or NOT_FOUND_MESSAGE

    def ask(self, pdf_sources: Sequence[PdfInput], user_query: str) -> AssistantAnswer:
        """Consulta com cascata de modelos; nunca propaga falhas da API (cai na contingência local)."""
        contexts = self.prepare_contexts(pdf_sources, user_query)
        contents = self._contents_from(contexts, user_query)
        sources = tuple(c.label for c in contexts)
        pages = tuple(sorted({p.number for c in contexts for p in c.pages}))
        attempts: list[str] = []

        for model in self.cascade:
            for attempt in (1, 2):
                try:
                    text = self._call(model, contents)
                except Exception as exc:
                    transient = is_transient_error(exc)
                    attempts.append(f"{model}: {type(exc).__name__}")
                    logger.warning("Gemini %s falhou (tentativa %d): %s", model, attempt, exc)
                    # Erros permanentes (chave inválida, requisição rejeitada) não ganham nova
                    # tentativa, mas ainda avançam na cascata e, por fim, na contingência local.
                    if not transient:
                        break
                    if attempt == 1 and self.retry_delay > 0:
                        time.sleep(self.retry_delay)
                    continue
                return AssistantAnswer(text, model, False, sources, pages, attempts=tuple(attempts))

        return self._local_answer(contexts, user_query, tuple(attempts))

    def query_manual(self, pdf_sources: Sequence[PdfInput], user_query: str) -> str:
        """Compatibilidade: devolve apenas o texto da resposta."""
        return self.ask(pdf_sources, user_query).text

    # ------------------------------------------------------------------ #
    @staticmethod
    def _local_answer(
        contexts: Sequence[ManualContext], user_query: str, attempts: tuple[str, ...]
    ) -> AssistantAnswer:
        terms = query_terms(user_query)
        parts: list[str] = []
        numbers: set[int] = set()
        for ctx in contexts:
            relevant = sorted((p for p in ctx.pages if p.score > 0), key=lambda p: -p.score)[:3]
            if ctx.scanned:
                parts.append(f"**{ctx.label}**: documento escaneado, sem texto pesquisável para consulta local.")
                continue
            if not relevant:
                parts.append(f"**{ctx.label}**: nenhum trecho relevante encontrado para a pergunta.")
                continue
            parts.append(f"**{ctx.label}**")
            for page in sorted(relevant, key=lambda p: p.number):
                numbers.add(page.number)
                parts.append(f"[Página {page.number}]\n> " + _excerpt(page.text, terms).replace("\n", "\n> "))
        body = "\n\n".join(parts) if parts else NOT_FOUND_MESSAGE
        return AssistantAnswer(
            text=body, model=None, local_mode=True, sources=tuple(c.label for c in contexts),
            pages=tuple(sorted(numbers)), notice=LOCAL_MODE_NOTICE, attempts=attempts,
        )


def _excerpt(text: str, terms: Sequence[str], width: int = 900) -> str:
    """Janela do texto em torno da primeira ocorrência de um termo da pergunta."""
    flat = re.sub(r"[ \t]+", " ", text).strip()
    if len(flat) <= width:
        return flat
    normalized = normalize_text(flat)
    # normalize_text pode alterar o comprimento (NFKD); usa a posição apenas se compatível.
    positions = [normalized.find(t) for t in terms if normalized.find(t) >= 0] if len(normalized) == len(flat) else []
    start = max(min(positions) - width // 4, 0) if positions else 0
    snippet = flat[start : start + width].strip()
    return ("..." if start else "") + snippet + ("..." if start + width < len(flat) else "")
