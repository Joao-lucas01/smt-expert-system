"""Configuração central da aplicação.

Ordem de resolução de segredos: variável de ambiente (.env local) →
`st.secrets` (Streamlit Community Cloud) → valor padrão. Nenhuma credencial
fica hardcoded no código-fonte.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import load_dotenv

# Localiza o arquivo .env na raiz do projeto com caminho absoluto.
# override=False: variáveis de ambiente reais (CI, contêiner, Streamlit Cloud)
# prevalecem sobre o .env local, que só preenche o que estiver ausente.
BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(dotenv_path=BASE_DIR / ".env", override=False)


def get_secret(name: str, default: str = "") -> str:
    """Lê um segredo do ambiente e, em seguida, de `st.secrets`.

    O acesso a `st.secrets` é protegido: fora do Streamlit (testes, scripts)
    ou sem `secrets.toml`, simplesmente retorna o padrão.
    """
    value = os.getenv(name)
    if value:
        return value
    try:
        import streamlit as st

        secret_value = st.secrets.get(name)  # type: ignore[attr-defined]
        if secret_value:
            return str(secret_value)
    except Exception:
        # Sem Streamlit, sem secrets.toml ou chave ausente: cai no padrão.
        pass
    return default


def normalize_database_url(url: str) -> str:
    """Normaliza URLs Postgres (Heroku/Neon) para o driver psycopg2 do SQLAlchemy."""
    url = url.strip()
    if url.startswith("postgres://"):
        return "postgresql+psycopg2://" + url[len("postgres://"):]
    if url.startswith("postgresql://"):
        return "postgresql+psycopg2://" + url[len("postgresql://"):]
    return url


def _running_under_tests() -> bool:
    return (
        "pytest" in sys.modules
        or bool(os.getenv("PYTEST_CURRENT_TEST"))
        or os.getenv("SMT_ALLOW_SQLITE_FALLBACK") == "1"
    )


SQLITE_TEST_URL: str = "sqlite:///:memory:"


def resolve_database_url() -> str:
    """URL efetiva do banco. Vazia significa "não configurado" em produção;
    sob testes, cai de forma controlada para SQLite em memória."""
    raw = get_secret("DATABASE_URL")
    if raw:
        return normalize_database_url(raw)
    if _running_under_tests():
        return SQLITE_TEST_URL
    return ""


DATABASE_URL: str = resolve_database_url()

# Limites operacionais padrão de processo SMT. Os valores efetivos ficam na
# tabela `process_parameters` e podem ser ajustados pelo administrador.
MIN_SOLDER_VOLUME_PERCENT: float = 50.0   # Abaixo disso: subdeposição severa (Stencil Printer)
MAX_SOLDER_VOLUME_PERCENT: float = 150.0  # Acima disso: sobredeposição severa (Risco de curto)
MAX_OFFSET_UM: float = 100.0              # Deslocamento máximo tolerado (µm)
MIN_HEIGHT_UM: float = 80.0               # Altura mínima de depósito de pasta (µm)
DEFAULT_PARAM_KEY: str = "default"

# Configurações do modelo de linguagem (Gemini)
DEFAULT_GEMINI_MODEL: str = os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite")


def build_model_cascade(primary: str, fallbacks_raw: str) -> tuple[str, ...]:
    """Modelo principal seguido dos fallbacks, sem duplicatas e preservando a ordem."""
    cascade: list[str] = []
    for name in (primary, *fallbacks_raw.split(",")):
        name = name.strip()
        if name and name not in cascade:
            cascade.append(name)
    return tuple(cascade)


GEMINI_FALLBACK_MODELS: tuple[str, ...] = build_model_cascade(
    DEFAULT_GEMINI_MODEL,
    os.getenv("GEMINI_FALLBACK_MODELS", "gemini-3.8-flash,gemini-4-hydrogen"),
)
GEMINI_TEMPERATURE: float = 0.1
# Teto rígido por requisição (o SDK google-genai recebe milissegundos em HttpOptions.timeout).
GEMINI_REQUEST_TIMEOUT_SECONDS: int = 20
GEMINI_API_KEY: str = get_secret("GEMINI_API_KEY")

# Catálogo local de manuais técnicos (sincronizado com `technical_manuals`)
MANUALS_DIR: Path = BASE_DIR / "manuals"
MANUALS_DIR.mkdir(parents=True, exist_ok=True)

# Contas de administrador-semente (usadas apenas para criar o cadastro de
# usuários na primeira execução, caso a tabela `users` esteja vazia).
ADMIN_SEED_ACCOUNTS: list[dict[str, str]] = [
    {"name": get_secret("ADMIN_1_NAME"), "password": get_secret("ADMIN_1_PASSWORD")},
    {"name": get_secret("ADMIN_2_NAME"), "password": get_secret("ADMIN_2_PASSWORD")},
    {"name": get_secret("ADMIN_3_NAME"), "password": get_secret("ADMIN_3_PASSWORD")},
]

# Contratos de colunas obrigatórias (após mapeamento de sinônimos)
REQUIRED_SPI_COLUMNS: set[str] = {"Panel_Barcode", "RefDes", "Volume_Percent"}
REQUIRED_AOI_COLUMNS: set[str] = {"Panel_Barcode", "RefDes", "Defect_Type"}
