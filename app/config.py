"""Settings, model registry and business policy defaults.

Vendor prices are USD per 1M tokens and converted to INR with USD_INR. They were looked up on
2026-11-30 from secondary sources; confirm them on the vendors' pricing pages before relying on them.
Every price can be overridden with <PROVIDER>_IN_USD / <PROVIDER>_OUT_USD.
"""
from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path

try:  # .env is a local convenience; real environment variables always win
    from dotenv import load_dotenv
    load_dotenv(Path(__file__).resolve().parent.parent / ".env", override=False)
except ImportError:
    pass

DEFAULT_DEMO_PASSWORD = "demo123"


@dataclass(frozen=True)
class ModelSpec:
    key: str            # unique id used in logs and fault targeting
    provider: str       # provider family (decides which adapter is used)
    model: str          # model name sent to the vendor
    tier: str           # fast | strong | open
    context_tokens: int
    in_per_m: float     # INR per 1M input tokens
    out_per_m: float    # INR per 1M output tokens
    open_weight: bool = False
    reasoning_tokens: int = 0  # extra output headroom for models that think before answering
    timeout_s: float | None = None    # overrides Settings.timeout_s (a laptop is slower than a cloud API)
    schema_decoding: bool = False     # provider can be forced to follow our JSON schema while generating


def on_vercel() -> bool:
    """Vercel sets VERCEL=1. Its filesystem is read-only except /tmp, so local files must go there."""
    return bool(os.getenv("VERCEL"))


def _default_db_path() -> str:
    return "/tmp/restaurantsupply.db" if on_vercel() else "restaurantsupply.db"


def _production() -> bool:
    return os.getenv("APP_ENV", "development").lower() == "production"


@dataclass
class Settings:
    app_env: str = field(default_factory=lambda: "production" if _production() else "development")
    db_path: str = field(default_factory=lambda: os.getenv("DB_PATH") or _default_db_path())
    provider_mode: str = field(default_factory=lambda: os.getenv("PROVIDER_MODE", "auto"))
    # On by default in development; production must opt in (the demo needs it, real use does not).
    allow_fault_injection: bool = field(
        default_factory=lambda: os.getenv("ALLOW_FAULT_INJECTION", "0" if _production() else "1") == "1")
    provider_retries: int = 2        # retries per model on timeout / rate limit / outage
    schema_retries: int = 2          # re-asks after invalid structured output
    timeout_s: float = field(default_factory=lambda: float(os.getenv("LLM_TIMEOUT_S", "20")))
    backoff_s: float = 0.3
    cache_ttl_hours: float = field(default_factory=lambda: float(os.getenv("CACHE_TTL_HOURS", "24")))
    session_hours: int = 12
    demo_password: str = field(default_factory=lambda: os.getenv("DEMO_PASSWORD", DEFAULT_DEMO_PASSWORD))
    pbkdf2_iters: int = 120_000
    chat_per_minute: int = field(default_factory=lambda: int(os.getenv("CHAT_PER_MINUTE", "30")))
    login_failures_per_5min: int = 8

    @property
    def is_production(self) -> bool:
        return self.app_env == "production"

    def check(self) -> None:
        if self.provider_mode not in ("auto", "mock", "live"):
            raise RuntimeError("PROVIDER_MODE must be auto, mock or live")
        if self.is_production and (self.demo_password == DEFAULT_DEMO_PASSWORD or len(self.demo_password) < 10):
            raise RuntimeError("APP_ENV=production requires a DEMO_PASSWORD of at least 10 characters "
                               "that is not the published default")


DEFAULT_POLICY = {
    "daily_budget_inr": 50.0,        # project-level AI budget per UTC day
    "user_daily_budget_inr": 20.0,   # per-user AI budget per UTC day
    "auto_discount_limit_pct": 10.0,  # above this a human must approve
    "high_value_inr": 50_000.0,      # orders above this need a human
    "max_qty_per_order": 1000,
    "max_input_tokens": 3000,        # longer inputs are condensed before the model sees them
}


class ModelRegistry:
    def __init__(self, models: list[ModelSpec]):
        self.models = models

    def by_key(self, key: str) -> ModelSpec:
        return next(m for m in self.models if m.key == key)

    @property
    def providers(self) -> set[str]:
        return {m.provider for m in self.models}


def _inr(prefix: str, usd_in: float, usd_out: float) -> tuple[float, float]:
    fx = float(os.getenv("USD_INR", "93"))
    return (float(os.getenv(f"{prefix}_IN_USD", usd_in)) * fx, float(os.getenv(f"{prefix}_OUT_USD", usd_out)) * fx)


def live_models() -> list[ModelSpec]:
    live: list[ModelSpec] = []
    if os.getenv("GEMINI_API_KEY"):
        live.append(ModelSpec("gemini-fast", "gemini", os.getenv("GEMINI_MODEL", "gemini-3.5-flash-lite"), "fast",
                              1_048_576, *_inr("GEMINI", 0.30, 2.50), reasoning_tokens=200))
    if os.getenv("GROQ_API_KEY"):
        live.append(ModelSpec("groq-open", "groq", os.getenv("GROQ_MODEL", "openai/gpt-oss-20b"), "open",
                              131_072, *_inr("GROQ", 0.075, 0.30), open_weight=True, reasoning_tokens=600))
        live.append(ModelSpec("groq-strong", "groq", os.getenv("GROQ_STRONG_MODEL", "openai/gpt-oss-120b"), "strong",
                              131_072, *_inr("GROQ_STRONG", 0.15, 0.60), open_weight=True, reasoning_tokens=600))
    if os.getenv("MISTRAL_API_KEY"):
        live.append(ModelSpec("mistral-small", "mistral", os.getenv("MISTRAL_MODEL", "mistral-small-latest"), "fast",
                              256_000, *_inr("MISTRAL", 0.15, 0.60)))
    if os.getenv("OLLAMA_BASE_URL"):
        # Self-hosted open-weight models. OLLAMA_MODELS may list several; each model FAMILY (llama, qwen, gemma...)
        # is trained by a different company, so each counts as an independent provider for verification.
        # There is no vendor bill, so a nominal compute cost is charged: otherwise a self-hosted model would be
        # "free", always win cost routing, and never be limited by the budget.
        names = [n.strip() for n in (os.getenv("OLLAMA_MODELS") or os.getenv("OLLAMA_MODEL") or "qwen2.5:1.5b").split(",") if n.strip()]
        for name in names:
            family = re.split(r"[\d.:]", name.split("/")[-1])[0].strip("-") or name
            live.append(ModelSpec("ollama-" + name.split("/")[-1].replace(":", "-"), f"ollama-{family}", name, "open",
                                  int(os.getenv("OLLAMA_CONTEXT", "8192")), *_inr("OLLAMA", 0.02, 0.02), open_weight=True,
                                  timeout_s=float(os.getenv("OLLAMA_TIMEOUT_S", "90")), schema_decoding=True))
    return live


# Every cloud model the gateway supports, and the secret it needs. Used to show a model the user can pick but the
# server cannot call yet, with the exact variable to set, instead of hiding it.
SUPPORTED_MODELS = [
    ("gemini-fast", "gemini", "GEMINI_MODEL", "gemini-3.5-flash-lite", "GEMINI_API_KEY"),
    ("ollama-qwen2.5-1.5b", "ollama-qwen", "OLLAMA_MODELS", "qwen2.5:1.5b", "OLLAMA_BASE_URL"),
    ("groq-open", "groq", "GROQ_MODEL", "openai/gpt-oss-20b", "GROQ_API_KEY"),
    ("groq-strong", "groq", "GROQ_STRONG_MODEL", "openai/gpt-oss-120b", "GROQ_API_KEY"),
    ("mistral-small", "mistral", "MISTRAL_MODEL", "mistral-small-latest", "MISTRAL_API_KEY"),
]


def model_catalog(registry: ModelRegistry) -> list[dict]:
    """Models a user can choose: the configured ones first, then supported ones whose key is not set."""
    out = [{"key": m.key, "provider": m.provider, "model": m.model, "tier": m.tier, "available": True,
            "missing_key": None} for m in registry.models]
    have = {m.key for m in registry.models}
    has_ollama = any(m.provider.startswith("ollama-") for m in registry.models)
    for key, provider, model_env, default, secret in SUPPORTED_MODELS:
        if key in have or (provider.startswith("ollama-") and has_ollama):
            continue
        out.append({"key": key, "provider": provider, "model": os.getenv(model_env, default).split(",")[0].strip(),
                    "tier": "", "available": False, "missing_key": secret})
    return out


def build_registry(s: Settings) -> ModelRegistry:
    live = live_models()
    if s.provider_mode == "live" and not live:
        raise RuntimeError("PROVIDER_MODE=live but no provider credentials are configured")
    if s.provider_mode == "mock" or (s.provider_mode == "auto" and not live):
        # three independent stand-ins so verification is exercised across "providers"; prices are simulated
        return ModelRegistry([
            ModelSpec("mock-a", "mock-a", "mock-fast-1", "fast", 4_000, 5, 20),
            ModelSpec("mock-b", "mock-b", "mock-strong-1", "strong", 16_000, 30, 150),
            ModelSpec("mock-c", "mock-c", "mock-open-1", "open", 8_000, 3, 10, open_weight=True),
        ])
    return ModelRegistry(live)
