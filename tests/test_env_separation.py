"""test/prod 환경 분리: 같은 코드를 env 파일만 바꿔 띄우고, 잘못된 노션·디스코드 서버에는 쓰지 않는다."""
import pytest

from shared.config import Settings
import app.notion.client as nc


# --- 설정 점검 ---

def test_app_env_must_be_test_or_prod():
    assert any("APP_ENV" in p for p in Settings(app_env="staging").problems("api"))
    assert not any("APP_ENV" in p for p in Settings(app_env="prod").problems("api"))


def test_prod_requires_safety_settings():
    s = Settings(app_env="prod", notion_token="t", notion_data_source_id="d")
    assert any("NOTION_EXPECTED_WORKSPACE" in p for p in s.problems("api"))
    assert any("GUILD_ID" in p for p in s.problems("bot"))
    ok = Settings(app_env="prod", notion_token="t", notion_data_source_id="d",
                  notion_expected_workspace="Team", guild_id="1")
    assert not any("APP_ENV=prod" in p for p in ok.problems("api") + ok.problems("bot"))


def test_test_env_only_warns_without_workspace():
    s = Settings(app_env="test", notion_token="t", notion_data_source_id="d")
    assert not any("NOTION_EXPECTED_WORKSPACE" in p for p in s.problems("api"))
    assert any("NOTION_EXPECTED_WORKSPACE" in w for w in s.warnings("api"))


# --- 디스코드 서버 ---

def test_handles_only_configured_guild():
    s = Settings(guild_id="111")
    assert s.handles_guild(111) and not s.handles_guild(222)
    assert s.handles_guild(None)  # DM
    assert Settings(guild_id="").handles_guild(222)  # 지정 안 하면 예전처럼 전부


def test_foreign_guilds_and_startup_message_show_env():
    from bot.main import foreign_guilds, startup_message
    assert foreign_guilds([111, 222, 333], Settings(guild_id="111")) == [222, 333]
    assert foreign_guilds([222], Settings(guild_id="")) == []
    assert "[prod]" in startup_message("host-1", "prod")


# --- 노션 워크스페이스 ---

class FakeClient:
    calls = 0
    workspace = "Personal"

    def __init__(self, options):
        self.users = self

    def me(self):
        FakeClient.calls += 1
        return {"object": "user", "type": "bot", "bot": {"workspace_name": FakeClient.workspace}}


@pytest.fixture
def fake_notion(monkeypatch):
    monkeypatch.setattr(nc, "Client", FakeClient)
    monkeypatch.setattr(nc, "_verified_tokens", set())
    FakeClient.calls, FakeClient.workspace = 0, "Personal"
    return FakeClient


def test_matching_workspace_is_checked_once(fake_notion):
    s = Settings(notion_expected_workspace="Personal")
    nc.check_workspace("tok", s)
    nc.check_workspace("tok", s)
    assert fake_notion.calls == 1  # 성공한 토큰은 다시 묻지 않는다


def test_wrong_workspace_blocks_client_creation(fake_notion, monkeypatch):
    fake_notion.workspace = "Team"
    monkeypatch.setattr(nc, "get_settings", lambda: Settings(notion_expected_workspace="Personal"))
    with pytest.raises(nc.WrongNotionWorkspace, match="Team"):
        nc.new_sync_client("tok")
    with pytest.raises(nc.WrongNotionWorkspace):
        nc.new_async_client("tok")
    assert "tok" not in nc._verified_tokens  # 실패는 캐시하지 않는다 → env를 고치면 바로 다시 확인


def test_no_expected_workspace_skips_check(fake_notion):
    nc.check_workspace("tok", Settings(notion_expected_workspace=""))
    assert fake_notion.calls == 0


def test_wrong_workspace_is_not_retried_by_outbox():
    from app.services.followups import classify_failure
    error, retryable = classify_failure(nc.WrongNotionWorkspace("다른 워크스페이스"))
    assert not retryable and "WrongNotionWorkspace" in error


def test_api_startup_alerts_on_wrong_workspace(fake_notion, monkeypatch):
    from app.api import main as api_main
    sent = []
    monkeypatch.setattr(api_main.ops, "notify", lambda s, msg: sent.append(msg))
    fake_notion.workspace = "Team"
    api_main.check_notion_workspace(Settings(app_env="test", notion_token="tok", notion_expected_workspace="Personal"))
    assert sent and "[test]" in sent[0]
    fake_notion.workspace = "Personal"
    sent.clear()
    api_main.check_notion_workspace(Settings(app_env="test", notion_token="tok", notion_expected_workspace="Personal"))
    assert sent == []
