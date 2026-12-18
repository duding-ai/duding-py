"""add client_brand_profiles table

Revision ID: d4a7c1e9b2f0
Revises: b3e9f1a2c847
Create Date: 2026-12-18 03:00:00.000000

Safe to run on a database where the app's startup create_all() already made
the table: it checks first.
"""

from alembic import op
import sqlalchemy as sa

revision = "d4a7c1e9b2f0"
down_revision = "b3e9f1a2c847"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    if "client_brand_profiles" in sa.inspect(bind).get_table_names():
        return
    op.create_table(
        "client_brand_profiles",
        sa.Column("id", sa.Integer(), primary_key=True, nullable=False),
        sa.Column("client_id", sa.Integer(), nullable=False),
        sa.Column("business_name", sa.String(), nullable=True),
        sa.Column("website_url", sa.String(), nullable=True),
        sa.Column("category", sa.String(), nullable=True),
        sa.Column("city", sa.String(), nullable=True),
        sa.Column("voice_notes", sa.Text(), nullable=True),
        sa.Column("offer", sa.Text(), nullable=True),
        sa.Column("cta", sa.String(), nullable=True),
        sa.Column("brand_color", sa.String(), nullable=True),
        sa.Column("platforms", sa.String(), nullable=True),
        sa.Column("competitors", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
    )
    op.create_index("ix_client_brand_profiles_id", "client_brand_profiles", ["id"])
    op.create_index("ix_client_brand_profiles_client_id", "client_brand_profiles", ["client_id"], unique=True)


def downgrade() -> None:
    op.drop_table("client_brand_profiles")
