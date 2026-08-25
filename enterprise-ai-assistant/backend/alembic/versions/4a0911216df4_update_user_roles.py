"""update_user_roles

Revision ID: 4a0911216df4
Revises: cbe70e3db6b0
Create Date: 2026-08-21 15:17:23.523100

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '4a0911216df4'
down_revision: Union[str, Sequence[str], None] = 'cbe70e3db6b0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.alter_column(
            'role',
            existing_type=sa.VARCHAR(),
            server_default='standard_user',
            nullable=False
        )


def downgrade() -> None:
    with op.batch_alter_table('users', schema=None) as batch_op:
        batch_op.alter_column(
            'role',
            existing_type=sa.VARCHAR(),
            server_default='user',
            nullable=True
        )
