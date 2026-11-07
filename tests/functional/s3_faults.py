import asyncio
import base64
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer
from yarl import URL


@dataclass(slots=True)
class S3FaultProxy:
    upstream: str
    endpoint: str = ""
    fail_listing_pages: bool = False
    fail_deletes: int = 0
    enforce_copy_conditions: bool = False
    ignore_copy_preconditions: bool = False
    stream_without_length: bool = False
    head_digest: str | None = None
    block_get: bool = False
    get_started: asyncio.Event = field(default_factory=asyncio.Event)
    get_release: asyncio.Event = field(default_factory=asyncio.Event)
    block_delete: bool = False
    block_copy_response: bool = False
    copy_started: asyncio.Event = field(default_factory=asyncio.Event)
    copy_release: asyncio.Event = field(default_factory=asyncio.Event)
    delete_started: asyncio.Event = field(default_factory=asyncio.Event)
    delete_release: asyncio.Event = field(default_factory=asyncio.Event)
    operations: list[tuple[str, str]] = field(default_factory=list)
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _etags: dict[tuple[str, str], str] = field(default_factory=dict)

    async def handle(self, request: web.Request) -> web.StreamResponse:
        path = request.path
        self.operations.append((request.method, path))
        probe = ".media-storage-probe-" in path
        if self.ignore_copy_preconditions and request.method == "PUT" and "x-amz-copy-source" in request.headers:
            return web.Response(
                text='<CopyObjectResult><ETag>"ignored-condition"</ETag></CopyObjectResult>',
                content_type="application/xml",
                headers={"x-amz-version-id": "untrusted-copy-version"},
            )
        if self.block_get and request.method == "GET" and path.strip("/").count("/"):
            self.get_started.set()
            await self.get_release.wait()
            if request.transport is None or request.transport.is_closing():
                return self.error(499, "ClientClosedRequest")
        if self.fail_listing_pages and "continuation-token" in request.query:
            return self.error(503, "ServiceUnavailable")
        if request.method == "DELETE" and not probe:
            if self.block_delete:
                self.delete_started.set()
                await self.delete_release.wait()
            if self.fail_deletes:
                self.fail_deletes -= 1
                return self.error(503, "ServiceUnavailable")
        if self.enforce_copy_conditions and request.method == "PUT" and "x-amz-copy-source" in request.headers:
            async with self._lock, aiohttp.ClientSession(auto_decompress=False) as session:
                # The fake serializes conditional writes and validates the destination before forwarding.
                # The real server separately verifies SigV4 in the non-proxy compatibility tests.
                if request.headers.get("If-None-Match") == "*" and any(
                    method == "COPIED" and key == path for method, key in self.operations
                ):
                    return self.error(412, "PreconditionFailed")
                source = urlsplit(request.headers["x-amz-copy-source"])
                source_path = "/" + unquote(source.path).lstrip("/")
                version = parse_qs(source.query).get("versionId", [""])[0]
                expected = request.headers.get("x-amz-copy-source-if-match")
                if expected and self._etags.get((source_path, version)) != expected:
                    return self.error(412, "PreconditionFailed")
                return await self.forward(request, session)
        async with aiohttp.ClientSession(auto_decompress=False) as session:
            return await self.forward(request, session)

    async def forward(self, request: web.Request, session: aiohttp.ClientSession) -> web.StreamResponse:
        headers = {
            key: value
            for key, value in request.headers.items()
            if key.lower() not in {"transfer-encoding", "connection", "content-length"}
        }
        body = await request.read()
        async with session.request(
            request.method,
            URL(self.upstream + request.raw_path, encoded=True),
            headers=headers,
            data=body,
            allow_redirects=False,
        ) as response:
            content = await response.read()
            response_headers = dict(response.headers)
            if request.method == "HEAD" and self.head_digest is not None and response.status < 300:
                response_headers["x-amz-checksum-sha256"] = base64.b64encode(bytes.fromhex(self.head_digest)).decode()
                response_headers["x-amz-checksum-type"] = "FULL_OBJECT"
            if request.method == "PUT" and response.status < 300:
                self.operations.append(("COPIED", request.path))
                if (
                    self.block_copy_response
                    and "x-amz-copy-source" in request.headers
                    and ".media-storage-probe-" not in request.path
                ):
                    self.copy_started.set()
                    await self.copy_release.wait()
            if request.method in {"PUT", "HEAD"} and response.status < 300:
                self._etags[(request.path, response.headers.get("x-amz-version-id", ""))] = response.headers.get(
                    "ETag", ""
                )
            if self.stream_without_length and request.path.strip("/").count("/") and request.method in {"HEAD", "GET"}:
                streamed = web.StreamResponse(
                    status=response.status,
                    headers={
                        key: value
                        for key, value in response_headers.items()
                        if key.lower()
                        not in {
                            "transfer-encoding",
                            "connection",
                            "content-length",
                        }
                    },
                )
                if request.method == "HEAD":
                    return streamed
                streamed.enable_chunked_encoding()
                await streamed.prepare(request)
                for offset in range(0, len(content), 16):
                    await streamed.write(content[offset : offset + 16])
                await streamed.write_eof()
                return streamed
            return web.Response(
                status=response.status,
                body=content,
                headers={
                    key: value
                    for key, value in response_headers.items()
                    if key.lower() not in {"transfer-encoding", "connection"}
                    and (key.lower() != "content-length" or request.method == "HEAD")
                },
            )

    @staticmethod
    def error(status: int, code: str) -> web.Response:
        return web.Response(status=status, text=f"<Error><Code>{code}</Code></Error>", content_type="application/xml")


@asynccontextmanager
async def s3_fault_proxy(upstream: str, **settings: Any) -> AsyncIterator[S3FaultProxy]:
    proxy = S3FaultProxy(upstream, **settings)
    app = web.Application()
    app.router.add_route("*", "/{path:.*}", proxy.handle)
    async with TestServer(app) as server:
        proxy.endpoint = str(server.make_url("")).rstrip("/")
        try:
            yield proxy
        finally:
            proxy.delete_release.set()
            proxy.copy_release.set()
            proxy.get_release.set()
