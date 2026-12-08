"""Assistente técnico (Gemini) ancorado estritamente nos manuais fornecidos.

Resiliência:
- Texto completo do manual (`pypdf`) quando cabe na janela do Gemini; só manuais
  muito grandes passam pela seleção das páginas mais relevantes (pergunta + histórico),
  com expansão bilíngue PT<->EN, ponderação IDF, páginas de índice e páginas adjacentes.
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
import math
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
    "equivalentes do manual (ex.: \"alcance\" = \"reach\", \"programa/receita\" = \"program/inspection data/recipe\", "
    "\"criar\" = \"create/new/wizard\") e responda sempre em português do Brasil.\n"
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
    "se ao aos e eh ser sao foi fazer faz faco sobre manual manuais the of to and is in on for".split()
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
        "calibracao calibrar calibration calibrate",
        "pasta solda paste solder",
        "temperatura temperature",
        "refusao refluxo reflow",
        "especificacao especificacoes specification specifications",
        # Programação e operação de SPI (SAKI) e AOI (Koh Young)
        "programa programas programar programacao receita receitas program programs programming recipe recipes job jobs library",
        "criar cria criacao novo nova gerar cadastrar cadastro create creating creation new make making wizard setup register",
        "inspecao inspecionar verificacao verificar inspection inspect inspectiondata verify verification",
        "placa placas painel paineis pcb board boards panel panels",
        "componente componentes peca pecas component components part parts package",
        "pad pads ilha ilhas terminal terminais pad pads land lands pin pins lead leads",
        "gerber cad bom coordenadas arquivo arquivos importar importacao gerber cad bom coordinate coordinates file files import importing",
        "fiducial fiduciais marca marcas alinhamento alinhar fiducial fiducials mark marks alignment align",
        "iluminacao luz camera lente foco imagem lighting light illumination camera lens focus image",
        "limite limites limiar limiares tolerancia tolerancias parametro parametros limit limits threshold thresholds tolerance tolerances parameter parameters setting settings",
        "volume altura area deslocamento offset volume height area offset shift",
        "defeito defeitos falso falsos chamado chamados positivo positivos ponte curto ausente polaridade defect defects false call calls bridge bridging missing polarity tombstone",
        "configurar configuracao ajuste ajustar ensinar ensino configure configuration setup adjust adjustment teach teaching",
        "manutencao limpeza limpar preventiva maintenance clean cleaning preventive",
        "passo passos procedimento instrucao instrucoes step steps procedure instruction instructions workflow",
        "estencil stencil impressora rodo stencil printer squeegee",
        "bico bicos alimentador feeder nozzle nozzles feeder feeders",
        "iniciar ligar desligar parar emergencia reset start stop emergency reset",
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
_SPEC_QUERY_HINTS = frozenset(
    (
        "alcance", "reach", "carga", "payload", "peso", "weight", "velocidade", "speed",
        "precisao", "repetibilidade", "accuracy", "repeatability", "tensao", "voltage",
        "potencia", "power", "dimensao", "dimensoes", "dimension", "dimensions",
        "especificacao", "especificacoes", "specification", "specifications", "temperatura", "temperature",
    )
)
_TOC_MARKERS = ("table of contents", "contents", "indice", "sumario")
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


def _is_toc_page(normalized: str, page_number: int) -> bool:
    if page_number > 15 or not normalized:
        return False
    return any(marker in normalized for marker in _TOC_MARKERS) or normalized.count("....") >= 3


def rank_pages(
    pages: Sequence[str], query: str, limit: int = MAX_CONTEXT_PAGES, char_budget: int = CONTEXT_CHAR_BUDGET
) -> list[RankedPage]:
    """Páginas mais relevantes (score > 0) dentro de `limit` páginas e ~`char_budget` caracteres,
    devolvidas em ordem de página.

    Em manuais grandes, pondera os termos por especificidade (IDF) para evitar que o nome
    da máquina (ex.: "spi" em um manual de SPI) ofusque termos de intenção (ex.: "create",
    "program", "wizard"), inclui páginas de índice iniciais e expande a página seguinte
    dos melhores trechos para não cortar procedimentos passo a passo ao meio.
    """
    raw_terms = query_terms(query)
    terms = expand_terms(raw_terms)
    if not pages or not terms:
        return []

    normalized_pages = [normalize_text(text) for text in pages]
    page_counts: list[dict[str, int]] = []
    doc_freq: dict[str, int] = {t: 0 for t in terms}

    for normalized in normalized_pages:
        counts: dict[str, int] = {}
        if normalized:
            for word in re.findall(r"[a-z0-9]+", normalized):
                counts[word] = counts.get(word, 0) + 1
            for t in terms:
                if t in counts or t in normalized:
                    doc_freq[t] += 1
        page_counts.append(counts)

    total_pages = max(len(pages), 1)
    use_idf = total_pages >= 15
    wants_spec = any(t in _SPEC_QUERY_HINTS for t in terms)

    # Peso IDF: termos raros valem mais; termos presentes em >60% das páginas valem pouco.
    weights: dict[str, float] = {}
    for t in terms:
        if not use_idf:
            weights[t] = 1.0
        else:
            df = doc_freq[t]
            ratio = df / total_pages
            idf = math.log((total_pages + 1.0) / (df + 1.0)) + 0.5
            weights[t] = idf * (0.25 if ratio > 0.6 else 1.0)

    scored: list[RankedPage] = []
    for i, (text, normalized, counts) in enumerate(zip(pages, normalized_pages, page_counts), start=1):
        if not text:
            scored.append(RankedPage(i, text, 0.0))
            continue
        matched_weight = 0.0
        freq_score = 0.0
        matched_any = False
        for t in terms:
            c = counts.get(t, 0)
            present = c > 0 or (t in normalized)
            if present:
                matched_any = True
                w = weights[t]
                matched_weight += 10.0 * w
                freq_score += min(c or 1, 10) * 0.5 * w
        score = matched_weight + min(freq_score, 25.0)
        if matched_any and wants_spec:
            score += spec_bonus(normalized)
        scored.append(RankedPage(i, text, score))

    chosen_by_num: dict[int, RankedPage] = {}
    used = 0

    def _try_add(rp: RankedPage) -> bool:
        nonlocal used
        if rp.number in chosen_by_num or not rp.text:
            return False
        if len(chosen_by_num) >= limit:
            return False
        if chosen_by_num and used + len(rp.text) > char_budget:
            return False
        chosen_by_num[rp.number] = rp
        used += len(rp.text)
        return True

    positive = sorted((p for p in scored if p.score > 0), key=lambda p: (-p.score, p.number))
    if not positive:
        return []

    # 1) Em manuais extensos, reserva até 2 páginas de Índice (Table of Contents) para visão estrutural.
    if total_pages > limit:
        toc_added = 0
        for idx_zero, normalized in enumerate(normalized_pages[:15]):
            if toc_added >= 2:
                break
            if _is_toc_page(normalized, idx_zero + 1):
                rp = scored[idx_zero]
                if rp.text:
                    toc_rp = rp if rp.score > 0 else RankedPage(rp.number, rp.text, 0.1)
                    if _try_add(toc_rp):
                        toc_added += 1

    # 2) Seleciona primeiro as páginas mais relevantes. Em manuais extensos, expande
    # também a página seguinte (p+1) dos 3 melhores trechos para não cortar procedimentos ao meio.
    top_for_neighbors = set(p.number for p in positive[:3]) if total_pages > limit else set()
    for page in positive:
        _try_add(page)
        if page.number in top_for_neighbors and page.number < total_pages:
            nxt = scored[page.number]  # índice 0-based == page.number
            if nxt.text:
                nxt_rp = nxt if nxt.score > 0 else RankedPage(nxt.number, nxt.text, round(page.score * 0.15, 2))
                _try_add(nxt_rp)
        if len(chosen_by_num) >= limit:
            break

    return sorted(chosen_by_num.values(), key=lambda p: p.number)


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
    """Pergunta atual + última fala do operador quando a pergunta atual for curta/elíptica."""
    previous = [str(t["content"])[:HISTORY_CHARS] for t in _recent_turns(history) if t.get("role") == "user"]
    if previous and len(query_terms(user_query)) <= 2:
        return f"{previous[-1]} {user_query}"
    return user_query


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
    positions = [normalized.find(t) for t in terms if normalized.find(t) >= 0]
    if positions:
        raw_pos = min(positions)
        if len(normalized) != len(flat) and len(normalized) > 0:
            raw_pos = int(raw_pos * len(flat) / len(normalized))
        start = max(raw_pos - width // 4, 0)
    else:
        start = 0
    snippet = flat[start : start + width].strip()
    return ("..." if start else "") + snippet + ("..." if start + width < len(flat) else "")
