"""The configured provider set: Gemini + Groq + Mistral + local Ollama. No keys, no network."""


def test_four_vendor_setup(monkeypatch):
    from app.ai import router
    from app.config import Settings, build_registry, model_catalog
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setenv("GEMINI_API_KEY", "g"); monkeypatch.setenv("GROQ_API_KEY", "q")
    monkeypatch.setenv("MISTRAL_API_KEY", "m")
    monkeypatch.setenv("OLLAMA_BASE_URL", "http://localhost:11434"); monkeypatch.setenv("OLLAMA_MODELS", "qwen2.5:1.5b")
    s = Settings(); s.provider_mode = "live"
    reg = build_registry(s)
    assert reg.providers == {"gemini", "groq", "mistral", "ollama-qwen"}
    assert "claude" not in {c["key"] for c in model_catalog(reg)}
    hard = router.plan(reg, 2000, "high", 50.0)
    assert hard.chain[0].tier == "strong"                                    # complex input -> strong tier
    v = router.plan_verifier(reg, hard.chain[0], 2000, 50.0)
    assert v.independent and v.chain[0].provider != hard.chain[0].provider   # checked by another vendor
    a = router.plan_arbiter(reg, {hard.chain[0].provider, v.chain[0].provider}, 2000, 50.0)
    assert a and a.chain[0].provider not in {hard.chain[0].provider, v.chain[0].provider}


def test_make_providers_uses_env(monkeypatch):
    from app.ai.providers import GeminiProvider, OpenAICompatibleProvider, make_providers
    from app.config import Settings, build_registry
    for k, v in {"GEMINI_API_KEY": "g", "GROQ_API_KEY": "q", "MISTRAL_API_KEY": "m",
                 "OLLAMA_BASE_URL": "http://localhost:11434", "OLLAMA_MODELS": "qwen2.5:1.5b"}.items():
        monkeypatch.setenv(k, v)
    s = Settings(); s.provider_mode = "live"
    provs = make_providers(build_registry(s), s)
    assert isinstance(provs["gemini"], GeminiProvider) and provs["gemini"].key == "g"
    assert provs["groq"].key == "q" and provs["mistral"].key == "m"
    assert isinstance(provs["ollama-qwen"], OpenAICompatibleProvider) and provs["ollama-qwen"].base.endswith("/v1")
