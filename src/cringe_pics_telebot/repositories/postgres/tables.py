import sqlalchemy as sa

from cringe_pics_telebot.entities.subscription_schedule import SubscriptionScheduleKind
from cringe_pics_telebot.entities.user_birthday import UserBirthdaySource

from ._metadata import _metadata
from .entities.media_alias_enrichment import MediaAliasEnrichmentJobStatus


def _time_column(name: str) -> sa.Column:
    return sa.Column(name, sa.TIME(True), nullable=False, default=sa.text("now()"))


users = sa.Table(
    "users",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=False),
    sa.Column(
        "timezone_offset_minutes",
        sa.SMALLINT,
        nullable=False,
        server_default=sa.text("420"),
    ),
    sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column("birth_month", sa.SMALLINT, nullable=True),
    sa.Column("birth_day", sa.SMALLINT, nullable=True),
    sa.Column(
        "birthdate_source",
        sa.Enum(
            UserBirthdaySource,
            name="user_birthday_source",
            values_callable=lambda sources: [source.value for source in sources],
        ),
        nullable=True,
    ),
    _time_column("created_at"),
    sa.CheckConstraint(
        "timezone_offset_minutes BETWEEN -720 AND 840",
        name="users_timezone_offset_minutes_range",
    ),
    sa.CheckConstraint(
        "(birth_month IS NULL AND birth_day IS NULL AND birthdate_source IS NULL) OR "
        "(birth_month IS NOT NULL AND birth_day IS NOT NULL AND birthdate_source IS NOT NULL AND "
        "birth_month BETWEEN 1 AND 12 AND "
        "birth_day BETWEEN 1 AND CASE "
        "WHEN birth_month = 2 THEN 29 "
        "WHEN birth_month IN (4, 6, 9, 11) THEN 30 "
        "ELSE 31 END)",
        name="users_birthdate_valid",
    ),
)


administrators = sa.Table(
    "administrators",
    _metadata,
    sa.Column("user_id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
)


admin_broadcasts = sa.Table(
    "admin_broadcasts",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column("created_by_user_id", sa.BIGINT, nullable=False),
    sa.Column("source_chat_id", sa.BIGINT, nullable=False),
    sa.Column("source_message_id", sa.BIGINT, nullable=False),
    sa.Column("scheduled_local_at", sa.DateTime(timezone=False), nullable=False),
    sa.Column("timezone_offset_minutes", sa.SMALLINT, nullable=True),
    sa.Column("status", sa.VARCHAR(16), nullable=False, server_default="scheduled"),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint(
        "timezone_offset_minutes IS NULL OR timezone_offset_minutes BETWEEN -720 AND 840",
        name="admin_broadcasts_timezone_offset_minutes_range",
    ),
    sa.CheckConstraint(
        "status IN ('scheduled', 'sending', 'completed', 'deleted')",
        name="admin_broadcasts_status_values",
    ),
    sa.Index("admin_broadcasts_active_schedule_idx", "status", "scheduled_local_at"),
)


admin_broadcast_deliveries = sa.Table(
    "admin_broadcast_deliveries",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column(
        "broadcast_id",
        sa.BIGINT,
        sa.ForeignKey(admin_broadcasts.c.id),
        nullable=False,
    ),
    sa.Column("user_id", sa.BIGINT, sa.ForeignKey(users.c.id), nullable=False),
    sa.Column("status", sa.VARCHAR(16), nullable=False, server_default="pending"),
    sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("error", sa.VARCHAR(1000), nullable=True),
    sa.CheckConstraint(
        "status IN ('pending', 'sent', 'failed')",
        name="admin_broadcast_deliveries_status_values",
    ),
    sa.UniqueConstraint(
        "broadcast_id",
        "user_id",
        name="admin_broadcast_deliveries_broadcast_user_key",
    ),
    sa.Index("admin_broadcast_deliveries_broadcast_status_idx", "broadcast_id", "status"),
)


admin_broadcast_recipients = sa.Table(
    "admin_broadcast_recipients",
    _metadata,
    sa.Column(
        "broadcast_id",
        sa.BIGINT,
        sa.ForeignKey(admin_broadcasts.c.id),
        primary_key=True,
        nullable=False,
    ),
    sa.Column(
        "user_id",
        sa.BIGINT,
        sa.ForeignKey(users.c.id),
        primary_key=True,
        nullable=False,
    ),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Index("admin_broadcast_recipients_user_id_idx", "user_id"),
)


subscription_types = sa.Table(
    "subscription_types",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column("name", sa.VARCHAR, nullable=False, unique=True),
    sa.Column("time", sa.TIME(False), nullable=True),
    sa.Column("weekdays", sa.SMALLINT, nullable=False, server_default=sa.text("127")),
    sa.Column(
        "schedule_kind",
        sa.Enum(
            SubscriptionScheduleKind,
            name="subscription_schedule_kind",
            values_callable=lambda kinds: [kind.value for kind in kinds],
        ),
        nullable=False,
        server_default=SubscriptionScheduleKind.weekly.value,
    ),
    sa.Column("annual_month", sa.SMALLINT, nullable=True),
    sa.Column("annual_day", sa.SMALLINT, nullable=True),
    sa.Column("s3_directory_path", sa.VARCHAR, nullable=False),
    sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.false()),
    sa.Column(
        "search_aliases",
        sa.ARRAY(sa.Text),
        nullable=False,
        server_default=sa.text("'{}'::text[]"),
    ),
    _time_column("created_at"),
    _time_column("updated_at"),
    sa.CheckConstraint(
        "weekdays BETWEEN 1 AND 127",
        name="subscription_types_weekdays_valid",
    ),
    sa.CheckConstraint(
        "(schedule_kind = 'annual_date' AND "
        "annual_month IS NOT NULL AND annual_day IS NOT NULL AND "
        "annual_month BETWEEN 1 AND 12 AND "
        "annual_day BETWEEN 1 AND CASE "
        "WHEN annual_month = 2 THEN 29 "
        "WHEN annual_month IN (4, 6, 9, 11) THEN 30 "
        "ELSE 31 END) OR "
        "(schedule_kind IN ('weekly', 'annual_birthday') AND annual_month IS NULL AND annual_day IS NULL)",
        name="subscription_types_annual_date_valid",
    ),
)

subscription_category_folders = sa.Table(
    "subscription_category_folders",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column("name", sa.VARCHAR, nullable=False, unique=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint(
        "btrim(name) <> ''",
        name="subscription_category_folders_name_nonempty",
    ),
)

subscription_category_folder_members = sa.Table(
    "subscription_category_folder_members",
    _metadata,
    sa.Column(
        "folder_id",
        sa.BIGINT,
        sa.ForeignKey(subscription_category_folders.c.id, ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    ),
    sa.Column(
        "subscription_type_id",
        sa.BIGINT,
        sa.ForeignKey(subscription_types.c.id, ondelete="RESTRICT"),
        primary_key=True,
        nullable=False,
        unique=True,
    ),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
)

media_storage_state = sa.Table(
    "media_storage_state",
    _metadata,
    sa.Column("id", sa.INTEGER, primary_key=True),
    sa.Column("source_namespace", sa.Text, nullable=False),
    sa.CheckConstraint("id = 1", name="media_storage_state_singleton"),
)


category_media = sa.Table(
    "category_media",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column(
        "subscription_type_id",
        sa.BIGINT,
        sa.ForeignKey(subscription_types.c.id),
        nullable=False,
    ),
    sa.Column("source_path", sa.Text, nullable=False),
    sa.Column("source_namespace", sa.Text, nullable=False, server_default=sa.text("active_media_storage_namespace()")),
    sa.Column("content_sha256", sa.Text, nullable=True),
    sa.Column("source_revision", sa.Text, nullable=False),
    sa.Column("name", sa.Text, nullable=False),
    sa.Column("mime_type", sa.Text, nullable=False),
    sa.Column("telegram_media_type", sa.Text, nullable=False),
    sa.Column("telegram_file_id", sa.Text, nullable=True),
    sa.Column("telegram_file_unique_id", sa.Text, nullable=True),
    sa.Column("is_active", sa.Boolean, nullable=False, server_default=sa.true()),
    sa.Column(
        "status",
        sa.Text,
        sa.Computed(
            "CASE WHEN NOT is_active THEN 'inactive' WHEN telegram_file_id IS NULL THEN 'pending' ELSE 'ready' END",
            persisted=None,
        ),
    ),
    sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("materialized_at", sa.DateTime(timezone=True), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("source_path <> ''", name="category_media_source_path_nonempty"),
    sa.CheckConstraint("source_revision <> ''", name="category_media_source_revision_nonempty"),
    sa.CheckConstraint(
        "telegram_media_type IN ('photo', 'animation', 'video')",
        name="category_media_telegram_media_type_values",
    ),
    sa.CheckConstraint(
        "(telegram_file_id IS NULL AND telegram_file_unique_id IS NULL AND materialized_at IS NULL) OR "
        "(telegram_file_id IS NOT NULL AND telegram_file_unique_id IS NOT NULL AND materialized_at IS NOT NULL)",
        name="category_media_materialization_consistent",
    ),
    sa.UniqueConstraint(
        "subscription_type_id",
        "source_path",
        name="category_media_subscription_type_source_path_key",
    ),
    sa.Index(
        "category_media_active_category_idx",
        "subscription_type_id",
        "is_active",
        "id",
    ),
    sa.Index("category_media_namespace_idx", "source_namespace", "subscription_type_id"),
)


media_content_cache = sa.Table(
    "media_content_cache",
    _metadata,
    sa.Column("content_sha256", sa.Text, primary_key=True),
    sa.Column("telegram_media_type", sa.Text, primary_key=True),
    sa.Column("telegram_file_id", sa.Text, nullable=False),
    sa.Column("telegram_file_unique_id", sa.Text, nullable=False),
    sa.Column("materialized_at", sa.DateTime(timezone=True), nullable=False),
    sa.Column("origin_media_id", sa.BIGINT, sa.ForeignKey(category_media.c.id, ondelete="SET NULL"), nullable=True),
    sa.CheckConstraint("content_sha256 ~ '^[0-9a-f]{64}$'", name="media_content_cache_sha256"),
)


media_search_aliases = sa.Table(
    "media_search_aliases",
    _metadata,
    sa.Column(
        "media_id",
        sa.BIGINT,
        sa.ForeignKey(category_media.c.id, ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    ),
    sa.Column("position", sa.INTEGER, primary_key=True, nullable=False),
    sa.Column("alias", sa.Text, nullable=False),
    sa.Column("normalized_alias", sa.Text, nullable=False),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.CheckConstraint("position >= 0", name="media_search_aliases_position_nonnegative"),
    sa.CheckConstraint("btrim(alias) <> ''", name="media_search_aliases_alias_nonempty"),
    sa.CheckConstraint("btrim(normalized_alias) <> ''", name="media_search_aliases_normalized_alias_nonempty"),
    sa.UniqueConstraint(
        "media_id",
        "normalized_alias",
        name="media_search_aliases_media_normalized_key",
    ),
    sa.Index(
        "media_search_aliases_normalized_trgm_idx",
        "normalized_alias",
        postgresql_using="gin",
        postgresql_ops={"normalized_alias": "gin_trgm_ops"},
    ),
)

media_alias_enrichment_jobs = sa.Table(
    "media_alias_enrichment_jobs",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column(
        "media_id",
        sa.BIGINT,
        sa.ForeignKey(category_media.c.id, ondelete="CASCADE"),
        nullable=False,
    ),
    sa.Column("source_namespace", sa.Text, nullable=False, server_default=sa.text("active_media_storage_namespace()")),
    sa.Column("source_revision", sa.Text, nullable=False),
    sa.Column(
        "status",
        sa.Enum(
            MediaAliasEnrichmentJobStatus,
            name="media_alias_enrichment_job_status",
            values_callable=lambda statuses: [status.value for status in statuses],
        ),
        nullable=False,
        server_default=MediaAliasEnrichmentJobStatus.pending.value,
    ),
    sa.Column("attempt_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("retry_count", sa.Integer, nullable=False, server_default="0"),
    sa.Column("available_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("lease_token", sa.Text, nullable=True),
    sa.Column("leased_until", sa.DateTime(timezone=True), nullable=True),
    sa.Column("model", sa.Text, nullable=True),
    sa.Column("prompt_sha256", sa.String(64), nullable=True),
    sa.Column("result_class", sa.String(64), nullable=True),
    sa.Column("last_error", sa.String(500), nullable=True),
    sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint("btrim(source_revision) <> ''", name="media_alias_enrichment_jobs_revision_nonempty"),
    sa.CheckConstraint(
        "attempt_count >= 0 AND retry_count >= 0",
        name="media_alias_enrichment_jobs_attempt_counts_nonnegative",
    ),
    sa.CheckConstraint(
        "(status = 'processing' AND lease_token IS NOT NULL AND leased_until IS NOT NULL) OR "
        "(status <> 'processing' AND lease_token IS NULL AND leased_until IS NULL)",
        name="media_alias_enrichment_jobs_lease_consistent",
    ),
    sa.CheckConstraint(
        "(status IN ('succeeded', 'failed', 'obsolete') AND finished_at IS NOT NULL) OR "
        "(status NOT IN ('succeeded', 'failed', 'obsolete') AND finished_at IS NULL)",
        name="media_alias_enrichment_jobs_finished_consistent",
    ),
    sa.CheckConstraint("model IS NULL OR btrim(model) <> ''", name="media_alias_enrichment_jobs_model_nonempty"),
    sa.CheckConstraint(
        "prompt_sha256 IS NULL OR prompt_sha256 ~ '^[0-9a-f]{64}$'",
        name="media_alias_enrichment_jobs_prompt_sha256_format",
    ),
    sa.UniqueConstraint(
        "media_id",
        "source_namespace",
        "source_revision",
        name="media_alias_enrichment_jobs_media_revision_key",
    ),
    sa.Index(
        "media_alias_enrichment_jobs_available_idx",
        "available_at",
        "id",
        postgresql_where=sa.text("status IN ('pending', 'retry')"),
    ),
    sa.Index(
        "media_alias_enrichment_jobs_processing_lease_idx",
        "leased_until",
        "id",
        postgresql_where=sa.text("status = 'processing'"),
    ),
    sa.Index("media_alias_enrichment_jobs_status_idx", "status", "id"),
)

user_media_cycle_states = sa.Table(
    "user_media_cycle_states",
    _metadata,
    sa.Column("user_id", sa.BIGINT, sa.ForeignKey(users.c.id, ondelete="CASCADE"), primary_key=True, nullable=False),
    sa.Column(
        "subscription_type_id",
        sa.BIGINT,
        sa.ForeignKey(subscription_types.c.id, ondelete="CASCADE"),
        primary_key=True,
        nullable=False,
    ),
    sa.Column(
        "last_media_id",
        sa.BIGINT,
        sa.ForeignKey(category_media.c.id, ondelete="SET NULL"),
        nullable=True,
    ),
    sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
)

user_media_cycle_entries = sa.Table(
    "user_media_cycle_entries",
    _metadata,
    sa.Column("user_id", sa.BIGINT, primary_key=True, nullable=False),
    sa.Column("subscription_type_id", sa.BIGINT, primary_key=True, nullable=False),
    sa.Column("media_id", sa.BIGINT, sa.ForeignKey(category_media.c.id, ondelete="CASCADE"), primary_key=True),
    sa.Column("reservation_token", sa.Text, nullable=True),
    sa.Column("reserved_until", sa.DateTime(timezone=True), nullable=True),
    sa.Column("shown_at", sa.DateTime(timezone=True), nullable=True),
    sa.CheckConstraint(
        "(reservation_token IS NOT NULL AND reserved_until IS NOT NULL AND shown_at IS NULL) OR "
        "(reservation_token IS NULL AND reserved_until IS NULL AND shown_at IS NOT NULL)",
        name="user_media_cycle_entries_state_consistent",
    ),
    sa.ForeignKeyConstraint(
        ["user_id", "subscription_type_id"],
        [user_media_cycle_states.c.user_id, user_media_cycle_states.c.subscription_type_id],
        ondelete="CASCADE",
    ),
    sa.Index(
        "user_media_cycle_entries_reservation_token_key",
        "reservation_token",
        unique=True,
        postgresql_where=sa.text("reservation_token IS NOT NULL"),
    ),
)

subscriptions = sa.Table(
    "subscriptions",
    _metadata,
    sa.Column("id", sa.BIGINT, primary_key=True, nullable=False, autoincrement=True),
    sa.Column(
        "subscription_type_id",
        sa.BIGINT,
        sa.ForeignKey(subscription_types.c.id),
        nullable=False,
    ),
    _subscriptions_user_id := sa.Column(
        "user_id",
        sa.BIGINT,
        sa.ForeignKey(users.c.id),
        nullable=False,
    ),
    _time_column("created_at"),
    sa.UniqueConstraint(
        "user_id",
        "subscription_type_id",
        name="subscriptions_user_type_key",
    ),
    sa.Index("subscriptions_user_id_idx", _subscriptions_user_id),
)
