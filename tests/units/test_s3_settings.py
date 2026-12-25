import pytest

from cringe_pics_telebot.repositories.media_storage.settings import load_media_storage_settings
from cringe_pics_telebot.repositories.s3.client import content_digest, join_key, source_revision


def _env() -> dict[str, str]:
    return {
        "MEDIA_STORAGE_PROVIDER": "s3",
        "S3_ENDPOINT_URL": "https://Storage.Example/",
        "S3_BUCKET": "media",
        "S3_ACCESS_KEY_ID": "access-secret",
        "S3_SECRET_ACCESS_KEY": "private-secret",
        "YANDEX_DISK_TOKEN": "",
    }


def test_s3_configuration_ignores_yandex_and_hides_credentials() -> None:
    settings = load_media_storage_settings(_env())
    assert settings.provider == "s3"
    assert settings.endpoint == "https://storage.example"
    assert "private-secret" not in repr(settings)
    assert "access-secret" not in repr(settings)


@pytest.mark.parametrize(
    "name,value",
    [
        ("S3_ENDPOINT_URL", "https://user:private-secret@example.com"),
        ("S3_ENDPOINT_URL", "ftp://example.com"),
        ("S3_ENDPOINT_URL", "https://example.com?token=private-secret"),
        ("S3_ENDPOINT_URL", "https://example.com:bad"),
        ("S3_BUCKET", ""),
        ("S3_ADDRESSING_STYLE", "other"),
        ("S3_PRESIGNED_URL_TTL_SECONDS", "0"),
        ("S3_PRESIGNED_URL_TTL_SECONDS", "604801"),
        ("S3_PRESIGNED_URL_TTL_SECONDS", "bad"),
    ],
)
def test_invalid_s3_configuration_fails_without_echoing_secrets(name: str, value: str) -> None:
    with pytest.raises(ValueError) as error:
        load_media_storage_settings(_env() | {name: value})
    assert "private-secret" not in str(error.value)


@pytest.mark.parametrize(
    "root,path,expected",
    [
        ("/Root/", "/день/Картинка + 100%.png/", "Root/день/Картинка + 100%.png"),
        ("", "/day/", "day"),
        ("root//inner", "day", "root//inner/day"),
    ],
)
def test_key_join_preserves_case_unicode_and_literal_special_characters(root: str, path: str, expected: str) -> None:
    assert join_key(root, path) == expected


def test_revision_is_stable_and_etag_is_not_a_content_digest() -> None:
    item = {"ETag": '"1234567890-2"', "ContentLength": 42, "LastModified": "2030-01-01"}
    assert source_revision(item) == source_revision(dict(reversed(list(item.items()))))
    assert source_revision(item) != source_revision(item | {"VersionId": "replacement"})
    assert content_digest(item) is None
    assert content_digest({"ChecksumType": "COMPOSITE", "ChecksumSHA256": "a" * 44}) is None


@pytest.mark.parametrize(
    "changed",
    [
        {"bucket": "another-bucket"},
        {"root_prefix": "another-root"},
        {"endpoint": "https://other.example"},
    ],
)
async def test_namespace_changes_only_with_storage_space_not_rotated_credentials(changed: dict[str, str]) -> None:
    from dataclasses import replace

    from cringe_pics_telebot.repositories.s3.client import S3Storage

    settings = load_media_storage_settings(_env())
    assert settings.provider == "s3"
    original = await S3Storage(settings).get_namespace()
    rotated = replace(settings, access_key="rotated", secret_key="rotated-secret", session_token="rotated-session")
    assert await S3Storage(rotated).get_namespace() == original
    assert await S3Storage(replace(settings, **changed)).get_namespace() != original
