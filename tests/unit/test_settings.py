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


@pytest.mark.parametrize("option", ["--max-functions", "--retry-delay", "--unused-layer-delay"])
def test_limits_must_be_positive(option: str) -> None:
    with pytest.raises(SettingsError, match=option):
        load_settings(["--data-dir", "data", option, "0"], ENVIRONMENT)


@pytest.mark.parametrize("option", ["--max-database-memory", "--max-service-memory"])
def test_memory_cannot_be_negative(option: str) -> None:
    with pytest.raises(SettingsError, match=option):
        load_settings(["--data-dir", "data", option, "-1"], ENVIRONMENT)


def test_retries_are_like_lambdas_by_default() -> None:
    assert load_settings(["--data-dir", "data"], ENVIRONMENT).retry_delay == 60


def test_region_must_be_usable_by_boto3() -> None:
    with pytest.raises(SettingsError, match="MINICLOUD_REGION"):
        load_settings(["--data-dir", "data"], ENVIRONMENT | {"MINICLOUD_REGION": "My House"})


def test_doc_site_is_optional() -> None:
    assert load_settings(["--data-dir", "data"], ENVIRONMENT).docs_dir is None
    settings = load_settings(["--data-dir", "data", "--docs-dir", "site"], ENVIRONMENT)
    assert str(settings.docs_dir) == "site"
