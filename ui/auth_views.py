"""Autenticação: tela de login e bloco de conta na sidebar."""

from __future__ import annotations

import html

import streamlit as st

from services.auth_service import MIN_PASSWORD_LENGTH, authenticate, change_password
from ui.theme import render_html

VISITOR_USER = {"username": "Visitante", "role": "visitor"}
ROLE_LABELS = {"admin": "Administrador", "operator": "Operador", "visitor": "Visitante (leitura)"}


def current_user() -> dict:
    return st.session_state.get("auth") or dict(VISITOR_USER)


def _sign_in(user: dict) -> None:
    st.session_state["auth"] = user
    st.session_state["module"] = "painel"


def render_login_view() -> None:
    """Card de login centralizado (proporção equilibrada em qualquer largura)."""
    _, center, _ = st.columns([1, 1.15, 1])
    with center:
        st.write("")
        with st.container(key="card_login"):
            render_html(
                '<div class="smt-login-sub">RCA Platform</div>'
                '<div class="smt-login-brand">SMT Analytics</div>'
                '<div class="smt-login-text">Diagnóstico de causa raiz SPI x AOI e '
                "assistência técnica de processo.</div>"
            )
            with st.form("login_form", border=False):
                username = st.text_input("Usuário", autocomplete="username")
                password = st.text_input("Senha", type="password", autocomplete="current-password")
                submitted = st.form_submit_button(
                    "Entrar", type="primary", icon=":material/login:", width="stretch"
                )
            if submitted:
                try:
                    user = authenticate(username, password)
                except Exception as exc:
                    st.error(f"Falha ao consultar o banco de usuários: {exc}", icon=":material/error:")
                    user = None
                else:
                    if user:
                        _sign_in(user)
                        st.rerun()
                    st.error("Usuário ou senha inválidos.", icon=":material/warning:")

            if st.button("Acessar como Visitante (somente leitura)", type="tertiary",
                         icon=":material/visibility:", width="stretch", key="visitor_login"):
                _sign_in(dict(VISITOR_USER))
                st.rerun()


def render_account_block() -> None:
    """Usuário/perfil logado (dentro da sidebar)."""
    auth = current_user()
    role_label = ROLE_LABELS.get(auth["role"], auth["role"])
    render_html(
        '<div class="smt-side-label">Sessão</div>'
        f'<div class="smt-side-user">{html.escape(str(auth["username"]))}</div>'
        f'<div class="smt-side-row"><span>{html.escape(role_label)}</span></div>'
    )


def render_account_actions() -> None:
    """Troca de senha (administrador) e saída (dentro da sidebar)."""
    auth = current_user()
    if auth["role"] == "admin":
        with st.expander("Alterar senha", icon=":material/key:"):
            with st.form("change_password_form", border=False, clear_on_submit=True):
                current = st.text_input("Senha atual", type="password")
                new = st.text_input("Nova senha", type="password")
                confirm = st.text_input("Confirmar nova senha", type="password")
                submitted = st.form_submit_button("Atualizar senha", width="stretch")
            if submitted:
                if not current or not new:
                    st.warning("Preencha todos os campos.", icon=":material/warning:")
                elif new != confirm:
                    st.error("As senhas novas não coincidem.", icon=":material/warning:")
                elif len(new) < MIN_PASSWORD_LENGTH:
                    st.error(f"A nova senha deve ter ao menos {MIN_PASSWORD_LENGTH} caracteres.",
                             icon=":material/warning:")
                elif change_password(auth["username"], current, new):
                    st.success("Senha atualizada.", icon=":material/check_circle:")
                else:
                    st.error("Senha atual incorreta.", icon=":material/warning:")

    if st.button("Sair", icon=":material/logout:", width="stretch", key="logout"):
        for key in ("auth", "module", "batch_preview", "assistant_answer"):
            st.session_state.pop(key, None)
        st.rerun()
