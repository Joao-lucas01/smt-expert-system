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


# Arte estática (definida pelo app): PCB com trilhas, pads SMD e mira de inspeção óptica.
_LOGIN_ART_SVG = """
<svg class="smt-login-art" viewBox="0 0 360 200" width="100%" xmlns="http://www.w3.org/2000/svg"
     role="img" aria-label="Placa de circuito impresso com mira de inspeção óptica">
  <rect x="6" y="6" width="348" height="188" rx="10" fill="#0B1220" stroke="#1F3B3A" stroke-width="1.5"/>
  <g fill="none" stroke="#14B8A6" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round" opacity="0.9">
    <path d="M30 40 H110 L130 60 H210"/>
    <path d="M30 70 H80 L100 90 H170 L190 110 H260"/>
    <path d="M30 150 H120 L140 130 H230 L250 150 H330"/>
    <path d="M210 60 V30 H330"/>
    <path d="M260 110 V80 H330"/>
    <path d="M60 170 H200 L220 185"/>
  </g>
  <g fill="none" stroke="#0F766E" stroke-width="1" opacity="0.7">
    <path d="M30 100 H60 L75 115 H120"/><path d="M290 130 V170 H330"/><path d="M150 30 V50"/>
  </g>
  <g fill="#5EEAD4">
    <rect x="104" y="34" width="10" height="12" rx="1.5"/><rect x="204" y="54" width="10" height="12" rx="1.5"/>
    <rect x="74" y="64" width="10" height="12" rx="1.5"/><rect x="254" y="104" width="10" height="12" rx="1.5"/>
    <rect x="114" y="124" width="10" height="12" rx="1.5"/><rect x="244" y="144" width="10" height="12" rx="1.5"/>
    <rect x="324" y="24" width="10" height="12" rx="1.5"/><rect x="324" y="74" width="10" height="12" rx="1.5"/>
    <rect x="24" y="144" width="10" height="12" rx="1.5"/><rect x="194" y="179" width="10" height="12" rx="1.5"/>
  </g>
  <g fill="#134E4A" stroke="#14B8A6" stroke-width="1.2">
    <rect x="150" y="76" width="64" height="40" rx="3"/>
  </g>
  <g fill="#5EEAD4">
    <rect x="156" y="70" width="5" height="7"/><rect x="170" y="70" width="5" height="7"/>
    <rect x="184" y="70" width="5" height="7"/><rect x="198" y="70" width="5" height="7"/>
    <rect x="156" y="115" width="5" height="7"/><rect x="170" y="115" width="5" height="7"/>
    <rect x="184" y="115" width="5" height="7"/><rect x="198" y="115" width="5" height="7"/>
  </g>
  <g fill="none" stroke="#F9FAFB" stroke-width="1.6" opacity="0.95">
    <circle cx="182" cy="96" r="34"/><circle cx="182" cy="96" r="4"/>
    <path d="M182 52 V68 M182 124 V140 M138 96 H154 M210 96 H226" stroke-linecap="round"/>
  </g>
</svg>
"""

def _compact(fragment: str) -> str:
    """Remove quebras/indentação para o Markdown não tratar o SVG como bloco de código."""
    return " ".join(fragment.split())


_LOGIN_POINTS = (
    "Correlação SPI x AOI por componente e pad",
    "Histórico analítico persistido em PostgreSQL",
    "Assistência técnica ancorada em manuais",
)


def render_login_view() -> None:
    """Login split-screen centralizado: painel industrial escuro + card de autenticação."""
    with st.container(key="login_shell"):
        art_col, form_col = st.columns([1.15, 1], gap="small")

        with art_col, st.container(key="login_art"):
            points = "".join(f"<li>{html.escape(p)}</li>" for p in _LOGIN_POINTS)
            render_html(
                '<div class="smt-login-tag">PLATAFORMA ACR</div>'
                '<div class="smt-login-brand">SMT Analytics</div>'
                f"{_compact(_LOGIN_ART_SVG)}"
                f'<ul class="smt-login-points">{points}</ul>'
            )

        with form_col, st.container(key="login_form"):
            render_html(
                '<div class="smt-login-title">Acesso à Plataforma</div>'
                '<div class="smt-login-text">Entre com suas credenciais para consultar o diagnóstico '
                "de causa raiz e a base técnica.</div>"
            )
            with st.form("login_form_fields", border=False):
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
        for key in ("auth", "module", "batch_preview", "assist_messages", "assist_active",
                    "assist_pending", "assist_need_pick"):
            st.session_state.pop(key, None)
        st.rerun()
