import pytest
from sqlalchemy import select

from database.connection import session_scope
from database.models import AuditLog, User
from services import auth_service


@pytest.fixture(autouse=True)
def seed_accounts(monkeypatch):
    """Contas-semente controladas, independentes de variáveis de ambiente reais."""
    monkeypatch.setattr(
        auth_service,
        "ADMIN_SEED_ACCOUNTS",
        [
            {"name": "Admin Um", "password": "senha-um-123"},
            {"name": "Admin Dois", "password": "senha-dois-456"},
        ],
    )


class TestAuthenticate:
    def test_valid_credentials_return_user(self):
        assert auth_service.authenticate("Admin Um", "senha-um-123") == {"username": "Admin Um", "role": "admin"}

    def test_login_is_case_and_whitespace_insensitive_on_username(self):
        user = auth_service.authenticate("  admin UM  ", "senha-um-123")
        assert user is not None and user["username"] == "Admin Um"

    def test_login_ignores_accents_on_username(self):
        user = auth_service.authenticate("Ádmin Üm", "senha-um-123")
        assert user is not None and user["username"] == "Admin Um"

    def test_wrong_password_returns_none(self):
        assert auth_service.authenticate("Admin Um", "senha-errada") is None

    def test_unknown_username_returns_none(self):
        assert auth_service.authenticate("Ninguem", "qualquer") is None

    def test_empty_credentials_return_none(self):
        assert auth_service.authenticate("", "") is None
        assert auth_service.authenticate("Admin Um", "") is None

    def test_password_is_never_stored_in_plaintext(self):
        auth_service.authenticate("Admin Um", "senha-um-123")
        with session_scope() as session:
            for user in session.scalars(select(User)):
                assert "senha" not in user.password_hash
                assert len(user.salt) == 32 and len(user.password_hash) == 64

    def test_logins_are_audited(self):
        auth_service.authenticate("Admin Um", "senha-um-123")
        auth_service.authenticate("Admin Um", "errada")
        with session_scope() as session:
            actions = [a.action for a in session.scalars(select(AuditLog).order_by(AuditLog.id))]
        assert actions[-2:] == ["LOGIN_SUCCESS", "LOGIN_FAILED"]


class TestEnsureBootstrapAdmins:
    def test_creates_seed_accounts_in_database(self):
        auth_service.ensure_bootstrap_admins()
        with session_scope() as session:
            users = {u.username: u for u in session.scalars(select(User))}
        assert set(users) == {"Admin Um", "Admin Dois"}
        assert users["Admin Um"].username_normalized == "admin um"
        assert all(u.role == "admin" for u in users.values())

    def test_does_not_overwrite_existing_users(self):
        auth_service.ensure_bootstrap_admins()
        auth_service.change_password("Admin Um", "senha-um-123", "nova-senha")
        auth_service.ensure_bootstrap_admins()
        assert auth_service.authenticate("Admin Um", "nova-senha") is not None
        assert auth_service.authenticate("Admin Um", "senha-um-123") is None

    def test_empty_seed_accounts_are_skipped(self, monkeypatch):
        monkeypatch.setattr(auth_service, "ADMIN_SEED_ACCOUNTS", [{"name": "", "password": ""}])
        auth_service.ensure_bootstrap_admins()
        with session_scope() as session:
            assert session.scalars(select(User)).first() is None


class TestChangePassword:
    def test_successful_change_allows_login_with_new_password(self):
        assert auth_service.change_password("Admin Um", "senha-um-123", "outra-senha")
        assert auth_service.authenticate("Admin Um", "outra-senha") is not None
        assert auth_service.authenticate("Admin Um", "senha-um-123") is None

    def test_wrong_current_password_fails_and_keeps_old_password_valid(self):
        assert not auth_service.change_password("Admin Um", "senha-errada", "outra-senha")
        assert auth_service.authenticate("Admin Um", "senha-um-123") is not None

    def test_too_short_new_password_is_rejected(self):
        assert not auth_service.change_password("Admin Um", "senha-um-123", "123")

    def test_unknown_user_fails(self):
        assert not auth_service.change_password("Ninguem", "x", "yyyyyy")


class TestCreateUser:
    def test_operator_can_be_created_and_log_in(self):
        auth_service.create_user("Operador Linha 1", "op-123456", "operator", created_by="Admin Um")
        assert auth_service.authenticate("operador linha 1", "op-123456") == {
            "username": "Operador Linha 1", "role": "operator",
        }

    def test_duplicate_normalized_username_is_rejected(self):
        auth_service.create_user("José", "senha-123")
        with pytest.raises(ValueError, match="Já existe"):
            auth_service.create_user("jose", "senha-456")

    @pytest.mark.parametrize("username, password, role", [
        ("x", "senha-123", "root"),
        ("   ", "senha-123", "operator"),
        ("x", "123", "operator"),
    ])
    def test_invalid_input(self, username, password, role):
        with pytest.raises(ValueError):
            auth_service.create_user(username, password, role)
