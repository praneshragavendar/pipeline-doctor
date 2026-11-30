import pytest


@pytest.fixture(autouse=True)
def no_real_llm(monkeypatch):
    # Tests must never call a real LLM: clear every setting that would enable one.
    for name in ("ANTHROPIC_API_KEY", "PIPELINEDOCTOR_LLM", "OLLAMA_HOST", "PIPELINEDOCTOR_OLLAMA_MODEL"):
        monkeypatch.delenv(name, raising=False)


@pytest.fixture(autouse=True)
def no_policy_env_names():
    # The team policy can add env var names to mask; never let one test's policy leak into another.
    from pipelinedoctor import redact
    yield
    redact.set_policy_env_names(())


@pytest.fixture(autouse=True)
def private_state_store(tmp_path, monkeypatch):
    # `run` records state by default; keep every test's store out of the repository and apart.
    monkeypatch.setenv("PIPELINEDOCTOR_STATE_DB", str(tmp_path / "test-state.db"))
    # On GitHub's runners these are set; tests must behave the same everywhere.
    for name in ("GITHUB_ACTIONS", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT", "GITHUB_JOB", "GITHUB_REPOSITORY"):
        monkeypatch.delenv(name, raising=False)
