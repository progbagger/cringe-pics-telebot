from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal
from urllib.parse import urlsplit, urlunsplit


@dataclass(frozen=True, slots=True)
class S3Settings:
    endpoint: str
    bucket: str
    access_key: str = field(repr=False)
    secret_key: str = field(repr=False)
    session_token: str | None = field(default=None, repr=False)
    region: str = "us-east-1"
    root_prefix: str = ""
    addressing_style: Literal["path", "virtual"] = "path"
    url_ttl: int = 3600
    provider: Literal["s3"] = field(default="s3", init=False)


def load_s3_settings(env: Mapping[str, str]) -> S3Settings:
    for name in ("S3_ENDPOINT_URL", "S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY"):
        if not env.get(name):
            raise ValueError(f"{name} is required for s3 media storage")
    try:
        endpoint = urlsplit(env["S3_ENDPOINT_URL"])
        valid_endpoint = (
            endpoint.scheme in {"http", "https"}
            and bool(endpoint.hostname)
            and endpoint.username is None
            and endpoint.password is None
            and not endpoint.query
            and not endpoint.fragment
            and endpoint.port != 0
        )
    except ValueError:
        valid_endpoint = False
    if not valid_endpoint:
        raise ValueError("S3_ENDPOINT_URL must be an HTTP(S) endpoint without credentials, query or fragment")
    addressing = env.get("S3_ADDRESSING_STYLE", "path")
    if addressing not in {"path", "virtual"}:
        raise ValueError("S3_ADDRESSING_STYLE must be path or virtual")
    try:
        ttl = int(env.get("S3_PRESIGNED_URL_TTL_SECONDS", "3600"))
    except ValueError:
        raise ValueError("S3_PRESIGNED_URL_TTL_SECONDS must be an integer in 1..604800") from None
    if not 1 <= ttl <= 604800:
        raise ValueError("S3_PRESIGNED_URL_TTL_SECONDS must be an integer in 1..604800")
    bucket = env["S3_BUCKET"]
    if any(char in bucket for char in "/\\\r\n") or not bucket.strip():
        raise ValueError("S3_BUCKET must be a bucket name")
    region = env.get("S3_REGION", "us-east-1")
    if not region.strip():
        raise ValueError("S3_REGION must not be empty")
    return S3Settings(
        endpoint=urlunsplit((endpoint.scheme, endpoint.netloc.lower(), endpoint.path.rstrip("/"), "", "")),
        bucket=bucket,
        access_key=env["S3_ACCESS_KEY_ID"],
        secret_key=env["S3_SECRET_ACCESS_KEY"],
        session_token=env.get("S3_SESSION_TOKEN") or None,
        region=region,
        root_prefix=env.get("S3_ROOT_PREFIX", "").strip("/"),
        addressing_style="virtual" if addressing == "virtual" else "path",
        url_ttl=ttl,
    )
