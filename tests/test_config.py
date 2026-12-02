"""配置自动判定测试：embedding 可按服务地址启用，无需每次显式传 true。"""

import pytest

from app.config import Settings


@pytest.fixture(autouse=True)
def _isolate_embedding_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """避免进程 / .env 里的 EMBEDDING_ENABLED 影响单个 Settings 用例。"""
    monkeypatch.delenv("EMBEDDING_ENABLED", raising=False)


def _settings(**kwargs) -> Settings:
    """构造独立 Settings：_env_file=None 隔离本机 .env。"""
    return Settings(
        _env_file=None,
        database_url="postgresql+asyncpg://user:pass@localhost/db",
        database_url_sync="postgresql+psycopg://user:pass@localhost/db",
        **kwargs,
    )


def test_embedding_auto_enables_when_service_configured() -> None:
    settings = _settings(embedding_base_url="https://embedding.example/v1")

    assert settings.embedding_enabled is True


def test_embedding_auto_disables_without_service_configured() -> None:
    settings = _settings()

    assert settings.embedding_enabled is False


def test_embedding_explicit_false_overrides_service_configured() -> None:
    settings = _settings(
        embedding_enabled=False,
        embedding_base_url="https://embedding.example/v1",
    )

    assert settings.embedding_enabled is False
