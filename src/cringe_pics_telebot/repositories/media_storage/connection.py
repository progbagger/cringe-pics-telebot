from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from contextvars import ContextVar

import aiohttp

from .models import MediaStorage, StorageError, StorageHTTPError, StorageOperationFailedError, StorageTransportError

type StorageFactory = Callable[[], AbstractAsyncContextManager[MediaStorage]]

_factory: StorageFactory | None = None
_provider = "yandex"
_client: ContextVar[MediaStorage | None] = ContextVar("media_storage_client", default=None)
_active_provider: ContextVar[str | None] = ContextVar("media_storage_provider", default=None)


def configure(*, factory: StorageFactory, provider: str) -> None:
    """Configure a lazy connection for standalone consumers outside the bot lifespan."""
    global _factory, _provider
    _factory = factory
    _provider = provider


def get_provider() -> str:
    return _active_provider.get() or _provider


@asynccontextmanager
async def connected_storage(*, factory: StorageFactory, provider: str) -> AsyncIterator[None]:
    async with factory() as client:
        with _client.set(client), _active_provider.set(provider):
            yield


@asynccontextmanager
async def get_connection() -> AsyncIterator[MediaStorage]:
    try:
        if (client := _client.get()) is not None:
            yield client
        elif _factory is not None:
            async with _factory() as client:
                yield client
        else:
            raise StorageOperationFailedError("Media storage is not connected")
    except StorageError:
        raise
    except aiohttp.ClientResponseError as error:
        raise StorageHTTPError(status=error.status) from None
    except (aiohttp.ClientError, TimeoutError) as error:
        raise StorageTransportError(f"Media storage transport failed ({type(error).__name__})") from None
    except Exception as error:
        # Transport exceptions can contain credentials, signed URLs and response bodies.
        raise StorageOperationFailedError(f"Media storage operation failed ({type(error).__name__})") from None
