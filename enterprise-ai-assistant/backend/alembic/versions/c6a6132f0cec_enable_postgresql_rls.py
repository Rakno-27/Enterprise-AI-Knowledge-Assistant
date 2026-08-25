"""enable_postgresql_rls

Revision ID: c6a6132f0cec
Revises: 4a0911216df4
Create Date: 2026-08-21 15:35:38.905023

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'c6a6132f0cec'
down_revision: Union[str, Sequence[str], None] = '4a0911216df4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    """Enable Row Level Security (RLS) on PostgreSQL tables (Architecture §5.3 Layer 3)."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        # 1. Enable RLS on client-isolated tables
        op.execute("ALTER TABLE users ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE documents ENABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE conversations ENABLE ROW LEVEL SECURITY;")

        # 2. Create RLS client isolation policies
        op.execute("""
            CREATE POLICY user_client_isolation ON users
            FOR ALL
            USING (
                client_id = NULLIF(current_setting('app.current_client_id', true), '')
                OR current_setting('app.current_user_role', true) = 'super_admin'
                OR client_id IS NULL
            );
        """)

        op.execute("""
            CREATE POLICY doc_client_isolation ON documents
            FOR ALL
            USING (
                client_id = NULLIF(current_setting('app.current_client_id', true), '')
                OR current_setting('app.current_user_role', true) = 'super_admin'
                OR client_id IS NULL
            );
        """)

        op.execute("""
            CREATE POLICY conv_client_isolation ON conversations
            FOR ALL
            USING (
                client_id = NULLIF(current_setting('app.current_client_id', true), '')
                OR current_setting('app.current_user_role', true) = 'super_admin'
                OR client_id IS NULL
            );
        """)


def downgrade() -> None:
    """Disable Row Level Security (RLS) policies on PostgreSQL."""
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        op.execute("DROP POLICY IF EXISTS conv_client_isolation ON conversations;")
        op.execute("DROP POLICY IF EXISTS doc_client_isolation ON documents;")
        op.execute("DROP POLICY IF EXISTS user_client_isolation ON users;")
        op.execute("ALTER TABLE conversations DISABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE documents DISABLE ROW LEVEL SECURITY;")
        op.execute("ALTER TABLE users DISABLE ROW LEVEL SECURITY;")
