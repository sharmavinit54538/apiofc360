"""merge_visitor_and_shift_heads

Revision ID: 3fb42e931239
Revises: ('20261209090000', '20261209100000')
Create Date: 2026-12-09 08:24:57.286767

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '3fb42e931239'
down_revision: Union[str, None] = ('20261209090000', '20261209100000')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
