"""Persist dedicated external-agent conversation references per chat."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0006_external_agent_sessions'
down_revision = '0005_project_contexts'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('external_agent_sessions',
        sa.Column('id', sa.Integer(), nullable=False),
        sa.Column('chat_thread_id', sa.Integer(), nullable=False),
        sa.Column('user_id', sa.Integer(), nullable=False),
        sa.Column('provider', sa.String(40), nullable=False),
        sa.Column('conversation_url', sa.String(2000), nullable=True),
        sa.Column('uploaded_file_ids_json', sa.Text().with_variant(mysql.LONGTEXT(), 'mysql'), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=True),
        sa.ForeignKeyConstraint(['chat_thread_id'], ['chat_threads.id'], ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['user_id'], ['user.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('chat_thread_id', 'provider', name='uq_external_agent_session'))
    op.create_index('ix_external_agent_sessions_chat_thread_id', 'external_agent_sessions', ['chat_thread_id'])


def downgrade():
    op.drop_table('external_agent_sessions')
