import asyncio
import base64
import logging
import os
import socket
import sys
from asyncio import subprocess
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, time
from pathlib import Path
from typing import Any, Protocol

import aiohttp
import asyncpg
import pytest
import pytest_asyncio
from aiogram import Bot
from hamcrest import assert_that, contains_string, empty, equal_to, greater_than_or_equal_to, is_, none
from redis import asyncio as redis

from cringe_pics_telebot.bot.bot import create_bot
from cringe_pics_telebot.repositories.postgres import connect as connect_postgres
from cringe_pics_telebot.repositories.redis import connect as connect_redis
from cringe_pics_telebot.repositories.yandex import connect as connect_yandex
from cringe_pics_telebot.services.admin_broadcasts import run_due_admin_broadcasts
from cringe_pics_telebot.services.media_sync import MediaSyncSummary, synchronize_media_catalog
from cringe_pics_telebot.services.search_aliases import normalize_search_term
from cringe_pics_telebot.services.subscription_broadcasts import run_due_subscription_broadcasts
from tests.functional.enrichment_support import EnrichmentBot, EnrichmentDatabase, FakeOllamaServer

ROOT_DIR = Path(__file__).parents[2]
FUNCTIONAL_DIR = ROOT_DIR / "tests" / "functional"
COMPOSE_FILES = (
    "-f",
    str(FUNCTIONAL_DIR / "compose.functional-tests.yml"),
)
COMPOSE_PROJECT_NAME = f"cringe-pics-telebot-functional-{os.getpid()}"
POSTGRES_ENV = {
    "POSTGRES_USER": "functional",
    "POSTGRES_PASSWORD": "functional",
    "POSTGRES_DB": "cringe_pics_telebot_functional",
    "POSTGRES_HOST": "127.0.0.1",
}
REDIS_ENV = {
    "REDIS_USERNAME": "functional",
    "REDIS_PASSWORD": "functional",
    "REDIS_HOST": "127.0.0.1",
}
BOT_ENV = {
    **POSTGRES_ENV,
    **REDIS_ENV,
    "TELEGRAM_BOT_TOKEN": "123456:functional-test-token",
    "YANDEX_DISK_TOKEN": "functional-test-yandex-token",
    "MEDIA_ALIAS_ENRICHMENT_ENABLED": "false",
    "MEDIA_DELIVERY_MAX_RETRIES": "3",
    "SUBSCRIPTION_BROADCAST_INTERVAL_SECONDS": "0.5",
    "ADMIN_BROADCAST_INTERVAL_SECONDS": "0.5",
}

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FunctionalSubscriptionType:
    id: int
    name: str
    send_time: time | None
    s3_directory_path: str
    search_aliases: tuple[str, ...] = ()
    is_active: bool = True
    weekdays: tuple[int, ...] = (1, 2, 3, 4, 5, 6, 7)
    schedule_kind: str = "weekly"
    annual_date: tuple[int, int] | None = None


@dataclass(frozen=True, slots=True)
class FunctionalSubscriptionFolder:
    id: int
    name: str
    subscription_type_ids: tuple[int, ...]


@dataclass(frozen=True, slots=True)
class DependencyPorts:
    postgres: int
    redis: int


@dataclass(slots=True)
class FakeHTTPProxyServer:
    proxy_url: str
    control_url: str
    process: subprocess.Process

    async def targets(self) -> list[str]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.control_url}/test/targets") as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def wait_for_targets(self, *, count: int = 1, timeout: float = 10) -> list[str]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(
                f"{self.control_url}/test/wait",
                params={"count": count, "timeout": timeout},
            ) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]


SEEDED_SUBSCRIPTION_TYPES = (
    FunctionalSubscriptionType(1, "/morning", time(8, 0), "morning", ("утро", "утренняя", "с утра")),
    FunctionalSubscriptionType(2, "/day", time(13, 0), "day", ("день", "дневная")),
    FunctionalSubscriptionType(3, "/evening", time(19, 0), "evening", ("вечер", "вечерняя")),
    FunctionalSubscriptionType(4, "/night", time(23, 0), "night", ("ночь", "ночная")),
    FunctionalSubscriptionType(5, "/random", time(0, 0), "random", ("рандом", "случайная")),
)


@dataclass(slots=True)
class FakeTelegramServer:
    base_url: str
    process: subprocess.Process

    async def reset(self) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/reset") as response,
        ):
            response.raise_for_status()

    async def block_method(self, method: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/block-method", json={"method": method}) as response,
        ):
            response.raise_for_status()

    async def release_method(self, method: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/release-method", json={"method": method}) as response,
        ):
            response.raise_for_status()

    async def set_forbidden_chat_ids(self, *chat_ids: int) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/forbidden-chats",
                json={"chat_ids": chat_ids},
            ) as response,
        ):
            response.raise_for_status()

    async def set_invalid_file_ids(self, *file_ids: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/invalid-file-ids",
                json={"file_ids": file_ids},
            ) as response,
        ):
            response.raise_for_status()

    async def set_media_response_types(self, responses: dict[str, str]) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/media-response-types",
                json={"responses": responses},
            ) as response,
        ):
            response.raise_for_status()

    async def rate_limit_edit(self, text: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/rate-limit-edit", json={"text": text}) as response,
        ):
            response.raise_for_status()

    async def set_get_chat_responses(self, responses: dict[int, list[dict[str, Any]]]) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/get-chat-responses",
                json={"responses": responses},
            ) as response,
        ):
            response.raise_for_status()

    async def wait_for_requests(
        self,
        method: str,
        *,
        count: int = 1,
        active: int = 0,
        active_at_most: int | None = None,
        timeout: float = 10,
    ) -> dict[str, int]:
        params: dict[str, int | float | str] = {
            "method": method,
            "count": count,
            "active": active,
            "timeout": timeout,
        }
        if active_at_most is not None:
            params["active_max"] = active_at_most

        async with (
            aiohttp.ClientSession() as session,
            session.get(
                f"{self.base_url}/test/wait",
                params=params,
            ) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def get_chat_stats(self) -> dict[str, int]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/get-chat-stats") as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def push_message(
        self,
        *,
        text: str,
        user_id: int = 42,
        first_name: str = "Functional",
        chat_id: int | None = None,
        chat_type: str = "private",
    ) -> dict[str, Any]:
        update = {
            "message": {
                "message_id": 1,
                "date": _telegram_message_date(),
                "chat": {
                    "id": user_id if chat_id is None else chat_id,
                    "type": chat_type,
                    "first_name": first_name,
                },
                "from": {
                    "id": user_id,
                    "is_bot": False,
                    "first_name": first_name,
                    "language_code": "ru",
                },
                "text": text,
            }
        }
        if text.startswith("/"):
            update["message"]["entities"] = [
                {"type": "bot_command", "offset": 0, "length": len(text.split(maxsplit=1)[0])}
            ]

        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/updates", json=update) as response,
        ):
            response.raise_for_status()
            return await response.json()

    async def push_callback_query(
        self,
        *,
        data: str,
        user_id: int = 42,
        first_name: str = "Functional",
        message_id: int = 100,
    ) -> dict[str, Any]:
        update = {
            "callback_query": {
                "id": f"callback-{message_id}",
                "from": {
                    "id": user_id,
                    "is_bot": False,
                    "first_name": first_name,
                    "language_code": "ru",
                },
                "message": {
                    "message_id": message_id,
                    "date": _telegram_message_date(),
                    "chat": {
                        "id": user_id,
                        "type": "private",
                        "first_name": first_name,
                    },
                    "text": "Вот список твоих подписок.",
                },
                "chat_instance": "functional-chat-instance",
                "data": data,
            }
        }
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/updates", json=update) as response,
        ):
            response.raise_for_status()
            return await response.json()

    async def push_inline_query(
        self,
        *,
        query: str,
        user_id: int = 42,
        first_name: str = "Functional",
        query_id: str = "inline-100",
        offset: str = "",
    ) -> dict[str, Any]:
        update = {
            "inline_query": {
                "id": query_id,
                "from": {
                    "id": user_id,
                    "is_bot": False,
                    "first_name": first_name,
                    "language_code": "ru",
                },
                "query": query,
                "offset": offset,
                "chat_type": "group",
            }
        }
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/updates", json=update) as response,
        ):
            response.raise_for_status()
            return await response.json()

    async def requests(self, *, method: str | None = None) -> list[dict[str, Any]]:
        params = {"method": method} if method is not None else None
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/requests", params=params) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def wait_for_request(
        self,
        method: str | None,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 10,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            _raise_if_process_exited(self.process, "fake Telegram")
            for request in await self.requests(method=method):
                if predicate is None or predicate(request):
                    return request

            await asyncio.sleep(0.1)

        raise TimeoutError(f"Telegram request {method!r} was not received in {timeout} seconds")


@dataclass(slots=True)
class MainKeyboardBot:
    telegram: FakeTelegramServer
    clock_url: str
    logs: deque[str]
    log_condition: asyncio.Condition
    process: subprocess.Process

    async def advance(self, seconds: float = 0, *, wall_now: datetime | None = None) -> None:
        payload: dict[str, float | str] = {"seconds": seconds}
        if wall_now is not None:
            payload["wall_now"] = wall_now.isoformat()

        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.clock_url}/advance", json=payload) as response,
        ):
            response.raise_for_status()
            await response.json()

    async def wait_for_log(self, fragment: str, *, timeout: float = 10) -> str:
        async with self.log_condition:
            async with asyncio.timeout(timeout):
                await self.log_condition.wait_for(lambda: any(fragment in line for line in self.logs))

            return next(line for line in reversed(self.logs) if fragment in line)


@dataclass(slots=True)
class RunningFunctionalBot:
    process: subprocess.Process
    telegram: FakeTelegramServer


class FunctionalBotStarter(Protocol):
    def __call__(
        self,
        *,
        get_chat_responses: dict[int, list[dict[str, Any]]] | None = None,
        block_get_chat: bool = False,
        telegram_proxy_url: str | None = None,
        wait_for_telegram: bool = True,
        capture_output: bool = False,
        media_delivery_max_retries: str | None = None,
    ) -> AbstractAsyncContextManager[RunningFunctionalBot]: ...


@dataclass(slots=True)
class FakeYandexServer:
    base_url: str
    process: subprocess.Process

    async def reset(self) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/reset") as response,
        ):
            response.raise_for_status()

    async def requests(self) -> list[dict[str, Any]]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/requests") as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def directory(self, directory: str) -> list[dict[str, Any]]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/directory", params={"directory": directory}) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def configure_download(
        self,
        *,
        name: str,
        content: bytes,
        content_type: str = "image/png",
        status: int = 200,
        block: bool = False,
    ) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/download",
                json={
                    "name": name,
                    "content": base64.b64encode(content).decode("ascii"),
                    "content_type": content_type,
                    "status": status,
                    "block": block,
                },
            ) as response,
        ):
            response.raise_for_status()

    async def wait_for_download(self, name: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/wait-download", params={"name": name}) as response,
        ):
            response.raise_for_status()

    async def release_download(self, name: str) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/release-download", json={"name": name}) as response,
        ):
            response.raise_for_status()

    async def configure_directory(
        self,
        directory: str,
        *,
        images: list[dict[str, Any]] | None = None,
        fail: bool = False,
    ) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(
                f"{self.base_url}/test/directory",
                json={"directory": directory, "images": images or [], "fail": fail},
            ) as response,
        ):
            response.raise_for_status()

    async def wait_for_request(
        self,
        method: str,
        *,
        predicate: Callable[[dict[str, Any]], bool] | None = None,
        timeout: float = 10,
    ) -> dict[str, Any]:
        deadline = asyncio.get_running_loop().time() + timeout
        while asyncio.get_running_loop().time() < deadline:
            _raise_if_process_exited(self.process, "fake Yandex")
            for request in await self.requests():
                if request["method"] == method and (predicate is None or predicate(request)):
                    return request

            await asyncio.sleep(0.1)

        raise TimeoutError(f"Yandex request {method!r} was not received in {timeout} seconds")


@dataclass(slots=True)
class FakeStatsDServer:
    base_url: str
    udp_host: str
    udp_port: int
    process: subprocess.Process

    async def reset(self) -> None:
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{self.base_url}/test/reset") as response,
        ):
            response.raise_for_status()

    async def metrics(self, *, name: str | None = None) -> list[dict[str, Any]]:
        params = {"name": name} if name is not None else None
        async with (
            aiohttp.ClientSession() as session,
            session.get(f"{self.base_url}/test/metrics", params=params) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]

    async def wait_for_metric(self, name: str, *, timeout: float = 10, count: int = 1) -> dict[str, Any]:
        async with (
            aiohttp.ClientSession() as session,
            session.get(
                f"{self.base_url}/test/wait",
                params={"name": name, "timeout": timeout, "count": count},
            ) as response,
        ):
            response.raise_for_status()
            body = await response.json()
            return body["result"]


@pytest_asyncio.fixture(scope="session", loop_scope="session", autouse=True)
async def docker_compose() -> AsyncIterator[DependencyPorts]:
    dependency_ports = DependencyPorts(postgres=_get_unused_tcp_port(), redis=_get_unused_tcp_port())
    compose_env = {
        **os.environ,
        "FUNCTIONAL_POSTGRES_PORT": str(dependency_ports.postgres),
        "FUNCTIONAL_REDIS_PORT": str(dependency_ports.redis),
    }

    logger.info("Starting docker compose dependencies")
    await _run_checked(
        "docker",
        "compose",
        "-p",
        COMPOSE_PROJECT_NAME,
        *COMPOSE_FILES,
        "up",
        "-d",
        "--build",
        "postgres",
        "redis",
        env=compose_env,
    )
    await _wait_until_ready(lambda: _postgres_ready(dependency_ports), "Postgres")
    await _wait_until_ready(lambda: _redis_ready(dependency_ports), "Redis")
    await _prepare_legacy_schema(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "0010",
        env=_bot_env(dependency_ports),
    )
    await _prepare_pre_weekdays_rows(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "0015",
        env=_bot_env(dependency_ports),
    )
    await _prepare_pre_folder_rows(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_subscription_duplicates_deduplicated(dependency_ports)
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0015",
        env=_bot_env(dependency_ports),
    )
    await _assert_subscription_category_folders_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0014",
        env=_bot_env(dependency_ports),
    )
    await _assert_annual_schedule_columns_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0013",
        env=_bot_env(dependency_ports),
    )
    await _assert_media_alias_enrichment_jobs_table_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0012",
        env=_bot_env(dependency_ports),
    )
    await _assert_media_search_aliases_table_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0010",
        env=_bot_env(dependency_ports),
    )
    await _assert_weekdays_column_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0006",
        env=_bot_env(dependency_ports),
    )
    await _assert_category_media_table_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "downgrade",
        "0005",
        env=_bot_env(dependency_ports),
    )
    await _assert_category_aliases_column_absent(dependency_ports)
    await _run_checked(
        "uv",
        "run",
        "--isolated",
        "--no-dev",
        "--group",
        "migration",
        "alembic",
        "upgrade",
        "head",
        env=_bot_env(dependency_ports),
    )
    await _assert_schema_migrated(dependency_ports)
    await _reset_database(dependency_ports)

    try:
        yield dependency_ports
    finally:
        logger.info("Stopping docker compose dependencies")
        await _run_checked(
            "docker",
            "compose",
            "-p",
            COMPOSE_PROJECT_NAME,
            *COMPOSE_FILES,
            "down",
            "-v",
            "--remove-orphans",
            env=compose_env,
        )


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fake_telegram_server() -> AsyncIterator[FakeTelegramServer]:
    port = _get_unused_tcp_port()
    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "fake_telegram.py"),
        "--port",
        str(port),
        cwd=ROOT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    server = FakeTelegramServer(base_url=f"http://127.0.0.1:{port}", process=process)
    await _wait_until_ready(lambda: _http_ready(f"{server.base_url}/healthz"), "fake Telegram")

    try:
        yield server
    finally:
        await _terminate_process(process)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fake_yandex_server() -> AsyncIterator[FakeYandexServer]:
    port = _get_unused_tcp_port()
    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "fake_yandex.py"),
        "--port",
        str(port),
        cwd=ROOT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    server = FakeYandexServer(base_url=f"http://127.0.0.1:{port}", process=process)
    await _wait_until_ready(lambda: _http_ready(f"{server.base_url}/healthz"), "fake Yandex")

    try:
        yield server
    finally:
        await _terminate_process(process)


@pytest_asyncio.fixture
async def fake_http_proxy_server() -> AsyncIterator[FakeHTTPProxyServer]:
    proxy_port = _get_unused_tcp_port()
    control_port = _get_unused_tcp_port()
    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "fake_http_proxy.py"),
        "--proxy-port",
        str(proxy_port),
        "--control-port",
        str(control_port),
        cwd=ROOT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    server = FakeHTTPProxyServer(
        proxy_url=f"http://127.0.0.1:{proxy_port}",
        control_url=f"http://127.0.0.1:{control_port}",
        process=process,
    )
    await _wait_until_ready(lambda: _http_ready(f"{server.control_url}/healthz"), "fake HTTP proxy")

    try:
        yield server
    finally:
        await _terminate_process(process)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fake_statsd_server() -> AsyncIterator[FakeStatsDServer]:
    http_port = _get_unused_tcp_port()
    udp_port = _get_unused_udp_port()
    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "fake_statsd.py"),
        "--http-port",
        str(http_port),
        "--udp-port",
        str(udp_port),
        cwd=ROOT_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    server = FakeStatsDServer(
        base_url=f"http://127.0.0.1:{http_port}",
        udp_host="127.0.0.1",
        udp_port=udp_port,
        process=process,
    )
    await _wait_until_ready(lambda: _http_ready(f"{server.base_url}/healthz"), "fake StatsD")

    try:
        yield server
    finally:
        await _terminate_process(process)


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def fake_ollama_server() -> AsyncIterator[FakeOllamaServer]:
    port = _get_unused_tcp_port()
    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "fake_ollama.py"),
        "--port",
        str(port),
        cwd=ROOT_DIR,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server = FakeOllamaServer(base_url=f"http://127.0.0.1:{port}")
    try:
        await _wait_until_ready(lambda: _http_ready(f"{server.base_url}/healthz"), "fake Ollama")
        yield server
    finally:
        await _terminate_process(process)


@pytest.fixture
async def enrichment_database(docker_compose: DependencyPorts) -> AsyncIterator[EnrichmentDatabase]:
    connection = await _create_postgres_connection(docker_compose)
    changed = asyncio.Event()

    def notify(connection: asyncpg.Connection, pid: int, channel: str, payload: str) -> None:
        changed.set()

    await connection.add_listener("functional_enrichment_changed", notify)

    # Test-only notification trigger: waits observe commits instead of guessing a delay.
    await connection.execute("""
        CREATE FUNCTION functional_notify_enrichment() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            PERFORM pg_notify('functional_enrichment_changed', NEW.id::text);
            RETURN NEW;
        END $$;
        CREATE TRIGGER functional_enrichment_changed AFTER INSERT OR UPDATE ON media_alias_enrichment_jobs
        FOR EACH ROW EXECUTE FUNCTION functional_notify_enrichment();
    """)

    try:
        yield EnrichmentDatabase(connection=connection, changed=changed)
    finally:
        await connection.execute("""
            DROP TRIGGER functional_enrichment_changed ON media_alias_enrichment_jobs;
            DROP FUNCTION functional_notify_enrichment();
        """)
        await connection.close()


@pytest.fixture
async def start_enrichment_bot(
    *,
    docker_compose: DependencyPorts,
    enrichment_database: EnrichmentDatabase,
    fake_yandex_server: FakeYandexServer,
    fake_ollama_server: FakeOllamaServer,
    fake_statsd_server: FakeStatsDServer,
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
) -> Callable[..., AbstractAsyncContextManager[EnrichmentBot]]:
    await reset_dependency_state(())
    await fake_ollama_server.reset()

    @asynccontextmanager
    async def start(
        *,
        overrides: dict[str, str] | None = None,
        wait_ready: bool = True,
        subscription_now: datetime | None = None,
    ) -> AsyncIterator[EnrichmentBot]:
        port = _get_unused_tcp_port()
        telegram_process = await subprocess.create_subprocess_exec(
            sys.executable,
            str(FUNCTIONAL_DIR / "fake_telegram.py"),
            "--port",
            str(port),
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        telegram = FakeTelegramServer(base_url=f"http://127.0.0.1:{port}", process=telegram_process)

        env = (
            _bot_env(docker_compose)
            | {
                "TELEGRAM_API_BASE_URL": telegram.base_url,
                "YANDEX_DISK_API_BASE_URL": f"{fake_yandex_server.base_url}/v1/disk/",
                "MEDIA_ALIAS_ENRICHMENT_ENABLED": "true",
                "OLLAMA_BASE_URL": fake_ollama_server.base_url,
                "OLLAMA_MODEL": "functional-vision-model",
                "OLLAMA_API_KEY": "functional-ollama-key",
                "MEDIA_ALIAS_LLM_PROMPT": "Private functional prompt that must not appear in logs",
                "MEDIA_ALIAS_LLM_PROMPT_FILE": "",
                "MEDIA_ALIAS_ENRICHMENT_POLL_INTERVAL_SECONDS": "0.05",
                "MEDIA_ALIAS_ENRICHMENT_LEASE_TTL_SECONDS": "30",
                "MEDIA_ALIAS_ENRICHMENT_LEASE_REFRESH_SECONDS": "0.1",
                "MEDIA_ALIAS_ENRICHMENT_MAX_ATTEMPTS": "2",
                "MEDIA_ALIAS_ENRICHMENT_RETRY_BASE_SECONDS": "30",
                "MEDIA_ALIAS_ENRICHMENT_RETRY_MAX_SECONDS": "60",
                "STATSD_HOST": fake_statsd_server.udp_host,
                "STATSD_PORT": str(fake_statsd_server.udp_port),
                "STATSD_PREFIX": "functional",
            }
            | (overrides or {})
        )

        try:
            await _wait_until_ready(lambda: _http_ready(f"{telegram.base_url}/healthz"), "enrichment Telegram")
            command = [str(Path(sys.executable).with_name("bot"))]
            if subscription_now is not None:
                command = [
                    sys.executable,
                    str(FUNCTIONAL_DIR / "enrichment_clock_runner.py"),
                    "--now",
                    subscription_now.isoformat(),
                ]

            process = await subprocess.create_subprocess_exec(
                *command,
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )

            logs: deque[str] = deque(maxlen=1000)
            log_changed = asyncio.Event()

            async def drain_logs() -> None:
                assert process.stdout is not None
                async for line in process.stdout:
                    logs.append(line.decode("utf-8", errors="replace"))
                    log_changed.set()

            async def wait_for_log(fragment: str) -> None:
                async with asyncio.timeout(10):
                    while True:
                        log_changed.clear()
                        if any(fragment in line for line in logs):
                            return

                        await log_changed.wait()

            reader = asyncio.create_task(drain_logs())

            async def stop() -> None:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=5)
                    except TimeoutError:
                        process.kill()
                        await process.wait()

                await reader

            try:
                if wait_ready:
                    await telegram.wait_for_request("getMe")
                    await wait_for_log("Finished media catalog sync")

                yield EnrichmentBot(
                    process=process,
                    telegram=telegram,
                    logs=logs,
                    stop=stop,
                    wait_for_log=wait_for_log,
                )
            finally:
                await stop()
        finally:
            # The bot was already shut down gracefully; this owned fake may still
            # have a server-side long-poll waiting for another Telegram update.
            if telegram_process.returncode is None:
                telegram_process.kill()
            await telegram_process.wait()

    return start


@pytest.fixture
async def enrichment_bot(
    start_enrichment_bot: Callable[..., AbstractAsyncContextManager[EnrichmentBot]],
) -> AsyncIterator[EnrichmentBot]:
    async with start_enrichment_bot() as bot:
        yield bot


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def main_keyboard_clock_url() -> str:
    return f"http://127.0.0.1:{_get_unused_tcp_port()}"


@pytest.fixture
def start_main_keyboard_bot(
    docker_compose: DependencyPorts,
    fake_yandex_server: FakeYandexServer,
) -> Callable[..., AbstractAsyncContextManager[MainKeyboardBot]]:
    @asynccontextmanager
    async def start(*, media_delivery_max_retries: str | None = None) -> AsyncIterator[MainKeyboardBot]:
        port = _get_unused_tcp_port()
        clock_port = _get_unused_tcp_port()
        telegram_process = await subprocess.create_subprocess_exec(
            sys.executable,
            str(FUNCTIONAL_DIR / "fake_telegram.py"),
            "--port",
            str(port),
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        telegram = FakeTelegramServer(f"http://127.0.0.1:{port}", telegram_process)
        process: subprocess.Process | None = None
        log_reader: asyncio.Task[None] | None = None

        try:
            await _wait_until_ready(lambda: _http_ready(f"{telegram.base_url}/healthz"), "keyboard Telegram")
            logs: deque[str] = deque(maxlen=1000)
            log_condition = asyncio.Condition()
            process = await subprocess.create_subprocess_exec(
                sys.executable,
                str(FUNCTIONAL_DIR / "main_keyboard_clock_runner.py"),
                "--port",
                str(clock_port),
                "--wall-now",
                "2030-09-18T00:00:00+00:00",
                cwd=ROOT_DIR,
                env=_bot_env(docker_compose)
                | {
                    "TELEGRAM_API_BASE_URL": telegram.base_url,
                    "YANDEX_DISK_API_BASE_URL": f"{fake_yandex_server.base_url}/v1/disk/",
                    "SUBSCRIPTION_BROADCAST_INTERVAL_SECONDS": "0.1",
                    "ADMIN_BROADCAST_INTERVAL_SECONDS": "0.1",
                }
                | (
                    {"MEDIA_DELIVERY_MAX_RETRIES": media_delivery_max_retries}
                    if media_delivery_max_retries is not None
                    else {}
                ),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
            )
            assert process.stdout is not None

            async def drain_logs() -> None:
                assert process is not None and process.stdout is not None
                while line := await process.stdout.readline():
                    async with log_condition:
                        logs.append(line.decode("utf-8", errors="replace"))
                        log_condition.notify_all()

            log_reader = asyncio.create_task(drain_logs())
            await telegram.wait_for_request("getMe")

            yield MainKeyboardBot(telegram, f"http://127.0.0.1:{clock_port}", logs, log_condition, process)
        finally:
            if process is not None:
                if process.returncode is None:
                    process.terminate()
                    try:
                        await asyncio.wait_for(process.wait(), timeout=5)
                    except TimeoutError:
                        process.kill()
                        await process.wait()
                if log_reader is not None:
                    await log_reader

            if telegram_process.returncode is None:
                telegram_process.kill()
            await telegram_process.wait()

    return start


@pytest_asyncio.fixture(scope="session", loop_scope="session")
async def bot_process(
    docker_compose: DependencyPorts,
    fake_telegram_server: FakeTelegramServer,
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
    main_keyboard_clock_url: str,
) -> AsyncIterator[subprocess.Process]:
    env = _bot_env(docker_compose)
    env["TELEGRAM_API_BASE_URL"] = fake_telegram_server.base_url
    env["YANDEX_DISK_API_BASE_URL"] = f"{fake_yandex_server.base_url}/v1/disk/"
    env["STATSD_HOST"] = fake_statsd_server.udp_host
    env["STATSD_PORT"] = str(fake_statsd_server.udp_port)
    env["STATSD_PREFIX"] = "functional"

    process = await subprocess.create_subprocess_exec(
        sys.executable,
        str(FUNCTIONAL_DIR / "main_keyboard_clock_runner.py"),
        "--port",
        main_keyboard_clock_url.rsplit(":", 1)[1],
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        await fake_telegram_server.wait_for_request("getMe", timeout=30)
        yield process
    finally:
        await _terminate_process(process)


@pytest.fixture
def start_functional_bot_process(
    docker_compose: DependencyPorts,
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
) -> FunctionalBotStarter:
    @asynccontextmanager
    async def start(
        *,
        get_chat_responses: dict[int, list[dict[str, Any]]] | None = None,
        block_get_chat: bool = False,
        telegram_proxy_url: str | None = None,
        wait_for_telegram: bool = True,
        capture_output: bool = False,
        media_delivery_max_retries: str | None = None,
    ) -> AsyncIterator[RunningFunctionalBot]:
        telegram_port = _get_unused_tcp_port()
        telegram_process = await subprocess.create_subprocess_exec(
            sys.executable,
            str(FUNCTIONAL_DIR / "fake_telegram.py"),
            "--port",
            str(telegram_port),
            cwd=ROOT_DIR,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        telegram = FakeTelegramServer(f"http://127.0.0.1:{telegram_port}", telegram_process)
        process: subprocess.Process | None = None

        try:
            await _wait_until_ready(lambda: _http_ready(f"{telegram.base_url}/healthz"), "isolated fake Telegram")
            if get_chat_responses is not None:
                await telegram.set_get_chat_responses(get_chat_responses)
            if block_get_chat:
                await telegram.block_method("getChat")

            env = _bot_env(docker_compose)
            env["TELEGRAM_API_BASE_URL"] = telegram.base_url
            env["YANDEX_DISK_API_BASE_URL"] = f"{fake_yandex_server.base_url}/v1/disk/"
            env["STATSD_HOST"] = fake_statsd_server.udp_host
            env["STATSD_PORT"] = str(fake_statsd_server.udp_port)
            env["STATSD_PREFIX"] = "functional-isolated"
            if media_delivery_max_retries is not None:
                env["MEDIA_DELIVERY_MAX_RETRIES"] = media_delivery_max_retries
            if telegram_proxy_url is not None:
                env["TELEGRAM_PROXY_URL"] = telegram_proxy_url

            process = await subprocess.create_subprocess_exec(
                sys.executable,
                str(FUNCTIONAL_DIR / "main_keyboard_clock_runner.py"),
                "--port",
                str(_get_unused_tcp_port()),
                cwd=ROOT_DIR,
                env=env,
                stdout=subprocess.PIPE if capture_output else subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
            )
            if wait_for_telegram:
                await telegram.wait_for_requests("getMe", timeout=30)
            yield RunningFunctionalBot(process=process, telegram=telegram)
        finally:
            if process is not None:
                await _terminate_process(process)
            await _terminate_process(telegram_process)

    return start


@pytest.fixture
def advance_main_keyboard_clock(
    bot_process: subprocess.Process,
    main_keyboard_clock_url: str,
) -> Callable[[float], Awaitable[None]]:
    async def advance(seconds: float) -> None:
        _raise_if_process_exited(bot_process, "bot")
        async with (
            aiohttp.ClientSession() as session,
            session.post(f"{main_keyboard_clock_url}/advance", json={"seconds": seconds}) as response,
        ):
            response.raise_for_status()
            await response.json()

    return advance


@pytest.fixture
async def seeded_subscription_types(
    docker_compose: DependencyPorts,
    bot_process: subprocess.Process,
    fake_telegram_server: FakeTelegramServer,
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
    advance_main_keyboard_clock: Callable[[float], Awaitable[None]],
) -> tuple[FunctionalSubscriptionType, ...]:
    _raise_if_process_exited(bot_process, "bot")
    await fake_telegram_server.reset()
    await fake_yandex_server.reset()
    await fake_statsd_server.reset()
    await _reset_database(docker_compose)
    await _flush_redis(docker_compose)
    await _insert_subscription_types(docker_compose, SEEDED_SUBSCRIPTION_TYPES)
    await advance_main_keyboard_clock(60)
    return SEEDED_SUBSCRIPTION_TYPES


@pytest.fixture
async def user_subscribed_to_morning(
    docker_compose: DependencyPorts,
    seeded_subscription_types: tuple[FunctionalSubscriptionType, ...],
) -> None:
    await _insert_user_subscription(docker_compose, user_id=42, subscription_type_id=1)


@pytest.fixture
async def reset_functional_state(
    bot_process: subprocess.Process,
    reset_dependency_state: Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]],
    advance_main_keyboard_clock: Callable[[float], Awaitable[None]],
) -> Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]]:
    async def reset(subscription_types: tuple[FunctionalSubscriptionType, ...]) -> None:
        _raise_if_process_exited(bot_process, "bot")
        await reset_dependency_state(subscription_types)
        await advance_main_keyboard_clock(60)

    return reset


@pytest.fixture
async def reset_dependency_state(
    docker_compose: DependencyPorts,
    fake_telegram_server: FakeTelegramServer,
    fake_yandex_server: FakeYandexServer,
    fake_statsd_server: FakeStatsDServer,
) -> Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]]:
    async def reset(subscription_types: tuple[FunctionalSubscriptionType, ...]) -> None:
        await fake_telegram_server.reset()
        await fake_yandex_server.reset()
        await fake_statsd_server.reset()
        await _reset_database(docker_compose)
        await _flush_redis(docker_compose)
        await _insert_subscription_types(docker_compose, subscription_types)

    return reset


@pytest.fixture
async def seed_functional_subscription_types(
    docker_compose: DependencyPorts,
) -> Callable[[tuple[FunctionalSubscriptionType, ...]], Awaitable[None]]:
    async def seed(subscription_types: tuple[FunctionalSubscriptionType, ...]) -> None:
        await _insert_subscription_types(docker_compose, subscription_types)

    return seed


@pytest.fixture
async def seed_functional_subscription_folders(
    docker_compose: DependencyPorts,
) -> Callable[[tuple[FunctionalSubscriptionFolder, ...]], Awaitable[None]]:
    async def seed(folders: tuple[FunctionalSubscriptionFolder, ...]) -> None:
        await _insert_subscription_folders(docker_compose, folders)

    return seed


@pytest.fixture
async def create_user_subscription(
    docker_compose: DependencyPorts,
) -> Callable[..., Awaitable[None]]:
    async def create(
        *,
        user_id: int,
        subscription_type_id: int,
        timezone_offset_minutes: int = 420,
        birthday: tuple[int, int] | None = None,
    ) -> None:
        await _insert_user_subscription(
            docker_compose,
            user_id=user_id,
            subscription_type_id=subscription_type_id,
            timezone_offset_minutes=timezone_offset_minutes,
            birthday=birthday,
        )

    return create


@pytest.fixture
async def create_functional_user(
    docker_compose: DependencyPorts,
) -> Callable[..., Awaitable[None]]:
    async def create(
        *,
        user_id: int,
        timezone_offset_minutes: int = 420,
        is_active: bool = True,
        birthday: tuple[int, int] | None = None,
    ) -> None:
        await _insert_user(
            docker_compose,
            user_id=user_id,
            timezone_offset_minutes=timezone_offset_minutes,
            is_active=is_active,
            birthday=birthday,
        )

    return create


@pytest.fixture
async def set_functional_subscription_type_activity(
    docker_compose: DependencyPorts,
) -> Callable[[int, bool], Awaitable[None]]:
    async def set_activity(subscription_type_id: int, is_active: bool) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.execute(
                "UPDATE subscription_types SET is_active = $2, updated_at = now() WHERE id = $1",
                subscription_type_id,
                is_active,
            )
        finally:
            await connection.close()

    return set_activity


@pytest.fixture
async def read_functional_subscription_type(
    docker_compose: DependencyPorts,
) -> Callable[[str], Awaitable[dict[str, Any] | None]]:
    async def read(name: str) -> dict[str, Any] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            row = await connection.fetchrow(
                "SELECT * FROM subscription_types WHERE name = $1",
                name,
            )
            if row is None:
                return None
            result = dict(row)
            result["search_aliases"] = tuple(result["search_aliases"])
            result["weekdays"] = _weekdays_from_mask(result["weekdays"])
            return result
        finally:
            await connection.close()

    return read


@pytest.fixture
async def count_functional_subscription_types(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[int]]:
    async def count() -> int:
        connection = await _create_postgres_connection(docker_compose)
        try:
            return await connection.fetchval("SELECT count(*) FROM subscription_types")
        finally:
            await connection.close()

    return count


@pytest.fixture
async def count_user_subscriptions(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[int]]:
    async def count(user_id: int) -> int:
        connection = await _create_postgres_connection(docker_compose)
        try:
            return await connection.fetchval("SELECT count(*) FROM subscriptions WHERE user_id = $1", user_id)
        finally:
            await connection.close()

    return count


@pytest.fixture
async def read_user_subscription_type_ids(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[tuple[int, ...]]]:
    async def read(user_id: int) -> tuple[int, ...]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT subscription_type_id
                FROM subscriptions
                WHERE user_id = $1
                ORDER BY subscription_type_id
                """,
                user_id,
            )
            return tuple(row["subscription_type_id"] for row in rows)
        finally:
            await connection.close()

    return read


@pytest.fixture
async def set_functional_subscription_folder_members(
    docker_compose: DependencyPorts,
) -> Callable[[int, tuple[int, ...]], Awaitable[None]]:
    async def set_members(folder_id: int, subscription_type_ids: tuple[int, ...]) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            async with connection.transaction():
                await connection.execute(
                    "DELETE FROM subscription_category_folder_members WHERE folder_id = $1",
                    folder_id,
                )
                await connection.executemany(
                    """
                    INSERT INTO subscription_category_folder_members(folder_id, subscription_type_id, created_at)
                    VALUES($1, $2, now())
                    """,
                    [(folder_id, subscription_type_id) for subscription_type_id in subscription_type_ids],
                )
        finally:
            await connection.close()

    return set_members


@pytest.fixture
async def read_functional_subscription_folders(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[tuple[FunctionalSubscriptionFolder, ...]]]:
    async def read() -> tuple[FunctionalSubscriptionFolder, ...]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT
                    folder.id,
                    folder.name,
                    member.subscription_type_id
                FROM subscription_category_folders AS folder
                LEFT JOIN subscription_category_folder_members AS member ON member.folder_id = folder.id
                ORDER BY folder.id, member.subscription_type_id
                """
            )
        finally:
            await connection.close()

        folders: dict[int, FunctionalSubscriptionFolder] = {}
        member_ids: dict[int, list[int]] = {}
        for row in rows:
            folders[row["id"]] = FunctionalSubscriptionFolder(row["id"], row["name"], ())
            if row["subscription_type_id"] is not None:
                member_ids.setdefault(row["id"], []).append(row["subscription_type_id"])

        return tuple(
            FunctionalSubscriptionFolder(folder.id, folder.name, tuple(member_ids.get(folder.id, ())))
            for folder in folders.values()
        )

    return read


@pytest.fixture
async def delete_functional_subscription_folder(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[None]]:
    async def delete(folder_id: int) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.execute("DELETE FROM subscription_category_folders WHERE id = $1", folder_id)
        finally:
            await connection.close()

    return delete


@pytest.fixture
async def create_functional_admin_broadcast(
    docker_compose: DependencyPorts,
) -> Callable[..., Awaitable[int]]:
    async def create(
        *,
        scheduled_local_at: datetime,
        timezone_offset_minutes: int | None = None,
        created_by_user_id: int = 42,
        source_chat_id: int = 42,
        source_message_id: int = 100,
    ) -> int:
        connection = await _create_postgres_connection(docker_compose)
        try:
            return await connection.fetchval(
                """
                INSERT INTO admin_broadcasts(
                    created_by_user_id,
                    source_chat_id,
                    source_message_id,
                    scheduled_local_at,
                    timezone_offset_minutes,
                    status,
                    created_at,
                    updated_at
                )
                VALUES($1, $2, $3, $4, $5, 'scheduled', now(), now())
                RETURNING id
                """,
                created_by_user_id,
                source_chat_id,
                source_message_id,
                scheduled_local_at,
                timezone_offset_minutes,
            )
        finally:
            await connection.close()

    return create


@pytest.fixture
async def set_functional_administrator(
    docker_compose: DependencyPorts,
) -> Callable[..., Awaitable[None]]:
    async def set_administrator(*, user_id: int, enabled: bool = True) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            if enabled:
                await connection.execute(
                    """
                    INSERT INTO administrators(user_id, created_at)
                    VALUES($1, now())
                    ON CONFLICT (user_id) DO NOTHING
                    """,
                    user_id,
                )
            else:
                await connection.execute("DELETE FROM administrators WHERE user_id = $1", user_id)
        finally:
            await connection.close()

    return set_administrator


@pytest.fixture
async def read_admin_broadcast(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[dict[str, Any] | None]]:
    async def read(broadcast_id: int) -> dict[str, Any] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            row = await connection.fetchrow(
                "SELECT * FROM admin_broadcasts WHERE id = $1",
                broadcast_id,
            )
            return dict(row) if row is not None else None
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_category_aliases(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[tuple[str, ...] | None]]:
    async def read(category_id: int) -> tuple[str, ...] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            aliases = await connection.fetchval(
                "SELECT search_aliases FROM subscription_types WHERE id = $1",
                category_id,
            )
            return tuple(aliases) if aliases is not None else None
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_admin_broadcasts(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
    async def read() -> list[dict[str, Any]]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch("SELECT * FROM admin_broadcasts ORDER BY id")
            return [dict(row) for row in rows]
        finally:
            await connection.close()

    return read


@pytest.fixture
async def set_functional_admin_broadcast_recipients(
    docker_compose: DependencyPorts,
) -> Callable[..., Awaitable[None]]:
    async def set_recipients(*, broadcast_id: int, user_ids: tuple[int, ...]) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.executemany(
                """
                INSERT INTO users(id, is_active, created_at)
                VALUES($1, false, $2)
                ON CONFLICT (id) DO NOTHING
                """,
                [(user_id, _database_time()) for user_id in user_ids],
            )
            await connection.executemany(
                """
                INSERT INTO admin_broadcast_recipients(broadcast_id, user_id, created_at)
                VALUES($1, $2, now())
                ON CONFLICT (broadcast_id, user_id) DO NOTHING
                """,
                [(broadcast_id, user_id) for user_id in user_ids],
            )
        finally:
            await connection.close()

    return set_recipients


@pytest.fixture
async def read_admin_broadcast_recipient_ids(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[list[int]]]:
    async def read(broadcast_id: int) -> list[int]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT user_id
                FROM admin_broadcast_recipients
                WHERE broadcast_id = $1
                ORDER BY user_id
                """,
                broadcast_id,
            )
            return [row["user_id"] for row in rows]
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_admin_broadcast_state(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[tuple[str, list[tuple[int, str]]]]]:
    async def read(broadcast_id: int) -> tuple[str, list[tuple[int, str]]]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            status = await connection.fetchval(
                "SELECT status FROM admin_broadcasts WHERE id = $1",
                broadcast_id,
            )
            deliveries = await connection.fetch(
                """
                SELECT user_id, status
                FROM admin_broadcast_deliveries
                WHERE broadcast_id = $1
                ORDER BY user_id
                """,
                broadcast_id,
            )
            return status, [(row["user_id"], row["status"]) for row in deliveries]
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_user_state(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[tuple[int, bool] | None]]:
    async def read(user_id: int) -> tuple[int, bool] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            row = await connection.fetchrow(
                "SELECT timezone_offset_minutes, is_active FROM users WHERE id = $1",
                user_id,
            )
            if row is None:
                return None
            return row["timezone_offset_minutes"], row["is_active"]
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_user_birthday_state(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[tuple[int | None, int | None, str | None] | None]]:
    async def read(user_id: int) -> tuple[int | None, int | None, str | None] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            row = await connection.fetchrow(
                "SELECT birth_month, birth_day, birthdate_source FROM users WHERE id = $1",
                user_id,
            )
            if row is None:
                return None

            return row["birth_month"], row["birth_day"], row["birthdate_source"]
        finally:
            await connection.close()

    return read


@pytest.fixture
def wait_for_user_birthday_state(
    read_user_birthday_state: Callable[[int], Awaitable[tuple[int | None, int | None, str | None] | None]],
) -> Callable[[int, tuple[int | None, int | None, str | None]], Awaitable[None]]:
    async def wait(user_id: int, expected: tuple[int | None, int | None, str | None]) -> None:
        deadline = asyncio.get_running_loop().time() + 10
        while asyncio.get_running_loop().time() < deadline:
            if await read_user_birthday_state(user_id) == expected:
                return
            await asyncio.sleep(0.05)

        raise TimeoutError(f"User {user_id} birthday did not become {expected!r}")

    return wait


@pytest.fixture
async def set_user_birthday_state(
    docker_compose: DependencyPorts,
) -> Callable[[int, tuple[int, int] | None, str | None], Awaitable[None]]:
    async def set_birthday(
        user_id: int,
        birthday: tuple[int, int] | None,
        source: str | None,
    ) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.execute(
                """
                INSERT INTO users(id, birth_month, birth_day, birthdate_source, created_at)
                VALUES($1, $2, $3, $4, now())
                ON CONFLICT (id) DO UPDATE
                SET birth_month = EXCLUDED.birth_month,
                    birth_day = EXCLUDED.birth_day,
                    birthdate_source = EXCLUDED.birthdate_source
                """,
                user_id,
                birthday[0] if birthday is not None else None,
                birthday[1] if birthday is not None else None,
                source,
            )
        finally:
            await connection.close()

    return set_birthday


@pytest.fixture
async def seed_birthday_sync_users(
    docker_compose: DependencyPorts,
) -> Callable[[list[tuple[int, int, bool, tuple[int, int] | None, str | None]]], Awaitable[None]]:
    async def seed(users: list[tuple[int, int, bool, tuple[int, int] | None, str | None]]) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.executemany(
                """
                INSERT INTO users(
                    id,
                    timezone_offset_minutes,
                    is_active,
                    birth_month,
                    birth_day,
                    birthdate_source,
                    created_at
                )
                VALUES($1, $2, $3, $4, $5, $6, now())
                ON CONFLICT (id) DO UPDATE
                SET timezone_offset_minutes = EXCLUDED.timezone_offset_minutes,
                    is_active = EXCLUDED.is_active,
                    birth_month = EXCLUDED.birth_month,
                    birth_day = EXCLUDED.birth_day,
                    birthdate_source = EXCLUDED.birthdate_source
                """,
                [
                    (
                        user_id,
                        timezone_offset_minutes,
                        is_active,
                        birthday[0] if birthday is not None else None,
                        birthday[1] if birthday is not None else None,
                        source,
                    )
                    for user_id, timezone_offset_minutes, is_active, birthday, source in users
                ],
            )
        finally:
            await connection.close()

    return seed


@pytest.fixture
async def read_birthday_sync_users(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[dict[int, tuple[int, bool, int | None, int | None, str | None]]]]:
    async def read() -> dict[int, tuple[int, bool, int | None, int | None, str | None]]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT id, timezone_offset_minutes, is_active, birth_month, birth_day, birthdate_source
                FROM users
                ORDER BY id
                """
            )
            return {
                row["id"]: (
                    row["timezone_offset_minutes"],
                    row["is_active"],
                    row["birth_month"],
                    row["birth_day"],
                    row["birthdate_source"],
                )
                for row in rows
            }
        finally:
            await connection.close()

    return read


@pytest.fixture
def redis_key_exists(docker_compose: DependencyPorts) -> Callable[[str], Awaitable[bool]]:
    async def exists(key: str) -> bool:
        client = redis.from_url(
            f"redis://{REDIS_ENV['REDIS_HOST']}:{docker_compose.redis}",
            username=REDIS_ENV["REDIS_USERNAME"],
            password=REDIS_ENV["REDIS_PASSWORD"],
        )
        try:
            return bool(await client.exists(key))
        finally:
            await client.aclose()

    return exists


@pytest.fixture
async def read_user_timezone_offset(
    docker_compose: DependencyPorts,
) -> Callable[[int], Awaitable[int | None]]:
    async def read(user_id: int) -> int | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            return await connection.fetchval(
                "SELECT timezone_offset_minutes FROM users WHERE id = $1",
                user_id,
            )
        finally:
            await connection.close()

    return read


@pytest.fixture
async def set_functional_category_media_file_ids(
    docker_compose: DependencyPorts,
) -> Callable[[dict[str, str | None]], Awaitable[None]]:
    async def set_file_ids(file_ids_by_path: dict[str, str | None]) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            await connection.executemany(
                """
                UPDATE category_media
                SET telegram_file_id = $2,
                    telegram_file_unique_id = CASE WHEN $2::text IS NULL THEN NULL ELSE 'unique:' || $2 END,
                    materialized_at = CASE WHEN $2::text IS NULL THEN NULL ELSE now() END,
                    updated_at = now()
                WHERE source_path = $1
                """,
                list(file_ids_by_path.items()),
            )
        finally:
            await connection.close()

    return set_file_ids


@pytest.fixture
async def set_functional_media_search_aliases(
    docker_compose: DependencyPorts,
) -> Callable[[dict[str, tuple[str, ...]]], Awaitable[None]]:
    async def set_aliases(aliases_by_path: dict[str, tuple[str, ...]]) -> None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            async with connection.transaction():
                rows = await connection.fetch(
                    "SELECT id, source_path FROM category_media WHERE source_path = ANY($1::text[])",
                    list(aliases_by_path),
                )
                media_ids_by_path = {row["source_path"]: row["id"] for row in rows}
                missing_paths = set(aliases_by_path) - media_ids_by_path.keys()
                if missing_paths:
                    raise AssertionError(f"Media not found for aliases: {sorted(missing_paths)}")

                for source_path, aliases in aliases_by_path.items():
                    media_id = media_ids_by_path[source_path]
                    await connection.execute("DELETE FROM media_search_aliases WHERE media_id = $1", media_id)
                    await connection.executemany(
                        """
                        INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias)
                        VALUES ($1, $2, $3, $4)
                        """,
                        [
                            (media_id, position, alias, normalize_search_term(alias))
                            for position, alias in enumerate(aliases)
                        ],
                    )
        finally:
            await connection.close()

    return set_aliases


@pytest.fixture
async def read_functional_media_search_aliases(
    docker_compose: DependencyPorts,
) -> Callable[[str], Awaitable[tuple[str, ...] | None]]:
    async def read(source_path: str) -> tuple[str, ...] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT aliases.alias
                FROM category_media AS media
                LEFT JOIN media_search_aliases AS aliases ON aliases.media_id = media.id
                WHERE media.source_path = $1
                ORDER BY aliases.position
                """,
                source_path,
            )
            if not rows:
                return None
            return tuple(row["alias"] for row in rows if row["alias"] is not None)
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_functional_media_alias_enrichment_jobs(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[list[dict[str, Any]]]]:
    async def read() -> list[dict[str, Any]]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT
                    media.source_path,
                    jobs.source_revision,
                    jobs.status::text,
                    jobs.attempt_count,
                    jobs.retry_count,
                    jobs.model,
                    jobs.prompt_sha256,
                    jobs.result_class
                FROM media_alias_enrichment_jobs AS jobs
                JOIN category_media AS media ON media.id = jobs.media_id
                ORDER BY media.source_path
                """
            )
            return [dict(row) for row in rows]
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_functional_category_media_states(
    docker_compose: DependencyPorts,
) -> Callable[[], Awaitable[dict[str, tuple[str, str | None]]]]:
    async def read() -> dict[str, tuple[str, str | None]]:
        connection = await _create_postgres_connection(docker_compose)
        try:
            rows = await connection.fetch(
                """
                SELECT source_path, status, telegram_file_id
                FROM category_media
                ORDER BY source_path
                """
            )
            return {row["source_path"]: (row["status"], row["telegram_file_id"]) for row in rows}
        finally:
            await connection.close()

    return read


@pytest.fixture
async def read_functional_user_media_cycle(
    docker_compose: DependencyPorts,
) -> Callable[[int, int], Awaitable[tuple[str | None, dict[str, str]] | None]]:
    async def read(user_id: int, subscription_type_id: int) -> tuple[str | None, dict[str, str]] | None:
        connection = await _create_postgres_connection(docker_compose)
        try:
            state = await connection.fetchrow(
                """
                SELECT last_media.source_path AS last_media_path
                FROM user_media_cycle_states AS state
                LEFT JOIN category_media AS last_media ON last_media.id = state.last_media_id
                WHERE state.user_id = $1 AND state.subscription_type_id = $2
                """,
                user_id,
                subscription_type_id,
            )
            if state is None:
                return None
            entries = await connection.fetch(
                """
                SELECT media.source_path,
                       CASE WHEN entry.reservation_token IS NULL THEN 'shown' ELSE 'reserved' END AS entry_status
                FROM user_media_cycle_entries AS entry
                JOIN category_media AS media ON media.id = entry.media_id
                WHERE entry.user_id = $1 AND entry.subscription_type_id = $2
                ORDER BY media.source_path
                """,
                user_id,
                subscription_type_id,
            )
            return state["last_media_path"], {row["source_path"]: row["entry_status"] for row in entries}
        finally:
            await connection.close()

    return read


@pytest.fixture
def run_subscription_broadcasts_at(
    docker_compose: DependencyPorts,
    fake_telegram_server: FakeTelegramServer,
    fake_yandex_server: FakeYandexServer,
) -> Callable[[datetime], Awaitable[int]]:
    async def run(now: datetime) -> int:
        connect_yandex(
            BOT_ENV["YANDEX_DISK_TOKEN"],
            api_base_url=f"{fake_yandex_server.base_url}/v1/disk/",
        )
        async with (
            connect_postgres(
                username=POSTGRES_ENV["POSTGRES_USER"],
                password=POSTGRES_ENV["POSTGRES_PASSWORD"],
                database=POSTGRES_ENV["POSTGRES_DB"],
                port=docker_compose.postgres,
                host=POSTGRES_ENV["POSTGRES_HOST"],
            ),
            connect_redis(
                username=REDIS_ENV["REDIS_USERNAME"],
                password=REDIS_ENV["REDIS_PASSWORD"],
                port=docker_compose.redis,
                host=REDIS_ENV["REDIS_HOST"],
            ),
        ):
            bot: Bot = create_bot(
                BOT_ENV["TELEGRAM_BOT_TOKEN"],
                api_base_url=fake_telegram_server.base_url,
            )
            try:
                return await run_due_subscription_broadcasts(bot, now=now)
            finally:
                await bot.session.close()

    return run


@pytest.fixture
def synchronize_functional_media_catalog(
    docker_compose: DependencyPorts,
    fake_yandex_server: FakeYandexServer,
) -> Callable[[], Awaitable[MediaSyncSummary]]:
    async def run() -> MediaSyncSummary:
        connect_yandex(
            BOT_ENV["YANDEX_DISK_TOKEN"],
            api_base_url=f"{fake_yandex_server.base_url}/v1/disk/",
        )
        async with (
            connect_postgres(
                username=POSTGRES_ENV["POSTGRES_USER"],
                password=POSTGRES_ENV["POSTGRES_PASSWORD"],
                database=POSTGRES_ENV["POSTGRES_DB"],
                port=docker_compose.postgres,
                host=POSTGRES_ENV["POSTGRES_HOST"],
            ),
            connect_redis(
                username=REDIS_ENV["REDIS_USERNAME"],
                password=REDIS_ENV["REDIS_PASSWORD"],
                port=docker_compose.redis,
                host=REDIS_ENV["REDIS_HOST"],
            ),
        ):
            return await synchronize_media_catalog()

    return run


@pytest.fixture
def run_admin_broadcasts_at(
    docker_compose: DependencyPorts,
    fake_telegram_server: FakeTelegramServer,
) -> Callable[[datetime], Awaitable[int]]:
    async def run(now: datetime) -> int:
        async with connect_postgres(
            username=POSTGRES_ENV["POSTGRES_USER"],
            password=POSTGRES_ENV["POSTGRES_PASSWORD"],
            database=POSTGRES_ENV["POSTGRES_DB"],
            port=docker_compose.postgres,
            host=POSTGRES_ENV["POSTGRES_HOST"],
        ):
            bot: Bot = create_bot(
                BOT_ENV["TELEGRAM_BOT_TOKEN"],
                api_base_url=fake_telegram_server.base_url,
            )
            try:
                return await run_due_admin_broadcasts(bot, now=now)
            finally:
                await bot.session.close()

    return run


def _bot_env(dependency_ports: DependencyPorts) -> dict[str, str]:
    env = os.environ.copy()
    env.pop("TELEGRAM_PROXY_URL", None)
    env.update(BOT_ENV)
    env["POSTGRES_PORT"] = str(dependency_ports.postgres)
    env["REDIS_PORT"] = str(dependency_ports.redis)

    return env


async def _reset_database(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.execute(
            """
            TRUNCATE
                subscription_category_folder_members,
                subscription_category_folders,
                user_media_cycle_entries,
                user_media_cycle_states,
                media_alias_enrichment_jobs,
                media_search_aliases,
                category_media,
                admin_broadcast_deliveries,
                admin_broadcast_recipients,
                admin_broadcasts,
                administrators,
                subscriptions,
                users,
                subscription_types
            RESTART IDENTITY CASCADE
            """
        )
    finally:
        await connection.close()


async def _prepare_legacy_schema(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.execute(
            """
            CREATE TABLE users (
                id BIGINT PRIMARY KEY,
                created_at TIME WITH TIME ZONE NOT NULL
            );
            CREATE TABLE subscription_types (
                id BIGSERIAL PRIMARY KEY,
                name VARCHAR NOT NULL UNIQUE,
                time TIME WITH TIME ZONE NOT NULL,
                s3_directory_path VARCHAR NOT NULL,
                created_at TIME WITH TIME ZONE NOT NULL,
                updated_at TIME WITH TIME ZONE NOT NULL
            );
            CREATE TABLE subscriptions (
                id BIGSERIAL PRIMARY KEY,
                subscription_type_id BIGINT NOT NULL REFERENCES subscription_types(id),
                user_id BIGINT NOT NULL REFERENCES users(id),
                created_at TIME WITH TIME ZONE NOT NULL
            );
            CREATE INDEX subscriptions_user_id_idx ON subscriptions(user_id);
            """
        )
        await connection.execute(
            "INSERT INTO users(id, created_at) VALUES($1, $2)",
            1,
            _database_time(),
        )
        await connection.execute(
            """
            INSERT INTO subscription_types(name, time, s3_directory_path, created_at, updated_at)
            VALUES($1, $2, $3, $4, $4)
            """,
            "/migration-probe",
            time(10, 0, tzinfo=UTC),
            "migration-probe",
            _database_time(),
        )
    finally:
        await connection.close()


async def _prepare_pre_weekdays_rows(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.execute(
            """
            INSERT INTO subscription_types(name, time, s3_directory_path, created_at, updated_at)
            VALUES('/migration-null-schedule-probe', NULL, 'migration-null-schedule-probe', now(), now())
            """
        )
    finally:
        await connection.close()


async def _prepare_pre_folder_rows(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        category_id = await connection.fetchval("SELECT id FROM subscription_types WHERE name = '/migration-probe'")
        await connection.execute(
            """
            INSERT INTO users(id, created_at)
            VALUES(99, now())
            ON CONFLICT (id) DO NOTHING
            """
        )
        await connection.executemany(
            """
            INSERT INTO subscriptions(user_id, subscription_type_id, created_at)
            VALUES(99, $1, now())
            """,
            [(category_id,), (category_id,)],
        )
    finally:
        await connection.close()


async def _assert_subscription_duplicates_deduplicated(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(
            await connection.fetchval("SELECT count(*) FROM subscriptions WHERE user_id = 99"),
            equal_to(1),
        )
        await connection.execute("DELETE FROM subscriptions WHERE user_id = 99")
        await connection.execute("DELETE FROM users WHERE id = 99")
    finally:
        await connection.close()


async def _assert_schema_migrated(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(
            await connection.fetchval(
                """
                SELECT data_type
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'subscription_types'
                  AND column_name = 'time'
                """
            ),
            equal_to("time without time zone"),
        )
        assert_that(
            await connection.fetchval("SELECT time FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(time(10, 0)),
        )
        assert_that(
            await connection.fetchval("SELECT weekdays FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(127),
        )
        schedule_row = await connection.fetchrow(
            """
            SELECT schedule_kind, annual_month, annual_day
            FROM subscription_types
            WHERE name = '/migration-probe'
            """
        )
        assert schedule_row is not None
        assert_that(dict(schedule_row), equal_to({"schedule_kind": "weekly", "annual_month": None, "annual_day": None}))
        birthday_row = await connection.fetchrow(
            "SELECT birth_month, birth_day, birthdate_source FROM users WHERE id = 1"
        )
        assert birthday_row is not None
        assert_that(
            dict(birthday_row),
            equal_to({"birth_month": None, "birth_day": None, "birthdate_source": None}),
        )
        assert_that(
            [
                row["enumlabel"]
                for row in await connection.fetch(
                    """
                    SELECT enum.enumlabel
                    FROM pg_enum AS enum
                    JOIN pg_type AS type ON type.oid = enum.enumtypid
                    WHERE type.typname = 'subscription_schedule_kind'
                    ORDER BY enum.enumsortorder
                    """
                )
            ],
            equal_to(["weekly", "annual_date", "annual_birthday"]),
        )
        assert_that(
            [
                row["enumlabel"]
                for row in await connection.fetch(
                    """
                    SELECT enum.enumlabel
                    FROM pg_enum AS enum
                    JOIN pg_type AS type ON type.oid = enum.enumtypid
                    WHERE type.typname = 'user_birthday_source'
                    ORDER BY enum.enumsortorder
                    """
                )
            ],
            equal_to(["telegram", "manual"]),
        )
        assert_that(
            await connection.fetchval(
                "SELECT weekdays FROM subscription_types WHERE name = '/migration-null-schedule-probe'"
            ),
            equal_to(127),
        )
        assert_that(
            await connection.fetchval(
                """
                SELECT is_nullable
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'subscription_types'
                  AND column_name = 'time'
                """
            ),
            equal_to("YES"),
        )
        await connection.execute("DELETE FROM subscription_types WHERE name = '/migration-null-time-probe'")
        assert_that(
            await connection.fetchval(
                """
                INSERT INTO subscription_types(name, time, s3_directory_path, created_at, updated_at)
                VALUES('/migration-null-time-probe', NULL, 'migration-null-time-probe', now(), now())
                RETURNING time
                """
            ),
            none(),
        )
        await connection.execute("DELETE FROM subscription_types WHERE name = '/migration-null-time-probe'")
        assert_that(
            await connection.fetchval("SELECT timezone_offset_minutes FROM users WHERE id = 1"),
            equal_to(420),
        )
        assert_that(await connection.fetchval("SELECT is_active FROM users WHERE id = 1"), is_(True))
        assert_that(
            await connection.fetchval("SELECT search_aliases FROM subscription_types WHERE name = '/migration-probe'"),
            empty(),
        )
        assert_that(
            await connection.fetchval("SELECT is_active FROM subscription_types WHERE name = '/migration-probe'"),
            is_(True),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('subscription_category_folders')"),
            equal_to("subscription_category_folders"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('subscription_category_folder_members')"),
            equal_to("subscription_category_folder_members"),
        )
        await connection.execute("DELETE FROM subscription_category_folders WHERE name LIKE 'migration-folder-%'")
        first_folder_id = await connection.fetchval(
            """
            INSERT INTO subscription_category_folders(name)
            VALUES('migration-folder-first')
            RETURNING id
            """
        )
        second_folder_id = await connection.fetchval(
            """
            INSERT INTO subscription_category_folders(name)
            VALUES('migration-folder-second')
            RETURNING id
            """
        )
        migration_category_id = await connection.fetchval(
            "SELECT id FROM subscription_types WHERE name = '/migration-probe'"
        )
        await connection.execute(
            """
            INSERT INTO subscription_category_folder_members(folder_id, subscription_type_id)
            VALUES($1, $2)
            """,
            first_folder_id,
            migration_category_id,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                """
                INSERT INTO subscription_category_folder_members(folder_id, subscription_type_id)
                VALUES($1, $2)
                """,
                second_folder_id,
                migration_category_id,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute("INSERT INTO subscription_category_folders(name) VALUES('   ')")
        with pytest.raises(asyncpg.RestrictViolationError):
            await connection.execute("DELETE FROM subscription_types WHERE id = $1", migration_category_id)
        await connection.execute("DELETE FROM subscription_category_folders WHERE id = $1", first_folder_id)
        assert_that(
            await connection.fetchval(
                "SELECT count(*) FROM subscription_category_folder_members WHERE subscription_type_id = $1",
                migration_category_id,
            ),
            equal_to(0),
        )
        await connection.execute("DELETE FROM subscription_category_folders WHERE id = $1", second_folder_id)
        await connection.execute(
            "DELETE FROM subscriptions WHERE user_id = 1 AND subscription_type_id = $1",
            migration_category_id,
        )
        await connection.execute(
            """
            INSERT INTO subscriptions(user_id, subscription_type_id, created_at)
            VALUES(1, $1, now())
            """,
            migration_category_id,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                """
                INSERT INTO subscriptions(user_id, subscription_type_id, created_at)
                VALUES(1, $1, now())
                """,
                migration_category_id,
            )
        await connection.execute(
            "DELETE FROM subscriptions WHERE user_id = 1 AND subscription_type_id = $1",
            migration_category_id,
        )
        assert_that(
            await connection.fetchval(
                """
                SELECT is_nullable
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'subscription_types'
                  AND column_name = 'is_active'
                """
            ),
            equal_to("NO"),
        )
        await connection.execute("DELETE FROM subscription_types WHERE name = '/migration-default-probe'")
        default_row = await connection.fetchrow(
            """
            INSERT INTO subscription_types(name, time, s3_directory_path, created_at, updated_at)
            VALUES('/migration-default-probe', '11:00', 'migration-default-probe', now(), now())
            RETURNING is_active, weekdays, schedule_kind
            """
        )
        assert default_row is not None
        assert_that(default_row["is_active"], is_(False))
        assert_that(default_row["weekdays"], equal_to(127))
        assert_that(default_row["schedule_kind"], equal_to("weekly"))
        await connection.execute("DELETE FROM subscription_types WHERE name = '/migration-annual-probe'")
        annual_row = await connection.fetchrow(
            """
            INSERT INTO subscription_types(
                name,
                time,
                schedule_kind,
                annual_month,
                annual_day,
                s3_directory_path,
                created_at,
                updated_at
            )
            VALUES('/migration-annual-probe', '10:00', 'annual_date', 2, 29, 'annual', now(), now())
            RETURNING schedule_kind, annual_month, annual_day
            """
        )
        assert annual_row is not None
        assert_that(
            dict(annual_row),
            equal_to({"schedule_kind": "annual_date", "annual_month": 2, "annual_day": 29}),
        )
        await connection.execute("DELETE FROM subscription_types WHERE name = '/migration-annual-probe'")
        with pytest.raises(asyncpg.InvalidTextRepresentationError):
            await connection.execute(
                """
                INSERT INTO subscription_types(
                    name,
                    time,
                    schedule_kind,
                    s3_directory_path,
                    created_at,
                    updated_at
                )
                VALUES('/migration-invalid-schedule-kind-probe', '10:00', 'unknown', 'invalid', now(), now())
                """
            )
        for schedule_kind, month, day in (
            ("annual_date", None, None),
            ("annual_date", 4, 31),
            ("weekly", 1, 1),
            ("annual_birthday", 1, 1),
        ):
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    """
                    INSERT INTO subscription_types(
                        name,
                        time,
                        schedule_kind,
                        annual_month,
                        annual_day,
                        s3_directory_path,
                        created_at,
                        updated_at
                    )
                    VALUES('/migration-invalid-annual-probe', '10:00', $1, $2, $3, 'invalid', now(), now())
                    """,
                    schedule_kind,
                    month,
                    day,
                )
        await connection.execute("DELETE FROM users WHERE id = 2")
        await connection.execute(
            """
            INSERT INTO users(id, birth_month, birth_day, birthdate_source, created_at)
            VALUES(2, 2, 29, 'manual', now())
            """
        )
        with pytest.raises(asyncpg.InvalidTextRepresentationError):
            await connection.execute(
                """
                INSERT INTO users(id, birth_month, birth_day, birthdate_source, created_at)
                VALUES(3, 1, 1, 'unknown', now())
                """
            )
        for month, day, source in ((2, 30, "manual"), (2, 29, None), (None, None, "telegram")):
            with pytest.raises(asyncpg.CheckViolationError):
                await connection.execute(
                    """
                    INSERT INTO users(id, birth_month, birth_day, birthdate_source, created_at)
                    VALUES(3, $1, $2, $3, now())
                    """,
                    month,
                    day,
                    source,
                )
        await connection.execute("DELETE FROM users WHERE id IN (2, 3)")
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO subscription_types(name, time, weekdays, s3_directory_path, created_at, updated_at)
                VALUES('/migration-invalid-weekdays-probe', '11:00', 0, 'invalid-weekdays', now(), now())
                """
            )
        assert_that(await connection.fetchval("SELECT to_regclass('administrators')"), equal_to("administrators"))
        assert_that(
            await connection.fetchval("SELECT to_regclass('admin_broadcasts')"),
            equal_to("admin_broadcasts"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('admin_broadcast_recipients')"),
            equal_to("admin_broadcast_recipients"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('admin_broadcast_deliveries')"),
            equal_to("admin_broadcast_deliveries"),
        )
        assert_that(int(await connection.fetchval("SHOW server_version_num")), greater_than_or_equal_to(180000))
        assert_that(
            await connection.fetchval("SELECT to_regclass('category_media')"),
            equal_to("category_media"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('media_search_aliases')"),
            equal_to("media_search_aliases"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('media_alias_enrichment_jobs')"),
            equal_to("media_alias_enrichment_jobs"),
        )
        assert_that(
            [
                row["enumlabel"]
                for row in await connection.fetch(
                    """
                    SELECT enum.enumlabel
                    FROM pg_enum AS enum
                    JOIN pg_type AS type ON type.oid = enum.enumtypid
                    WHERE type.typname = 'media_alias_enrichment_job_status'
                    ORDER BY enum.enumsortorder
                    """
                )
            ],
            equal_to(["pending", "processing", "retry", "succeeded", "failed", "obsolete"]),
        )
        for index_name in (
            "media_alias_enrichment_jobs_available_idx",
            "media_alias_enrichment_jobs_processing_lease_idx",
            "media_alias_enrichment_jobs_status_idx",
        ):
            assert_that(
                await connection.fetchval("SELECT to_regclass($1)", index_name),
                equal_to(index_name),
            )
        assert_that(
            await connection.fetchval("SELECT extname FROM pg_extension WHERE extname = 'pg_trgm'"),
            equal_to("pg_trgm"),
        )
        assert_that(
            await connection.fetchval(
                "SELECT indexdef FROM pg_indexes WHERE indexname = 'media_search_aliases_normalized_trgm_idx'"
            ),
            contains_string("USING gin (normalized_alias gin_trgm_ops)"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('user_media_cycle_states')"),
            equal_to("user_media_cycle_states"),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('user_media_cycle_entries')"),
            equal_to("user_media_cycle_entries"),
        )
        assert_that(
            await connection.fetchval(
                """
                SELECT attgenerated
                FROM pg_attribute
                WHERE attrelid = 'category_media'::regclass
                  AND attname = 'status'
                """
            ),
            equal_to(b"v"),
        )
        assert_that(
            await connection.fetchval(
                """
                INSERT INTO category_media(
                    subscription_type_id,
                    source_path,
                    source_revision,
                    name,
                    mime_type,
                    telegram_media_type,
                    last_seen_at
                )
                SELECT id, 'migration-probe/video.mp4', 'sha256:migration-video',
                       'video.mp4', 'video/mp4', 'video', now()
                FROM subscription_types
                WHERE name = '/migration-probe'
                RETURNING telegram_media_type
                """
            ),
            equal_to("video"),
        )
        media_id = await connection.fetchval(
            "SELECT id FROM category_media WHERE source_path = 'migration-probe/video.mp4'"
        )
        await connection.execute(
            """
            INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias)
            VALUES($1, 0, 'Сонный кот', 'сонный кот')
            """,
            media_id,
        )
        prompt_sha256 = "a" * 64
        await connection.execute(
            """
            INSERT INTO media_alias_enrichment_jobs(media_id, source_revision, model, prompt_sha256)
            VALUES($1, 'sha256:migration-video', 'gemma3:12b', $2)
            """,
            media_id,
            prompt_sha256,
        )
        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                """
                INSERT INTO media_alias_enrichment_jobs(media_id, source_revision, model, prompt_sha256)
                VALUES($1, 'sha256:migration-video', 'gemma3:12b', $2)
                """,
                media_id,
                prompt_sha256,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO media_alias_enrichment_jobs(media_id, source_revision, status)
                VALUES($1, 'sha256:invalid-job', 'processing')
                """,
                media_id,
            )
        with pytest.raises(asyncpg.InvalidTextRepresentationError):
            await connection.execute(
                """
                INSERT INTO media_alias_enrichment_jobs(media_id, source_revision, status)
                VALUES($1, 'sha256:invalid-status', 'unknown')
                """,
                media_id,
            )
        with pytest.raises(asyncpg.UniqueViolationError):
            await connection.execute(
                """
                INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias)
                VALUES($1, 1, 'СОННЫЙ КОТ', 'сонный кот')
                """,
                media_id,
            )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO media_search_aliases(media_id, position, alias, normalized_alias)
                VALUES($1, 1, ' ', ' ')
                """,
                media_id,
            )
        await connection.execute("DELETE FROM category_media WHERE source_path = 'migration-probe/video.mp4'")
        assert_that(
            await connection.fetchval("SELECT count(*) FROM media_search_aliases WHERE media_id = $1", media_id),
            equal_to(0),
        )
        assert_that(
            await connection.fetchval("SELECT count(*) FROM media_alias_enrichment_jobs WHERE media_id = $1", media_id),
            equal_to(0),
        )
        with pytest.raises(asyncpg.CheckViolationError):
            await connection.execute(
                """
                INSERT INTO category_media(
                    subscription_type_id,
                    source_path,
                    source_revision,
                    name,
                    mime_type,
                    telegram_media_type,
                    last_seen_at
                )
                SELECT id, 'migration-probe/file.bin', 'sha256:migration-file', 'file.bin',
                       'application/octet-stream', 'document', now()
                FROM subscription_types
                WHERE name = '/migration-probe'
                """
            )
    finally:
        await connection.close()


async def _assert_weekdays_column_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(
            await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'subscription_types'
                      AND column_name = 'weekdays'
                )
                """
            ),
            is_(False),
        )
        assert_that(
            await connection.fetchval(
                "SELECT count(*) FROM subscription_types WHERE name = '/migration-null-schedule-probe'"
            ),
            equal_to(1),
        )
        await connection.execute(
            "UPDATE subscription_types SET time = '12:00' WHERE name = '/migration-null-schedule-probe'"
        )
    finally:
        await connection.close()


async def _assert_annual_schedule_columns_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        for table_name, column_name in (
            ("subscription_types", "schedule_kind"),
            ("subscription_types", "annual_month"),
            ("subscription_types", "annual_day"),
            ("users", "birth_month"),
            ("users", "birth_day"),
            ("users", "birthdate_source"),
        ):
            assert_that(
                await connection.fetchval(
                    """
                    SELECT EXISTS (
                        SELECT 1
                        FROM information_schema.columns
                        WHERE table_schema = current_schema()
                          AND table_name = $1
                          AND column_name = $2
                    )
                    """,
                    table_name,
                    column_name,
                ),
                is_(False),
            )
        assert_that(
            await connection.fetchval("SELECT count(*) FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(1),
        )
        for type_name in ("subscription_schedule_kind", "user_birthday_source"):
            assert_that(
                await connection.fetchval("SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = $1)", type_name),
                is_(False),
            )
    finally:
        await connection.close()


async def _assert_subscription_category_folders_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(await connection.fetchval("SELECT to_regclass('subscription_category_folders')"), none())
        assert_that(
            await connection.fetchval("SELECT to_regclass('subscription_category_folder_members')"),
            none(),
        )
        assert_that(
            await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM pg_constraint
                    WHERE conname = 'subscriptions_user_type_key'
                )
                """
            ),
            is_(False),
        )
        assert_that(
            await connection.fetchval("SELECT count(*) FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(1),
        )
    finally:
        await connection.close()


async def _assert_media_search_aliases_table_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(await connection.fetchval("SELECT to_regclass('media_search_aliases')"), none())
        assert_that(await connection.fetchval("SELECT to_regclass('category_media')"), equal_to("category_media"))
    finally:
        await connection.close()


async def _assert_media_alias_enrichment_jobs_table_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(await connection.fetchval("SELECT to_regclass('media_alias_enrichment_jobs')"), none())
        assert_that(
            await connection.fetchval(
                "SELECT EXISTS (SELECT 1 FROM pg_type WHERE typname = 'media_alias_enrichment_job_status')"
            ),
            is_(False),
        )
        assert_that(
            await connection.fetchval("SELECT to_regclass('media_search_aliases')"), equal_to("media_search_aliases")
        )
    finally:
        await connection.close()


async def _assert_category_media_table_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(await connection.fetchval("SELECT to_regclass('category_media')"), none())
        assert_that(await connection.fetchval("SELECT to_regclass('user_media_cycle_states')"), none())
        assert_that(await connection.fetchval("SELECT to_regclass('user_media_cycle_entries')"), none())
        assert_that(
            await connection.fetchval(
                """
                SELECT is_nullable
                FROM information_schema.columns
                WHERE table_schema = current_schema()
                  AND table_name = 'subscription_types'
                  AND column_name = 'time'
                """
            ),
            equal_to("NO"),
        )
        assert_that(
            await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'subscription_types'
                      AND column_name = 'is_active'
                )
                """
            ),
            is_(False),
        )
        assert_that(
            await connection.fetchval("SELECT count(*) FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(1),
        )
    finally:
        await connection.close()


async def _assert_category_aliases_column_absent(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        assert_that(
            await connection.fetchval(
                """
                SELECT EXISTS (
                    SELECT 1
                    FROM information_schema.columns
                    WHERE table_schema = current_schema()
                      AND table_name = 'subscription_types'
                      AND column_name = 'search_aliases'
                )
                """
            ),
            is_(False),
        )
        assert_that(
            await connection.fetchval("SELECT count(*) FROM subscription_types WHERE name = '/migration-probe'"),
            equal_to(1),
        )
    finally:
        await connection.close()


async def _insert_subscription_types(
    dependency_ports: DependencyPorts,
    subscription_types: tuple[FunctionalSubscriptionType, ...],
) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.executemany(
            """
            INSERT INTO subscription_types(
                id,
                name,
                time,
                weekdays,
                schedule_kind,
                annual_month,
                annual_day,
                s3_directory_path,
                search_aliases,
                is_active,
                created_at,
                updated_at
            )
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $11)
            """,
            [
                (
                    subscription.id,
                    subscription.name,
                    subscription.send_time,
                    _weekdays_mask(subscription.weekdays),
                    subscription.schedule_kind,
                    subscription.annual_date[0] if subscription.annual_date is not None else None,
                    subscription.annual_date[1] if subscription.annual_date is not None else None,
                    subscription.s3_directory_path,
                    list(subscription.search_aliases),
                    subscription.is_active,
                    _database_time(),
                )
                for subscription in subscription_types
            ],
        )
        await connection.execute(
            """
            SELECT setval(
                pg_get_serial_sequence('subscription_types', 'id'),
                COALESCE(max(id), 1),
                max(id) IS NOT NULL
            )
            FROM subscription_types
            """
        )
    finally:
        await connection.close()


async def _insert_subscription_folders(
    dependency_ports: DependencyPorts,
    folders: tuple[FunctionalSubscriptionFolder, ...],
) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.executemany(
            """
            INSERT INTO subscription_category_folders(id, name, created_at, updated_at)
            VALUES($1, $2, now(), now())
            """,
            [(folder.id, folder.name) for folder in folders],
        )
        await connection.executemany(
            """
            INSERT INTO subscription_category_folder_members(folder_id, subscription_type_id, created_at)
            VALUES($1, $2, now())
            """,
            [
                (folder.id, subscription_type_id)
                for folder in folders
                for subscription_type_id in folder.subscription_type_ids
            ],
        )
        await connection.execute(
            """
            SELECT setval(
                pg_get_serial_sequence('subscription_category_folders', 'id'),
                COALESCE(max(id), 1),
                max(id) IS NOT NULL
            )
            FROM subscription_category_folders
            """
        )
    finally:
        await connection.close()


def _weekdays_mask(days: tuple[int, ...]) -> int:
    return sum(1 << (day - 1) for day in days)


def _weekdays_from_mask(mask: int) -> tuple[int, ...]:
    return tuple(day for day in range(1, 8) if mask & (1 << (day - 1)))


async def _insert_user_subscription(
    dependency_ports: DependencyPorts,
    *,
    user_id: int,
    subscription_type_id: int,
    timezone_offset_minutes: int = 420,
    birthday: tuple[int, int] | None = None,
) -> None:
    await _insert_user(
        dependency_ports,
        user_id=user_id,
        timezone_offset_minutes=timezone_offset_minutes,
        birthday=birthday,
    )
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.execute(
            """
            INSERT INTO subscriptions(subscription_type_id, user_id, created_at)
            VALUES ($1, $2, $3)
            """,
            subscription_type_id,
            user_id,
            _database_time(),
        )
    finally:
        await connection.close()


async def _insert_user(
    dependency_ports: DependencyPorts,
    *,
    user_id: int,
    timezone_offset_minutes: int = 420,
    is_active: bool = True,
    birthday: tuple[int, int] | None = None,
) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    try:
        await connection.execute(
            """
            INSERT INTO users(
                id,
                timezone_offset_minutes,
                is_active,
                birth_month,
                birth_day,
                birthdate_source,
                created_at
            )
            VALUES($1, $2, $3, $4, $5, $6, $7)
            ON CONFLICT (id) DO UPDATE
            SET timezone_offset_minutes = EXCLUDED.timezone_offset_minutes,
                is_active = EXCLUDED.is_active,
                birth_month = EXCLUDED.birth_month,
                birth_day = EXCLUDED.birth_day,
                birthdate_source = EXCLUDED.birthdate_source
            """,
            user_id,
            timezone_offset_minutes,
            is_active,
            birthday[0] if birthday is not None else None,
            birthday[1] if birthday is not None else None,
            "manual" if birthday is not None else None,
            _database_time(),
        )
    finally:
        await connection.close()


async def _create_postgres_connection(dependency_ports: DependencyPorts) -> asyncpg.Connection:
    return await asyncpg.connect(
        user=POSTGRES_ENV["POSTGRES_USER"],
        password=POSTGRES_ENV["POSTGRES_PASSWORD"],
        database=POSTGRES_ENV["POSTGRES_DB"],
        host=POSTGRES_ENV["POSTGRES_HOST"],
        port=dependency_ports.postgres,
    )


async def _flush_redis(dependency_ports: DependencyPorts) -> None:
    client = redis.from_url(
        f"redis://{REDIS_ENV['REDIS_HOST']}:{dependency_ports.redis}",
        username=REDIS_ENV["REDIS_USERNAME"],
        password=REDIS_ENV["REDIS_PASSWORD"],
    )
    try:
        await client.flushdb()
    finally:
        await client.aclose()


async def _run_checked(*args: str, env: dict[str, str] | None = None) -> str:
    process = await subprocess.create_subprocess_exec(
        *args,
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stdout, stderr = await process.communicate()
    if process.returncode != 0:
        command = " ".join(args)
        raise RuntimeError(
            f"Command failed with exit code {process.returncode}: {command}\n"
            f"stdout:\n{stdout.decode()}\n"
            f"stderr:\n{stderr.decode()}"
        )

    return stdout.decode()


async def _wait_until_ready(check: Callable[[], Awaitable[None]], name: str, *, timeout: float = 30) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    last_error: Exception | None = None
    while asyncio.get_running_loop().time() < deadline:
        try:
            await check()
        except Exception as error:
            last_error = error
            await asyncio.sleep(0.25)
        else:
            return

    raise TimeoutError(f"{name} did not become ready in {timeout} seconds") from last_error


async def _postgres_ready(dependency_ports: DependencyPorts) -> None:
    connection = await _create_postgres_connection(dependency_ports)
    await connection.close()


async def _redis_ready(dependency_ports: DependencyPorts) -> None:
    client = redis.from_url(
        f"redis://{REDIS_ENV['REDIS_HOST']}:{dependency_ports.redis}",
        username=REDIS_ENV["REDIS_USERNAME"],
        password=REDIS_ENV["REDIS_PASSWORD"],
    )
    try:
        await client.ping()
    finally:
        await client.aclose()


async def _http_ready(url: str) -> None:
    async with aiohttp.ClientSession() as session, session.get(url) as response:
        response.raise_for_status()


async def _terminate_process(process: subprocess.Process) -> None:
    if process.returncode is None:
        process.terminate()
        try:
            await asyncio.wait_for(process.wait(), timeout=5)
        except TimeoutError:
            process.kill()
            await process.wait()

    await process.communicate()


def _raise_if_process_exited(process: subprocess.Process, name: str) -> None:
    if process.returncode is None:
        return

    raise RuntimeError(f"{name} process exited unexpectedly with code {process.returncode}")


def _get_unused_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _get_unused_udp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _telegram_message_date() -> int:
    return int(datetime(2026, 8, 11, tzinfo=UTC).timestamp())


def _database_time() -> time:
    return datetime.now(UTC).timetz()
