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
