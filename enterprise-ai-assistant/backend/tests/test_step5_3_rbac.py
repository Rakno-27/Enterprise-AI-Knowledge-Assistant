import os
import sys
import tempfile
import pytest
from unittest.mock import MagicMock
from fastapi import HTTPException
from sqlalchemy import create_engine, text
from alembic.config import Config
from alembic import command
from alembic.runtime.migration import MigrationContext

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.models.user import UserRole
from app.core.auth import (
    ROLE_PERMISSIONS_MAP,
    UserClaims,
    RequireRole,
    RequirePermission,
    get_permissions_for_roles,
    get_current_user
)
from app.core.database import set_tenant_context


# ---------------------------------------------------------------------------
# 1. Layer 1: API Gateway Header Resolution Tests
# ---------------------------------------------------------------------------

@pytest.mark.asyncio
async def test_layer1_gateway_header_ingestion():
    """Verify that claims forwarded by Kong API Gateway are parsed into UserClaims."""
    claims = await get_current_user(
        token=None,
        x_user_sub="auth0|user_kong_123",
        x_user_role="knowledge_manager",
        x_user_client_id="client_acme_corp",
        x_user_permissions="upload:docs,delete:docs,tag:docs,manage:glossary"
    )

    assert claims.sub == "auth0|user_kong_123"
    assert claims.client_id == "client_acme_corp"
    assert "knowledge_manager" in claims.roles
    assert "upload:docs" in claims.permissions
    assert "manage:glossary" in claims.permissions


# ---------------------------------------------------------------------------
# 2. Layer 2: Application RBAC & Permission Mapping Tests
# ---------------------------------------------------------------------------

def test_layer2_seven_canonical_roles_permissions_mapping():
    """Verify that all 7 enterprise roles from Architecture §5.1 have correct permissions."""
    # 1. Super Admin has wildcard full access
    assert "*" in ROLE_PERMISSIONS_MAP[UserRole.SUPER_ADMIN.value]

    # 2. Client Admin permissions
    client_admin_perms = set(ROLE_PERMISSIONS_MAP[UserRole.CLIENT_ADMIN.value])
    assert {"manage:users", "upload:docs", "delete:docs", "view:analytics"}.issubset(client_admin_perms)

    # 3. Knowledge Manager permissions
    km_perms = set(ROLE_PERMISSIONS_MAP[UserRole.KNOWLEDGE_MANAGER.value])
    assert {"upload:docs", "delete:docs", "tag:docs", "manage:glossary"}.issubset(km_perms)

    # 4. Power User permissions
    power_perms = set(ROLE_PERMISSIONS_MAP[UserRole.POWER_USER.value])
    assert {"search:docs", "export:docs", "view:sources"}.issubset(power_perms)

    # 5. Standard User permissions
    standard_perms = set(ROLE_PERMISSIONS_MAP[UserRole.STANDARD_USER.value])
    assert "search:docs" in standard_perms
    assert "upload:docs" not in standard_perms

    # 6. Read Only permissions
    ro_perms = set(ROLE_PERMISSIONS_MAP[UserRole.READ_ONLY.value])
    assert "view:search" in ro_perms
    assert "upload:docs" not in ro_perms

    # 7. New Joiner permissions
    nj_perms = set(ROLE_PERMISSIONS_MAP[UserRole.NEW_JOINER.value])
    assert "guided:onboarding" in nj_perms


def test_layer2_require_permission_dependency():
    """Verify RequirePermission dependency enforces granular permissions."""
    upload_dep = RequirePermission("upload:docs")

    # Knowledge Manager has upload:docs
    km_user = UserClaims(
        sub="usr_km",
        roles=[UserRole.KNOWLEDGE_MANAGER.value],
        permissions=get_permissions_for_roles([UserRole.KNOWLEDGE_MANAGER.value])
    )
    assert upload_dep(km_user) == km_user

    # Super Admin has wildcard bypass
    sa_user = UserClaims(
        sub="usr_sa",
        roles=[UserRole.SUPER_ADMIN.value],
        permissions=["*"]
    )
    assert upload_dep(sa_user) == sa_user

    # Standard User lacks upload:docs -> 403 Forbidden
    std_user = UserClaims(
        sub="usr_std",
        roles=[UserRole.STANDARD_USER.value],
        permissions=get_permissions_for_roles([UserRole.STANDARD_USER.value])
    )
    with pytest.raises(HTTPException) as exc_info:
        upload_dep(std_user)
    assert exc_info.value.status_code == 403
    assert "missing required permission" in str(exc_info.value.detail)


def test_layer2_require_role_dependency():
    """Verify RequireRole dependency enforces allowed roles."""
    admin_only_dep = RequireRole(["super_admin", "client_admin"])

    admin_user = UserClaims(sub="usr_admin", roles=["client_admin"])
    assert admin_only_dep(admin_user) == admin_user

    regular_user = UserClaims(sub="usr_regular", roles=["standard_user"])
    with pytest.raises(HTTPException) as exc_info:
        admin_only_dep(regular_user)
    assert exc_info.value.status_code == 403


# ---------------------------------------------------------------------------
# 3. Layer 3: Database Level (PostgreSQL RLS & Tenant Context Helper)
# ---------------------------------------------------------------------------

def test_layer3_database_tenant_context_helper():
    """Verify set_tenant_context executes on PostgreSQL and safely no-ops on SQLite."""
    # 1. SQLite session test (graceful no-op)
    mock_sqlite_db = MagicMock()
    mock_sqlite_db.bind.dialect.name = "sqlite"
    set_tenant_context(mock_sqlite_db, client_id="client_123", role="client_admin")
    mock_sqlite_db.execute.assert_not_called()

    # 2. PostgreSQL session test (sets session configuration variables)
    mock_pg_db = MagicMock()
    mock_pg_db.bind.dialect.name = "postgresql"
    set_tenant_context(mock_pg_db, client_id="client_123", role="client_admin")
    assert mock_pg_db.execute.call_count == 2


def test_layer3_alembic_rls_migration_upgrade_and_downgrade():
    """Verify applying the RLS migration on database and rolling it back."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        tmp_db_path = tmp_db.name

    tmp_url = f"sqlite:///{tmp_db_path.replace(os.sep, '/')}"

    original_url = settings.DATABASE_URL
    settings.DATABASE_URL = tmp_url

    try:
        alembic_ini_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
        alembic_cfg = Config(alembic_ini_path)

        # 1. Upgrade to previous revision
        command.upgrade(alembic_cfg, "4a0911216df4")
        engine = create_engine(tmp_url)
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "4a0911216df4"

        # 2. Upgrade to head (enable_postgresql_rls: c6a6132f0cec)
        command.upgrade(alembic_cfg, "head")
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "c6a6132f0cec"

        # 3. Downgrade back to 4a0911216df4
        command.downgrade(alembic_cfg, "4a0911216df4")
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "4a0911216df4"

    finally:
        settings.DATABASE_URL = original_url
        if os.path.exists(tmp_db_path):
            try:
                os.remove(tmp_db_path)
            except Exception:
                pass
