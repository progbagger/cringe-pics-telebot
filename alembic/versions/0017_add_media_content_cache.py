"""Track the active media namespace and share Telegram IDs by verified content.

Revision ID: 0017
Revises: 0016
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "0017"
down_revision: str | Sequence[str] | None = "0016"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "media_storage_state",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("source_namespace", sa.Text(), nullable=False),
        sa.CheckConstraint("id = 1", name="media_storage_state_singleton"),
    )
    op.execute("INSERT INTO media_storage_state VALUES (1, 'yandex:legacy')")
    op.execute("""
        CREATE FUNCTION active_media_storage_namespace() RETURNS text
        LANGUAGE sql STABLE AS $$ SELECT source_namespace FROM media_storage_state WHERE id = 1 $$
    """)
    for table in ("category_media", "media_alias_enrichment_jobs"):
        op.add_column(table, sa.Column("source_namespace", sa.Text(), nullable=False, server_default="yandex:legacy"))
        op.alter_column(table, "source_namespace", server_default=sa.text("active_media_storage_namespace()"))
    op.add_column("category_media", sa.Column("content_sha256", sa.Text(), nullable=True))
    op.execute("""
        UPDATE category_media SET content_sha256 = lower(substring(source_revision from 8))
        WHERE source_revision ~ '^sha256:[0-9a-fA-F]{64}$'
    """)
    op.create_index("category_media_namespace_idx", "category_media", ["source_namespace", "subscription_type_id"])
    op.create_table(
        "media_content_cache",
        sa.Column("content_sha256", sa.Text(), primary_key=True),
        sa.Column("telegram_media_type", sa.Text(), primary_key=True),
        sa.Column("telegram_file_id", sa.Text(), nullable=False),
        sa.Column("telegram_file_unique_id", sa.Text(), nullable=False),
        sa.Column("materialized_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("origin_media_id", sa.BigInteger(), sa.ForeignKey("category_media.id", ondelete="SET NULL")),
        sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="media_content_cache_sha256"),
    )
    op.execute("""
        INSERT INTO media_content_cache
            (content_sha256, telegram_media_type, telegram_file_id, telegram_file_unique_id, materialized_at,
             origin_media_id)
        SELECT DISTINCT ON (content_sha256, telegram_media_type)
            content_sha256, telegram_media_type, telegram_file_id, telegram_file_unique_id, materialized_at, id
        FROM category_media WHERE content_sha256 IS NOT NULL AND telegram_file_id IS NOT NULL
        ORDER BY content_sha256, telegram_media_type, materialized_at DESC, id
    """)
    op.drop_constraint("media_alias_enrichment_jobs_media_revision_key", "media_alias_enrichment_jobs", type_="unique")
    op.create_unique_constraint(
        "media_alias_enrichment_jobs_media_revision_key",
        "media_alias_enrichment_jobs",
        ["media_id", "source_namespace", "source_revision"],
    )


def downgrade() -> None:
    op.drop_constraint("media_alias_enrichment_jobs_media_revision_key", "media_alias_enrichment_jobs", type_="unique")
    # Keep the newest job for each old unique key when removing namespace support.
    op.execute("""
        DELETE FROM media_alias_enrichment_jobs older USING media_alias_enrichment_jobs newer
        WHERE older.media_id = newer.media_id AND older.source_revision = newer.source_revision AND older.id < newer.id
    """)
    op.create_unique_constraint(
        "media_alias_enrichment_jobs_media_revision_key", "media_alias_enrichment_jobs", ["media_id", "source_revision"]
    )
    op.drop_table("media_content_cache")
    op.drop_index("category_media_namespace_idx", table_name="category_media")
    op.drop_column("category_media", "content_sha256")
    op.drop_column("category_media", "source_namespace")
    op.drop_column("media_alias_enrichment_jobs", "source_namespace")
    op.execute("DROP FUNCTION active_media_storage_namespace()")
    op.drop_table("media_storage_state")
