"""Serviço de autenticação persistido na tabela `users`.

Senhas nunca são guardadas em texto puro: PBKDF2-HMAC-SHA256 com salt
individual por usuário e comparação em tempo constante. As contas-semente
vêm de variáveis de ambiente/Secrets (`config.settings.ADMIN_SEED_ACCOUNTS`)
e são sincronizadas de forma idempotente (cria contas faltantes sem nunca
sobrescrever cadastros existentes).
"""

from __future__ import annotations

import hashlib
import hmac
import secrets as pysecrets
import unicodedata
from typing import Optional

from config.settings import ADMIN_SEED_ACCOUNTS
from database.connection import session_scope
from database.models import USER_ROLES
from database.repositories import AuditRepository, UserRepository

_PBKDF2_ITERATIONS = 200_000
MIN_PASSWORD_LENGTH = 6


def _hash_password(password: str, salt: bytes) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, _PBKDF2_ITERATIONS).hex()


def _normalize_username(username: str) -> str:
    """Normaliza para comparação: colapsa espaços, minúsculo e sem
    acentos/diacríticos (ex.: "Nícolas" e "Nicolas" são o mesmo usuário)."""
    collapsed = " ".join(str(username).strip().lower().split())
    decomposed = unicodedata.normalize("NFKD", collapsed)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _new_credentials(password: str) -> tuple[str, str]:
    salt = pysecrets.token_bytes(16)
    return salt.hex(), _hash_password(password, salt)


def _verify(password: str, salt_hex: str, password_hash: str) -> bool:
    return hmac.compare_digest(_hash_password(password, bytes.fromhex(salt_hex)), password_hash)


def ensure_bootstrap_admins() -> None:
    """Garante que todas as contas-semente configuradas no ambiente existam no banco.
    Nunca sobrescreve um cadastro existente (preserva trocas de senha e perfis)."""
    if not ADMIN_SEED_ACCOUNTS:
        return
    with session_scope() as session:
        users = UserRepository(session)
        created: list[str] = []
        for account in ADMIN_SEED_ACCOUNTS:
            raw_name = str(account.get("name") or "").strip()
            raw_password = str(account.get("password") or "")
            if not (raw_name and raw_password):
                continue
            normalized = _normalize_username(raw_name)
            if not normalized or users.get_by_normalized(normalized) is not None:
                continue
            salt, password_hash = _new_credentials(raw_password)
            users.add(raw_name, normalized, "admin", salt, password_hash)
            created.append(raw_name)
        if created:
            AuditRepository(session).log(
                "system",
                "BOOTSTRAP_ADMINS",
                f"Contas-semente criadas a partir do ambiente: {', '.join(created)}.",
            )


def create_user(username: str, password: str, role: str = "operator", created_by: Optional[str] = None) -> dict:
    """Cadastra um novo usuário. Levanta ValueError em dados inválidos/duplicados."""
    if role not in USER_ROLES:
        raise ValueError(f"Perfil inválido: {role}. Use um de {USER_ROLES}.")
    clean_name = " ".join(username.strip().split())
    if not clean_name:
        raise ValueError("Nome de usuário obrigatório.")
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"A senha deve ter ao menos {MIN_PASSWORD_LENGTH} caracteres.")

    normalized = _normalize_username(clean_name)
    with session_scope() as session:
        users = UserRepository(session)
        if users.get_by_normalized(normalized) is not None:
            raise ValueError("Já existe um usuário com este nome.")
        salt, password_hash = _new_credentials(password)
        user = users.add(clean_name, normalized, role, salt, password_hash)
        AuditRepository(session).log(created_by, "CREATE_USER", f"{user.username} ({role})")
        return {"username": user.username, "role": user.role}


def authenticate(username: str, password: str) -> Optional[dict]:
    """Verifica usuário e senha. Retorna {"username", "role"} se válido."""
    if not username or not username.strip() or not password:
        return None

    ensure_bootstrap_admins()
    with session_scope() as session:
        user = UserRepository(session).get_by_normalized(_normalize_username(username))
        audit = AuditRepository(session)
        if user is None or not _verify(password, user.salt, user.password_hash):
            audit.log(username.strip()[:80], "LOGIN_FAILED")
            return None
        audit.log(user.username, "LOGIN_SUCCESS")
        return {"username": user.username, "role": user.role}


def change_password(username: str, current_password: str, new_password: str) -> bool:
    """Troca a senha do próprio usuário, validando a senha atual primeiro."""
    if not username or not username.strip() or len(new_password) < MIN_PASSWORD_LENGTH:
        return False
    ensure_bootstrap_admins()
    with session_scope() as session:
        user = UserRepository(session).get_by_normalized(_normalize_username(username))
        if user is None or not _verify(current_password, user.salt, user.password_hash):
            return False
        user.salt, user.password_hash = _new_credentials(new_password)
        AuditRepository(session).log(user.username, "CHANGE_PASSWORD")
        return True
