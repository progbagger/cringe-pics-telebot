import os
from uuid import uuid4

import asyncpg
from hamcrest import assert_that, contains_exactly, has_entries

from tests.functional.conftest import POSTGRES_ENV, DependencyPorts, _create_postgres_connection, _run_checked


async def test_content_cache_upgrade_preserves_ready_ids_aliases_history_and_jobs(
    docker_compose: DependencyPorts,
) -> None:
    database = f"content_migration_{uuid4().hex}"
    admin = await _create_postgres_connection(docker_compose)
    await admin.execute(f'CREATE DATABASE "{database}"')
    env = dict(os.environ) | POSTGRES_ENV | {"POSTGRES_PORT": str(docker_compose.postgres), "POSTGRES_DB": database}
    connection: asyncpg.Connection | None = None
    try:
        command = ("uv", "run", "--isolated", "--no-dev", "--group", "migration", "alembic")
        await _run_checked(*command, "upgrade", "0016", env=env)
        connection = await asyncpg.connect(
            user=POSTGRES_ENV["POSTGRES_USER"],
            password=POSTGRES_ENV["POSTGRES_PASSWORD"],
            host=POSTGRES_ENV["POSTGRES_HOST"],
            port=docker_compose.postgres,
            database=database,
        )
        await connection.execute("""
            INSERT INTO subscription_types(id, name, s3_directory_path, created_at, updated_at)
            VALUES (1, '/legacy', 'legacy', CURRENT_TIME, CURRENT_TIME);
            INSERT INTO users(id, created_at) VALUES (42, CURRENT_TIME);
            INSERT INTO category_media(id, subscription_type_id, source_path, source_revision, name, mime_type,
                telegram_media_type, telegram_file_id, telegram_file_unique_id, materialized_at, last_seen_at)
            VALUES (1, 1, 'legacy/known.png', 'sha256:' || repeat('a', 64), 'known.png', 'image/png', 'photo',
                    'legacy-id', 'legacy-unique', now(), now()),
                   (2, 1, 'legacy/unknown.png', 'md5:unknown', 'unknown.png', 'image/png', 'photo',
                    'unverified-id', 'unverified-unique', now(), now());
            INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias)
            VALUES (1, 0, 'manual', 'manual');
            INSERT INTO user_media_cycle_states(user_id, subscription_type_id, last_media_id) VALUES (42, 1, 1);
            INSERT INTO user_media_cycle_entries(user_id, subscription_type_id, media_id, shown_at)
            VALUES (42, 1, 1, now());
            INSERT INTO media_alias_enrichment_jobs(media_id, source_revision) VALUES (1, 'sha256:' || repeat('a', 64));
        """)
        await _run_checked(*command, "upgrade", "head", env=env)
        rows = await connection.fetch("SELECT * FROM media_content_cache")
        assert_that(
            [dict(row) for row in rows],
            contains_exactly(
                has_entries(
                    content_sha256="a" * 64,
                    telegram_media_type="photo",
                    telegram_file_id="legacy-id",
                    origin_media_id=1,
                )
            ),
        )
        assert await connection.fetchval("SELECT count(*) FROM category_media WHERE status = 'ready'") == 2
        assert await connection.fetchval("SELECT alias FROM media_search_aliases") == "manual"
        assert await connection.fetchval("SELECT media_id FROM user_media_cycle_entries") == 1
        assert await connection.fetchval("SELECT last_media_id FROM user_media_cycle_states") == 1
        assert await connection.fetchval("SELECT source_namespace FROM media_alias_enrichment_jobs") == "yandex:legacy"
        assert await connection.fetchval("SELECT content_sha256 FROM category_media WHERE id=2") is None
        await _run_checked(*command, "downgrade", "0016", env=env)
        assert await connection.fetchval("SELECT telegram_file_id FROM category_media WHERE id=1") == "legacy-id"
    finally:
        if connection is not None:
            await connection.close()
        await admin.execute(f'DROP DATABASE "{database}" WITH (FORCE)')
        await admin.close()
