"""Project-level context summary shared across chats."""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import mysql

revision = '0005_project_contexts'
down_revision = '0004_published_draft_versions'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table('project_contexts',
        sa.Column('project_id', sa.Integer(), nullable=False),
        sa.Column('summary', sa.Text().with_variant(mysql.LONGTEXT(), 'mysql'), nullable=True),
        sa.Column('document_count', sa.Integer(), server_default='0', nullable=False),
        sa.Column('source_revision', sa.String(64), nullable=True),
        sa.Column('status', sa.String(20), server_default='empty', nullable=False),
        sa.Column('error', sa.String(1000), nullable=True),
        sa.Column('updated_at', sa.DateTime(timezone=True), server_default=sa.text('CURRENT_TIMESTAMP'), nullable=True),
        sa.ForeignKeyConstraint(['project_id'], ['projects.id'], ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('project_id'))


def downgrade():
    op.drop_table('project_contexts')
