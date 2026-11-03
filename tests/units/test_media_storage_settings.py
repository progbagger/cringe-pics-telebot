import pytest
from hamcrest import assert_that, equal_to

from cringe_pics_telebot.repositories.media_storage.settings import load_media_storage_settings


@pytest.mark.parametrize("provider", [None, "yandex"])
def test_yandex_settings_are_an_immutable_snapshot_without_loading_other_credentials(provider: str | None) -> None:
    env = {"YANDEX_DISK_TOKEN": "original-token", "S3_PRESIGNED_URL_TTL_SECONDS": "invalid-unused-value"}
    if provider is not None:
        env["MEDIA_STORAGE_PROVIDER"] = provider

    settings = load_media_storage_settings(env)
    env["YANDEX_DISK_TOKEN"] = "changed-token"

    assert settings.provider == "yandex"
    assert settings.token == "original-token"
    assert "original-token" not in repr(settings)


@pytest.mark.parametrize("provider", ["", "Yandex", "unknown"])
def test_unknown_provider_is_rejected_without_echoing_configuration(provider: str) -> None:
    with pytest.raises(ValueError, match="MEDIA_STORAGE_PROVIDER") as error:
        load_media_storage_settings({"MEDIA_STORAGE_PROVIDER": provider, "YANDEX_DISK_TOKEN": "secret"})

    assert "secret" not in str(error.value)


@pytest.mark.parametrize("token", [None, ""])
def test_yandex_requires_its_token(token: str | None) -> None:
    env = {} if token is None else {"YANDEX_DISK_TOKEN": token}

    with pytest.raises(ValueError) as error:
        load_media_storage_settings(env)

    assert_that(str(error.value), equal_to("YANDEX_DISK_TOKEN is required for yandex media storage"))
