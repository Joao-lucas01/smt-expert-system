"""Assistente técnico (Gemini) ancorado estritamente nos manuais fornecidos.

Resiliência:
- Texto completo do manual (`pypdf`) quando cabe na janela do Gemini; só manuais
  muito grandes passam pela seleção das páginas mais relevantes (pergunta + histórico).
- Timeout rígido por requisição; cascata de modelos com 1 retry curto (0,8 s) apenas em 503/429.
  404, 401/403 e timeout avançam imediatamente para o próximo modelo.
- Extração do PDF em cache (SHA-256): cada manual é parseado uma única vez.
- Modo de Contingência Local: se a nuvem falhar, devolve os trechos mais
  relevantes extraídos localmente, nunca erros técnicos crus.
"""

from __future__ import annotations

import hashlib
import io
import logging
import re
import time
import unicodedata
from collections import OrderedDict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, BinaryIO, Optional, Union

from google import genai
from google.genai import types

from config.settings import (
    DEFAULT_GEMINI_MODEL,
    GEMINI_FALLBACK_MODELS,
    GEMINI_REQUEST_TIMEOUT_SECONDS,
    GEMINI_TEMPERATURE,
)

logger = logging.getLogger(__name__)

# Bytes vindos do banco/disco, um stream (upload do Streamlit) ou (rótulo, bytes).
PdfInput = Union[bytes, bytearray, BinaryIO, tuple[str, bytes]]

NOT_FOUND_MESSAGE = "Os manuais fornecidos não contemplam essa instrução."
LOCAL_MODE_LABEL = "Modo de Contingência Local"
LOCAL_MODE_NOTICE = (
    "Atendimento realizado localmente devido à instabilidade temporária da API. "
    "Os trechos abaixo foram extraídos diretamente do manual, sem interpretação da IA."
)
MAX_CONTEXT_PAGES = 18
MIN_CONTEXT_PAGES = 10
FULL_TEXT_CHAR_LIMIT = 60_000    # acima disso, seleciona só as páginas mais relevantes
CONTEXT_CHAR_BUDGET = 45_000     # teto aproximado do texto enviado quando há seleção
REQUEST_TIMEOUT_MS = GEMINI_REQUEST_TIMEOUT_SECONDS * 1000  # HttpOptions.timeout é em milissegundos
PDF_CACHE_SIZE = 8
HISTORY_TURNS = 6                # mensagens recentes enviadas ao modelo
HISTORY_CHARS = 1500             # limite por mensagem do histórico
# Mensagem de conversa: {"role": "user" | "assistant", "content": "..."}.
ChatTurn = Mapping[str, Any]
RETRY_DELAY_SECONDS = 0.8
_RETRYABLE_CODES = (429, 503)
_RETRYABLE_MARKERS = ("503", "429", "unavailable", "resource_exhausted", "overloaded")
_TIMEOUT_MARKERS = ("timeout", "timed out", "deadline")

SYSTEM_INSTRUCTION = (
    "Você é um engenheiro sênior especialista em processos de manufatura eletrônica SMT. "
    "Responda à dúvida técnica do operador usando EXCLUSIVAMENTE o conteúdo dos manuais em anexo. "
    "Regras obrigatórias:\n"
    "1. Não use conhecimento externo nem suposições; não invente parâmetros, valores, códigos de erro ou passos.\n"
    "2. Os manuais podem estar em outro idioma (ex.: inglês): relacione os termos da pergunta aos termos "
    "equivalentes do manual (ex.: \"alcance\" = \"reach\") e responda sempre em português do Brasil.\n"
    "3. Use o histórico da conversa apenas para entender a pergunta atual (ex.: \"o robô\" refere-se ao "
    "equipamento já discutido).\n"
    "4. Seja direto e objetivo: comece pela resposta; use passos numerados só para procedimentos e inclua "
    "os alertas de segurança presentes no manual. Cite a página consultada de forma breve (ex.: [Página 12]).\n"
    "5. Se a resposta não constar nos documentos, responda exatamente: "
    f"\"{NOT_FOUND_MESSAGE}\" e nada além disso.\n"
    "6. Nunca acrescente notas, observações, ressalvas ou comentários especulativos no final da resposta, "
    "nem texto em itálico sobre onde a informação poderia estar."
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


_PAGES_CACHE: "OrderedDict[str, tuple[str, ...]]" = OrderedDict()


def _parse_pages(data: bytes) -> tuple[str, ...]:
    try:
        from pypdf import PdfReader

        reader = PdfReader(io.BytesIO(data))
        pages = []
        for page in reader.pages:
            try:
                pages.append((page.extract_text() or "").strip())
            except Exception:  # página corrompida não derruba as demais
                pages.append("")
        return tuple(pages)
    except Exception as exc:
        logger.warning("Falha ao extrair texto do PDF: %s", exc)
        return ()


def extract_pages(data: bytes) -> list[str]:
    """Texto por página (lista vazia se o PDF for ilegível ou escaneado).

    Em cache (LRU, chave = SHA-256 dos bytes): o PDF é parseado uma só vez.
    """
    key = hashlib.sha256(data).hexdigest()
    cached = _PAGES_CACHE.get(key)
    if cached is None:
        cached = _parse_pages(data)
        _PAGES_CACHE[key] = cached
        while len(_PAGES_CACHE) > PDF_CACHE_SIZE:
            _PAGES_CACHE.popitem(last=False)
    else:
        _PAGES_CACHE.move_to_end(key)
    return list(cached)


# Léxico técnico bilíngue PT <-> EN (palavras já normalizadas, sem acentos).
_LEXICON_GROUPS: tuple[frozenset[str], ...] = tuple(
    frozenset(g.split())
    for g in (
        "alcance reach",
        "eixo eixos axis axes joint joints",
        "carga payload load",
        "peso weight",
        "velocidade speed",
        "precisao repetibilidade accuracy repeatability",
        "tensao voltage",
        "potencia power",
        "dimensao dimensoes dimension dimensions",
        "erro erros falha falhas error errors fault faults alarm alarms",
        "calibracao calibration",
        "pasta solda paste solder",
        "temperatura temperature",
        "refusao reflow",
        "especificacao especificacoes specification specifications",
    )
)
_LEXICON: dict[str, frozenset[str]] = {w: g for g in _LEXICON_GROUPS for w in g}


def expand_terms(terms: Sequence[str]) -> list[str]:
    """Termos originais seguidos dos equivalentes PT<->EN do léxico técnico."""
    expanded = list(terms)
    for term in terms:
        expanded.extend(sorted(_LEXICON.get(term, ())))
    return list(dict.fromkeys(expanded))


_SPEC_MARKERS = ("specification", "especificac", "technical data", "dados tecnicos")
_UNIT_RE = re.compile(r"\d\s?(?:mm|kg|um|\u03bcm|\u00b5m|\u00b0\s?c|v|w|hz|kw|mpa|bar)\b")


def spec_bonus(normalized: str) -> float:
    """Bônus para páginas de especificações técnicas (palavras-chave e densidade de unidades)."""
    bonus = 15.0 if any(marker in normalized for marker in _SPEC_MARKERS) else 0.0
    units = len(_UNIT_RE.findall(normalized))
    if units >= 8:
        bonus += 10.0
    elif units >= 3:
        bonus += 5.0
    return bonus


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
    base = distinct * 10.0 + min(frequency, 50) * 0.5
    return base + spec_bonus(normalized) if distinct else base


@dataclass(frozen=True)
class RankedPage:
    number: int
    text: str
    score: float


def retrieval_terms(query: str) -> list[str]:
    return expand_terms(query_terms(query))


def rank_pages(
    pages: Sequence[str], query: str, limit: int = MAX_CONTEXT_PAGES, char_budget: int = CONTEXT_CHAR_BUDGET
) -> list[RankedPage]:
    """Páginas mais relevantes (score > 0) dentro de `limit` páginas e ~`char_budget` caracteres,
    devolvidas em ordem de página."""
    terms = retrieval_terms(query)
    scored = [RankedPage(i, text, score_page(text, terms)) for i, text in enumerate(pages, start=1)]
    chosen: list[RankedPage] = []
    used = 0
    for page in sorted((p for p in scored if p.score > 0), key=lambda p: (-p.score, p.number)):
        if len(chosen) >= limit or (chosen and used + len(page.text) > char_budget):
            continue
        chosen.append(page)
        used += len(page.text)
    return sorted(chosen, key=lambda p: p.number)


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


def _recent_turns(history: Optional[Sequence[ChatTurn]]) -> list[ChatTurn]:
    return [t for t in (history or []) if str(t.get("content", "")).strip()][-HISTORY_TURNS:]


def _retrieval_query(user_query: str, history: Optional[Sequence[ChatTurn]]) -> str:
    """Pergunta + falas recentes do operador (para ranquear páginas em manuais grandes)."""
    previous = [str(t["content"])[:HISTORY_CHARS] for t in _recent_turns(history) if t.get("role") == "user"]
    return " ".join([*previous, user_query])


def _format_history(history: Optional[Sequence[ChatTurn]]) -> str:
    lines = []
    for turn in _recent_turns(history):
        speaker = "Operador" if turn.get("role") == "user" else "Assistente"
        lines.append(f"{speaker}: {str(turn['content']).strip()[:HISTORY_CHARS]}")
    return "\n".join(lines)


def _error_code(exc: BaseException) -> Optional[int]:
    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
    return code if isinstance(code, int) else None


def is_timeout_error(exc: BaseException) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    message = f"{type(exc).__name__} {exc}".lower()
    return any(marker in message for marker in _TIMEOUT_MARKERS)


def is_transient_error(exc: BaseException) -> bool:
    """Vale 1 retry curto no mesmo modelo? Só 503/429. 404, 401/403 e timeout avançam na cascata."""
    if is_timeout_error(exc):
        return False
    code = _error_code(exc)
    if code is not None:
        return code in _RETRYABLE_CODES
    if isinstance(exc, ConnectionError):
        return True
    message = f"{type(exc).__name__} {exc}".lower()
    return any(marker in message for marker in _RETRYABLE_MARKERS)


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
    def prepare_contexts(
        self, pdf_sources: Sequence[PdfInput], user_query: str, history: Optional[Sequence[ChatTurn]] = None
    ) -> list[ManualContext]:
        if not pdf_sources:
            raise ValueError("Nenhum manual selecionado para a consulta.")
        if not user_query.strip():
            raise ValueError("A pergunta técnica está vazia.")
        retrieval_query = _retrieval_query(user_query, history)
        contexts: list[ManualContext] = []
        for index, source in enumerate(pdf_sources, start=1):
            label, data = _read_pdf(source, index)
            pages = extract_pages(data)
            scanned = not any(pages)
            if scanned:
                ranked: tuple[RankedPage, ...] = ()
            elif sum(len(t) for t in pages) <= FULL_TEXT_CHAR_LIMIT:
                # Cabe com folga na janela do modelo: texto integral (evita falsos negativos
                # por idioma ou por tabelas no fim do documento). O score alimenta a contingência local.
                terms = retrieval_terms(retrieval_query)
                ranked = tuple(RankedPage(i, t, score_page(t, terms)) for i, t in enumerate(pages, start=1) if t)
            else:
                ranked = tuple(rank_pages(pages, retrieval_query))
                if len(ranked) < MIN_CONTEXT_PAGES:
                    # Completa com as primeiras páginas com texto para dar contexto ao modelo.
                    have = {p.number for p in ranked}
                    used = sum(len(p.text) for p in ranked)
                    extra: list[RankedPage] = []
                    for i, t in enumerate(pages, start=1):
                        if len(ranked) + len(extra) >= MIN_CONTEXT_PAGES or used >= CONTEXT_CHAR_BUDGET:
                            break
                        if t and i not in have:
                            extra.append(RankedPage(i, t, 0.0))
                            used += len(t)
                    ranked = tuple(sorted([*ranked, *extra], key=lambda p: p.number))
            contexts.append(ManualContext(label, data, ranked, scanned))
        return contexts

    def build_contents(
        self, pdf_sources: Sequence[PdfInput], user_query: str, history: Optional[Sequence[ChatTurn]] = None
    ) -> list[Any]:
        return self._contents_from(self.prepare_contexts(pdf_sources, user_query, history), user_query, history)

    @staticmethod
    def _contents_from(
        contexts: Sequence[ManualContext], user_query: str, history: Optional[Sequence[ChatTurn]] = None
    ) -> list[Any]:
        contents: list[Any] = []
        for index, ctx in enumerate(contexts, start=1):
            contents.append(f"[Manual {index}: {ctx.label}]")
            if ctx.scanned:
                contents.append(types.Part.from_bytes(data=ctx.data, mime_type="application/pdf"))
            else:
                contents.append("\n\n".join(f"[Página {p.number}]\n{p.text}" for p in ctx.pages))
        labels = "; ".join(c.label for c in contexts)
        transcript = _format_history(history)
        contents.append(
            f"Manuais disponíveis: {labels}\n\nCite o número das páginas consultadas."
            + (f"\n\nHistórico recente da conversa:\n{transcript}" if transcript else "")
            + f"\n\nPergunta técnica do operador: {user_query.strip()}"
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
                http_options=types.HttpOptions(timeout=REQUEST_TIMEOUT_MS),
            ),
        )
        return (getattr(response, "text", None) or "").strip() or NOT_FOUND_MESSAGE

    def ask(
        self, pdf_sources: Sequence[PdfInput], user_query: str, history: Optional[Sequence[ChatTurn]] = None
    ) -> AssistantAnswer:
        """Consulta com cascata de modelos; nunca propaga falhas da API (cai na contingência local)."""
        contexts = self.prepare_contexts(pdf_sources, user_query, history)
        contents = self._contents_from(contexts, user_query, history)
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
                    # Só 503/429 ganham 1 retry curto. 404, 401/403, timeout e demais erros
                    # avançam direto para o próximo modelo (e, por fim, à contingência local).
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
        terms = retrieval_terms(user_query)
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
