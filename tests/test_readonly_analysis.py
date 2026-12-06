from sentinel.analyze_pr import read_only_settings
from sentinel.config import Settings


def test_read_only_settings_remove_github_credentials_but_keep_ollama_config():
    settings = Settings(
        _env_file=None,
        github_token="github_pat_test",
        github_app_id="app-id",
        github_app_private_key="private-key",
        enable_github_writes=True,
        enable_sarif_upload=True,
        openai_api_key="ollama",
        openai_base_url="http://localhost:11434/v1",
        llm_model="qwen3.5:4b",
    )

    readonly = read_only_settings(settings)

    assert readonly.github_token == ""
    assert readonly.github_app_id == ""
    assert readonly.github_app_private_key == ""
    assert readonly.enable_github_writes is False
    assert readonly.enable_sarif_upload is False
    assert readonly.openai_api_key == "ollama"
    assert readonly.openai_base_url == "http://localhost:11434/v1"
    assert readonly.llm_model == "qwen3.5:4b"
