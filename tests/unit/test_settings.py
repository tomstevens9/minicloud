import pytest

from minicloud.settings import SettingsError, load_settings

ENVIRONMENT = {
    "MINICLOUD_ADMIN_ACCESS_KEY_ID": "admin",
    "MINICLOUD_ADMIN_SECRET_ACCESS_KEY": "secret",
}


def test_defaults_are_local_and_private() -> None:
    settings = load_settings(["--data-dir", "data"], ENVIRONMENT)

    assert settings.host == "127.0.0.1"
    assert settings.region == "home-1"
    assert "secret" not in repr(settings).replace("admin_secret", "")


@pytest.mark.parametrize("name", ENVIRONMENT)
def test_admin_key_is_required(name: str) -> None:
    with pytest.raises(SettingsError, match=name):
        load_settings(["--data-dir", "data"], ENVIRONMENT | {name: ""})


def test_region_must_be_usable_by_boto3() -> None:
    with pytest.raises(SettingsError, match="MINICLOUD_REGION"):
        load_settings(["--data-dir", "data"], ENVIRONMENT | {"MINICLOUD_REGION": "My House"})
