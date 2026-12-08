"""Catálogo de manuais técnicos e roteamento automático pergunta → PDF(s).

O catálogo vive na tabela `technical_manuals`. PDFs colocados na pasta local
`manuals/` são registrados automaticamente (`sync_manuals_from_disk`); PDFs
enviados pela interface têm os bytes guardados no banco (`pdf_bytes`), o que
os mantém disponíveis no Streamlit Cloud, cujo disco é efêmero.

O roteamento é determinístico: a pergunta do operador é normalizada (sem
acentos, minúscula) e comparada a nome do equipamento, fabricante, modelo,
aliases e palavras-chave da categoria da estação. Sem correspondência, a
lista volta vazia e a interface pede ao usuário que escolha no catálogo —
nenhum PDF errado é enviado ao LLM e nenhum token é desperdiçado.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from config.settings import MANUALS_DIR
from database.connection import session_scope
from database.models import STATION_CATEGORIES, TechnicalManual
from database.repositories import AuditRepository, ManualRepository

MAX_PDF_BYTES = 50 * 1024 * 1024
_PDF_MAGIC = b"%PDF"

CATEGORY_KEYWORDS: dict[str, tuple[str, ...]] = {
    "SPI": (
        "spi", "3d spi", "spi 3d", "solder paste inspection", "solder paste",
        "inspecao de pasta", "inspecao de pasta de solda", "inspecao de solda em pasta",
    ),
    "AOI": (
        "aoi", "3d aoi", "aoi 3d", "inspecao optica", "inspecao otica",
        "inspecao optica automatizada", "inspecao otica automatizada",
        "automated optical inspection",
    ),
    "STENCIL_PRINTER": (
        "stencil", "estencil", "impressora de pasta", "screen printer", "printer",
        "serigrafia", "rodo", "squeegee",
    ),
    "PICK_AND_PLACE": (
        "pick and place", "pick place", "posicionadora", "insersora", "chip shooter",
        "nozzle", "bico", "feeder", "alimentador",
    ),
    "REFLOW": ("forno", "reflow", "refusao", "refluxo", "perfil termico"),
    "GERAL": (),
}

KNOWN_MANUFACTURERS: dict[str, str] = {
    "saki": "SAKI",
    "koh young": "Koh Young",
    "kohyoung": "Koh Young",
    "universal robots": "Universal Robots",
    "yamaha": "Yamaha",
    "fuji": "FUJI",
    "panasonic": "Panasonic",
    "juki": "JUKI",
    "siplace": "ASM SIPLACE",
    "asm": "ASM",
    "dek": "DEK",
    "mpm": "MPM",
    "ekra": "EKRA",
    "heller": "Heller",
    "rehm": "Rehm",
    "ersa": "ERSA",
    "btu": "BTU",
    "vitronics": "Vitronics Soltec",
    "omron": "Omron",
    "mirtec": "MIRTEC",
    "cyberoptics": "CyberOptics",
    "parmi": "PARMI",
}

# Pistas de modelo/código de manual que identificam o fabricante quando o nome
# da marca não aparece explicitamente no nome do arquivo ou no cadastro.
_MODEL_MANUFACTURER_HINTS: dict[str, str] = {
    "3si": "SAKI",
    "3si ld2": "SAKI",
    "bf 3si": "SAKI",
    "sj00dcm06": "SAKI",
    "ksmart": "Koh Young",
    "ksmart2": "Koh Young",
    "zenith": "Koh Young",
    "ky8030": "Koh Young",
    "ky 8030": "Koh Young",
    "polyscope": "Universal Robots",
    "ur20": "Universal Robots",
    "ur16": "Universal Robots",
    "ur10": "Universal Robots",
    "ur5": "Universal Robots",
    "ur3": "Universal Robots",
}

_GENERIC_FILENAME_TOKENS = frozenset(
    {
        "manual", "manuais", "guide", "guia", "user", "users", "operation", "operating",
        "programming", "program", "programa", "mail", "pdf", "doc", "rev", "ver",
        "version", "edition", "copy", "final", "data", "system", "software", "error",
        "errors", "code", "codes", "maintenance", "manutencao", "service", "instruction",
        "instructions", "reference", "book", "part", "volume", "vol", "eng", "por",
    }
)


# --------------------------------------------------------------------------- #
# Normalização e descritores
# --------------------------------------------------------------------------- #
def normalize_text(text: Optional[str]) -> str:
    """Minúsculo, sem acentos, separadores (-_./&) viram espaço único."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    plain = "".join(ch for ch in decomposed if not unicodedata.combining(ch)).lower()
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


def _split_aliases(aliases: Any) -> tuple[str, ...]:
    if not aliases:
        return ()
    items: Iterable[str] = aliases.split(",") if isinstance(aliases, str) else aliases
    return tuple(a.strip() for a in items if a and a.strip())


@dataclass(frozen=True)
class ManualDescriptor:
    """Visão do catálogo desacoplada da sessão do banco (sem os bytes do PDF)."""

    id: Optional[int]
    filename: str
    equipment_name: str
    station_category: str
    manufacturer: Optional[str] = None
    model: Optional[str] = None
    aliases: tuple[str, ...] = ()
    storage_path: Optional[str] = None

    @classmethod
    def from_model(cls, manual: TechnicalManual) -> "ManualDescriptor":
        return cls(
            id=manual.id,
            filename=manual.filename,
            equipment_name=manual.equipment_name,
            station_category=manual.station_category,
            manufacturer=manual.manufacturer,
            model=manual.model,
            aliases=_split_aliases(manual.aliases),
            storage_path=manual.storage_path,
        )

    @property
    def label(self) -> str:
        parts = [self.equipment_name]
        if self.model and normalize_text(self.model) not in normalize_text(self.equipment_name):
            parts.append(self.model)
        return f"{' '.join(parts)} [{self.station_category}] — {self.filename}"


# --------------------------------------------------------------------------- #
# Roteamento
# --------------------------------------------------------------------------- #
def _contains_term(normalized_query: str, query_tokens: set[str], term: str) -> bool:
    normalized_term = normalize_text(term)
    if len(normalized_term) < 2:
        return False
    if f" {normalized_term} " in f" {normalized_query} ":
        return True
    # "3Si-LD2" <-> "3sild2", "Koh Young" <-> "kohyoung" (nos dois sentidos)
    compact_term = normalized_term.replace(" ", "")
    if " " in normalized_term and compact_term in query_tokens:
        return True
    if len(compact_term) >= 5 and compact_term in normalized_query.replace(" ", ""):
        return True
    return False


def _extract_embedded_identifiers(text: Optional[str]) -> list[str]:
    """Extrai fabricantes e códigos de modelo contidos no nome/arquivo do manual
    (ex.: "SAKI 3Si-LD2" -> ["saki", "3si", "ld2"]; "Koh Young KSmart2" -> ["koh young", "ksmart2"])."""
    normalized = normalize_text(text)
    if not normalized:
        return []
    tokens = set(normalized.split())
    found: list[str] = []

    for key, label in KNOWN_MANUFACTURERS.items():
        if _contains_term(normalized, tokens, key):
            found.append(key)
            found.append(label)

    for hint, label in _MODEL_MANUFACTURER_HINTS.items():
        if _contains_term(normalized, tokens, hint):
            found.append(hint)
            found.append(label)

    # Códigos alfanuméricos de modelo (contêm letra e dígito, ex.: 3si, ld2, ksmart2, ur20),
    # ignorando dimensões/versões genéricas como "3d", "2d", "v1", "04e".
    for token in normalized.split():
        if len(token) >= 3 and re.search(r"[a-z]", token) and re.search(r"[0-9]", token):
            if token not in {"2d", "3d"} and not re.fullmatch(r"v\d+", token):
                found.append(token)

    return list(dict.fromkeys(found))


def _specific_terms(manual: Any) -> list[str]:
    equipment_name = getattr(manual, "equipment_name", None)
    manufacturer = getattr(manual, "manufacturer", None)
    model = getattr(manual, "model", None)
    filename = getattr(manual, "filename", None)
    raw_aliases = _split_aliases(getattr(manual, "aliases", None))
    # Ignora aliases genéricos que tenham sido salvos automaticamente no passado (ex.: "manual").
    clean_aliases = [a for a in raw_aliases if normalize_text(a) not in _GENERIC_FILENAME_TOKENS]

    terms: list[str] = [t for t in (equipment_name, manufacturer, model, *clean_aliases) if t]
    for source_text in (equipment_name, model, filename):
        terms.extend(_extract_embedded_identifiers(source_text))

    # Se o fabricante está cadastrado (ou inferido), inclui também pistas de modelo da mesma marca
    # somente se aparecerem no próprio manual; nunca associa modelos de outra máquina.
    return list(dict.fromkeys(terms))


def _category_terms(category: str) -> list[str]:
    return [*CATEGORY_KEYWORDS.get(category, ()), *([category.replace("_", " ")] if category != "GERAL" else [])]


def detect_target_manuals(user_query: str, manuals: list) -> tuple[list, str]:
    """Seleciona os manuais citados na pergunta do operador.

    Precedência: se um manual de uma categoria é citado por identificador
    específico (nome, fabricante, modelo ou alias), outros manuais da mesma
    categoria que só casaram pela palavra-chave genérica da estação são
    descartados (ex.: "AOI Koh Young" não envia o manual da AOI Omron).
    Retorna (manuais_selecionados, motivo). Lista vazia => pedir seleção manual.
    """
    query = normalize_text(user_query)
    if not query:
        return [], "Pergunta vazia: selecione o equipamento no catálogo."
    tokens = set(query.split())

    specific: dict[int, list[str]] = {}
    generic: dict[int, list[str]] = {}
    for index, manual in enumerate(manuals):
        hits = [t for t in _specific_terms(manual) if _contains_term(query, tokens, t)]
        if hits:
            specific[index] = hits
            continue
        category = str(getattr(manual, "station_category", "GERAL"))
        cat_hits = [t for t in _category_terms(category) if _contains_term(query, tokens, t)]
        if cat_hits:
            generic[index] = cat_hits

    categories_named = {str(getattr(manuals[i], "station_category", "")) for i in specific}
    selected_idx = sorted(
        [*specific, *(i for i in generic if str(getattr(manuals[i], "station_category", "")) not in categories_named)]
    )
    if not selected_idx:
        return [], (
            "Nenhum equipamento do catálogo foi identificado na pergunta. "
            "Selecione o(s) equipamento(s) manualmente para consultar o manual correto."
        )

    reasons = []
    for i in selected_idx:
        manual = manuals[i]
        hits = specific.get(i) or generic.get(i, [])
        kind = "identificação direta" if i in specific else "categoria da estação"
        quoted = ", ".join(f"'{h}'" for h in dict.fromkeys(hits))
        reasons.append(f"{getattr(manual, 'equipment_name', '?')} ({getattr(manual, 'filename', '?')}) — {kind}: {quoted}")
    return [manuals[i] for i in selected_idx], "Roteamento automático → " + "; ".join(reasons)


def resolve_target_manuals(
    user_query: str, manuals: list, active_filenames: Sequence[str] = ()
) -> tuple[list, str, bool]:
    """Roteamento com memória de conversa.

    Se a pergunta cita um equipamento, vale a detecção direta. Caso contrário,
    herda o(s) manual(is) ativo(s) da conversa (`active_filenames`). Só devolve
    lista vazia quando não há máquina detectada nem equipamento ativo.
    Retorna (manuais, motivo, herdado).
    """
    selected, reason = detect_target_manuals(user_query, manuals)
    if selected:
        return selected, reason, False
    active = set(active_filenames)
    inherited = [m for m in manuals if getattr(m, "filename", None) in active]
    if inherited:
        names = ", ".join(str(getattr(m, "equipment_name", "?")) for m in inherited)
        return inherited, f"Equipamento da conversa mantido → {names}", True
    return [], reason, False


# --------------------------------------------------------------------------- #
# Catálogo (banco + disco)
# --------------------------------------------------------------------------- #
def _safe_filename(filename: str) -> str:
    name = Path(filename).name
    stem, suffix = Path(name).stem, Path(name).suffix.lower()
    stem = re.sub(r"[^A-Za-z0-9._ -]+", "_", stem).strip(" .") or "manual"
    if suffix != ".pdf":
        raise ValueError("Apenas arquivos .pdf são aceitos no catálogo de manuais.")
    return f"{stem[:200]}.pdf"


def infer_metadata_from_filename(filename: str) -> dict[str, Any]:
    """Heurística para cadastrar PDFs soltos em `manuals/` sem intervenção."""
    stem = Path(filename).stem
    text = normalize_text(stem)
    tokens = set(text.split())

    category = "GERAL"
    for candidate, keywords in CATEGORY_KEYWORDS.items():
        if any(_contains_term(text, tokens, k) for k in keywords):
            category = candidate
            break

    manufacturer = next(
        (label for key, label in KNOWN_MANUFACTURERS.items() if _contains_term(text, tokens, key)), None
    )
    if manufacturer is None:
        manufacturer = next(
            (label for key, label in _MODEL_MANUFACTURER_HINTS.items() if _contains_term(text, tokens, key)), None
        )

    aliases_set = {
        t for t in tokens
        if len(t) >= 3 and not t.isdigit() and t not in _GENERIC_FILENAME_TOKENS
    }
    if manufacturer:
        aliases_set.add(normalize_text(manufacturer))
    return {
        "equipment_name": re.sub(r"[_\-]+", " ", stem).strip() or stem,
        "station_category": category,
        "manufacturer": manufacturer,
        "model": None,
        "aliases": ",".join(sorted(aliases_set)),
    }


def list_manuals() -> list[ManualDescriptor]:
    with session_scope() as session:
        return [ManualDescriptor.from_model(m) for m in ManualRepository(session).list_all()]


def sync_manuals_from_disk(
    manuals_dir: Path = MANUALS_DIR, uploaded_by: str = "system", store_bytes: bool = False
) -> list[str]:
    """Registra no catálogo os PDFs de `manuals_dir` ainda não cadastrados.
    Retorna os nomes recém-registrados. Nunca sobrescreve metadados existentes."""
    if not manuals_dir.exists():
        return []
    registered: list[str] = []
    with session_scope() as session:
        repo = ManualRepository(session)
        for pdf_path in sorted(manuals_dir.glob("*.pdf")):
            existing = repo.get_by_filename(pdf_path.name)
            if existing is not None:
                if not existing.storage_path:
                    existing.storage_path = str(pdf_path)
                continue
            fields = infer_metadata_from_filename(pdf_path.name)
            repo.upsert(
                pdf_path.name,
                storage_path=str(pdf_path),
                pdf_bytes=pdf_path.read_bytes() if store_bytes else None,
                uploaded_by=uploaded_by,
                **fields,
            )
            registered.append(pdf_path.name)
        if registered:
            AuditRepository(session).log(uploaded_by, "SYNC_MANUALS", ", ".join(registered))
    return registered


def register_manual(
    filename: str,
    pdf_bytes: bytes,
    equipment_name: str,
    station_category: str,
    uploaded_by: str,
    manufacturer: Optional[str] = None,
    model: Optional[str] = None,
    aliases: Optional[Sequence[str] | str] = None,
    save_to_disk: bool = False,
    manuals_dir: Path = MANUALS_DIR,
) -> ManualDescriptor:
    """Cadastra/atualiza um manual com os bytes persistidos no banco."""
    if station_category not in STATION_CATEGORIES:
        raise ValueError(f"Categoria inválida: {station_category}. Use uma de {STATION_CATEGORIES}.")
    if not equipment_name.strip():
        raise ValueError("Nome do equipamento obrigatório.")
    if not pdf_bytes.startswith(_PDF_MAGIC):
        raise ValueError("O arquivo enviado não é um PDF válido.")
    if len(pdf_bytes) > MAX_PDF_BYTES:
        raise ValueError(f"PDF excede o limite de {MAX_PDF_BYTES // (1024 * 1024)} MB.")

    safe_name = _safe_filename(filename)
    storage_path: Optional[str] = None
    if save_to_disk:
        manuals_dir.mkdir(parents=True, exist_ok=True)
        target = manuals_dir / safe_name
        target.write_bytes(pdf_bytes)
        storage_path = str(target)

    alias_text = ",".join(_split_aliases(aliases)) if aliases else None
    with session_scope() as session:
        manual = ManualRepository(session).upsert(
            safe_name,
            equipment_name=equipment_name.strip(),
            station_category=station_category,
            manufacturer=(manufacturer or "").strip() or None,
            model=(model or "").strip() or None,
            aliases=alias_text,
            storage_path=storage_path,
            pdf_bytes=pdf_bytes,
            uploaded_by=uploaded_by,
        )
        AuditRepository(session).log(uploaded_by, "REGISTER_MANUAL", f"{safe_name} [{station_category}]")
        return ManualDescriptor.from_model(manual)


def _is_within(path: Path, directory: Path) -> bool:
    try:
        path.resolve().relative_to(directory.resolve())
        return True
    except ValueError:
        return False


def load_manual_bytes(manual: ManualDescriptor | int, manuals_dir: Path = MANUALS_DIR) -> bytes:
    """Bytes do PDF: primeiro do banco; senão do disco (restrito a `manuals_dir`)."""
    manual_id = manual if isinstance(manual, int) else manual.id
    with session_scope() as session:
        repo = ManualRepository(session)
        record = repo.get(manual_id) if manual_id is not None else None
        if record is None:
            raise LookupError("Manual não encontrado no catálogo.")
        data = repo.get_pdf_bytes(record.id)
        if data:
            return bytes(data)
        storage_path = record.storage_path

    if storage_path:
        path = Path(storage_path)
        if not path.is_absolute():
            path = manuals_dir / path
        if _is_within(path, manuals_dir) and path.is_file():
            return path.read_bytes()
    raise FileNotFoundError("PDF do manual indisponível no banco e no disco.")


def delete_manual(manual_id: int, username: str) -> bool:
    with session_scope() as session:
        deleted = ManualRepository(session).delete(manual_id)
        if deleted:
            AuditRepository(session).log(username, "DELETE_MANUAL", f"manual_id={manual_id}")
        return deleted
