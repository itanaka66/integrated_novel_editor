"""add api keys to runtime_config

Revision ID: f2b3c4d5e6a7
Revises: e0f1a2b3c4d5
Create Date: 2026-11-22 00:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f2b3c4d5e6a7'
down_revision: Union[str, None] = 'e0f1a2b3c4d5'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # API keys for Ollama instances — stored in the DB so they can be set
    # from the Settings > 接続設定 screen without a server restart.
    # NULL means "fall back to the OLLAMA_API_KEY / CONTROLLER_OLLAMA_API_KEY
    # environment variable".
    op.add_column('runtime_config', sa.Column('ollama_api_key', sa.String(length=500), nullable=True))
    op.add_column('runtime_config', sa.Column('controller_ollama_api_key', sa.String(length=500), nullable=True))


def downgrade() -> None:
    op.drop_column('runtime_config', 'controller_ollama_api_key')
    op.drop_column('runtime_config', 'ollama_api_key')
