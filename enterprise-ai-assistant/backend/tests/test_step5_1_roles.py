import os
import sys
import tempfile
import pytest
from sqlalchemy import create_engine, inspect, text
from sqlalchemy.orm import sessionmaker
from alembic.config import Config
from alembic import command
from alembic.runtime.migration import MigrationContext

# Add backend to sys.path
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from app.core.config import settings
from app.core.database import Base
from app.models.user import UserDB, UserRole
from app.schemas.user import UserBase, UserCreate, UserResponse


def test_user_role_enum_contains_all_seven_canonical_roles():
    """Verify that UserRole defines exactly the 7 roles from architecture.md §5.1."""
    expected_roles = {
        "super_admin",
        "client_admin",
        "knowledge_manager",
        "power_user",
        "standard_user",
        "read_only",
        "new_joiner",
    }
    actual_roles = {role.value for role in UserRole}
    assert actual_roles == expected_roles
    assert len(UserRole) == 7


def test_user_model_default_role_and_assignment():
    """Verify that UserDB assigns standard_user by default and allows setting all 7 roles."""
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(bind=engine)
    Session = sessionmaker(bind=engine)
    db = Session()

    try:
        # 1. User created with default role
        default_user = UserDB(id="usr-default", email="default@test.com")
        db.add(default_user)
        db.commit()
        db.refresh(default_user)

        assert default_user.role == UserRole.STANDARD_USER.value

        # 2. Users created with all 7 explicit roles
        for idx, role in enumerate(UserRole):
            user = UserDB(
                id=f"usr-{role.value}",
                email=f"{role.value}_{idx}@test.com",
                role=role.value,
                client_id="client-test"
            )
            db.add(user)

        db.commit()

        # Query and verify
        for role in UserRole:
            found = db.query(UserDB).filter(UserDB.role == role.value).first()
            assert found is not None
            assert found.role == role.value

    finally:
        db.close()


def test_user_schemas_validation():
    """Verify Pydantic user schemas parse and validate UserRole properly."""
    user_data = UserCreate(id="usr-schema-1", email="schema@test.com", role=UserRole.KNOWLEDGE_MANAGER)
    assert user_data.role == UserRole.KNOWLEDGE_MANAGER
    assert user_data.role.value == "knowledge_manager"

    response_data = UserResponse.model_validate(user_data)
    assert response_data.role == UserRole.KNOWLEDGE_MANAGER


def test_alembic_roles_migration_upgrade_and_downgrade():
    """Verify applying the update_user_roles migration and rolling it back."""
    with tempfile.NamedTemporaryFile(suffix=".db", delete=False) as tmp_db:
        tmp_db_path = tmp_db.name

    tmp_url = f"sqlite:///{tmp_db_path.replace(os.sep, '/')}"

    original_url = settings.DATABASE_URL
    settings.DATABASE_URL = tmp_url

    try:
        alembic_ini_path = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "alembic.ini"))
        alembic_cfg = Config(alembic_ini_path)

        # 1. Upgrade to previous revision (add_client_id_to_schema)
        command.upgrade(alembic_cfg, "cbe70e3db6b0")
        engine = create_engine(tmp_url)
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "cbe70e3db6b0"

        # 2. Upgrade to update_user_roles (4a0911216df4)
        command.upgrade(alembic_cfg, "4a0911216df4")
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "4a0911216df4"

        # 3. Downgrade back to cbe70e3db6b0
        command.downgrade(alembic_cfg, "cbe70e3db6b0")
        with engine.connect() as conn:
            ctx = MigrationContext.configure(conn)
            assert ctx.get_current_revision() == "cbe70e3db6b0"

    finally:
        settings.DATABASE_URL = original_url
        if os.path.exists(tmp_db_path):
            try:
                os.remove(tmp_db_path)
            except Exception:
                pass
