"""Provider adapters: Gemini, any OpenAI-compatible API (Groq, Mistral, Ollama) and an
offline mock (Phase 3).

Every adapter hides a vendor's API behind one method, complete(LLMRequest) -> LLMResponse, and turns vendor
errors into our own exception types. The gateway therefore never needs to know which vendor it is talking to.
API keys are read from environment variables here, on the server, and are never sent to the browser.

The mock provider is a set of regular expressions that follows the same prompt contract. It exists so that tests
are free and repeatable. It is NOT an LLM, and the interface labels it as simulated.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.ai.schemas import wire_schema
from app.config import ModelRegistry, Settings
from app.errors import (ProviderAuthError, ProviderBadRequest, ProviderError, ProviderOutage,
                        ProviderTimeout, RateLimited)
from app.textutil import DATE_RE, PCT_RE, SKU_RE, asked_attrs, clauses_by_product, find_products, quantities
from app.tokens import est_tokens


@dataclass
class LLMRequest:
    system: str
    user: str
    model: str
    stage: str
    max_tokens: int = 500
    temperature: float = 0.0
    top_p: float = 1.0
    json_mode: bool = True
    schema: dict | None = None   # JSON schema of the expected reply, for providers that can enforce it


@dataclass
class LLMResponse:
    text: str
    tokens_in: int
    tokens_out: int


class Provider(ABC):
    name = "provider"

    @abstractmethod
    async def complete(self, req: LLMRequest) -> LLMResponse: ...


# ----------------------------------------------------------------------------- real providers
def _raise_for_status(status: int, headers, body: str) -> None:
    if status < 400:
        return
    if status in (401, 403):
        raise ProviderAuthError(f"HTTP {status}: invalid credentials")
    if status == 429:
        ra = headers.get("retry-after")
        raise RateLimited("HTTP 429", retry_after=float(ra) if ra and ra.replace(".", "").isdigit() else None)
    if status in (408, 504):
        raise ProviderTimeout(f"HTTP {status}")
    if status >= 500:
        raise ProviderOutage(f"HTTP {status}")
    raise ProviderBadRequest(f"HTTP {status}: {body[:200]}")


async def _post(url: str, headers: dict, body: dict, timeout: float):
    import httpx  # imported lazily so offline tests do not need it
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.post(url, headers=headers, json=body)
    except httpx.TimeoutException as e:
        raise ProviderTimeout(str(e)) from e
    except httpx.TransportError as e:
        raise ProviderOutage(str(e)) from e
    _raise_for_status(r.status_code, r.headers, r.text)
    try:
        return r.json()
    except ValueError as e:
        raise ProviderOutage("provider returned a non-JSON body") from e


class GeminiProvider(Provider):
    name = "gemini"

    def __init__(self, api_key: str, base_url: str = "https://generativelanguage.googleapis.com",
                 timeout: float = 20):
        self.key, self.base, self.timeout = api_key, base_url.rstrip("/"), timeout

    async def complete(self, req: LLMRequest) -> LLMResponse:
        cfg = {"temperature": req.temperature, "topP": req.top_p, "maxOutputTokens": req.max_tokens}
        # Thinking shares the output budget; left on, it can truncate the JSON. Extraction does not need it.
        if "2.5-flash" in req.model:
            cfg["thinkingConfig"] = {"thinkingBudget": 0}
        elif "flash-lite" in req.model:
            cfg["thinkingConfig"] = {"thinkingLevel": "minimal"}
        if req.json_mode:
            cfg["responseMimeType"] = "application/json"
        body = {"systemInstruction": {"parts": [{"text": req.system}]},
                "contents": [{"role": "user", "parts": [{"text": req.user}]}], "generationConfig": cfg}
        data = await _post(f"{self.base}/v1beta/models/{req.model}:generateContent",
                           {"x-goog-api-key": self.key, "content-type": "application/json"}, body, self.timeout)
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
        except (KeyError, IndexError):
            text = ""
        u = data.get("usageMetadata", {})  # thinking tokens are billed as output
        return LLMResponse(text, u.get("promptTokenCount", 0),
                           u.get("candidatesTokenCount", 0) + u.get("thoughtsTokenCount", 0))


class OpenAICompatibleProvider(Provider):
    """Groq, Mistral and Ollama all expose the same chat-completions contract."""

    def __init__(self, name: str, base_url: str, api_key: str = "", timeout: float = 20):
        self.name, self.base, self.key, self.timeout = name, base_url.rstrip("/"), api_key, timeout

    async def complete(self, req: LLMRequest) -> LLMResponse:
        body = {"model": req.model, "temperature": req.temperature, "top_p": req.top_p, "max_tokens": req.max_tokens,
                "messages": [{"role": "system", "content": req.system}, {"role": "user", "content": req.user}]}
        if req.json_mode:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "reply", "strict": True, "schema": wire_schema(req.schema)}} if req.schema else {"type": "json_object"}
        if "gpt-oss" in req.model:
            body["reasoning_effort"] = "low"
        headers = {"content-type": "application/json"}
        if self.key:
            headers["authorization"] = f"Bearer {self.key}"
        data = await _post(f"{self.base}/chat/completions", headers, body, self.timeout)
        try:
            text = data["choices"][0]["message"].get("content") or ""
        except (KeyError, IndexError, TypeError):
            text = ""
        u = data.get("usage") or {}
        return LLMResponse(text, u.get("prompt_tokens", 0), u.get("completion_tokens", 0))


# ----------------------------------------------------------------------------- offline mock
def _section(user: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n?(.*?)\n?</{tag}>", user, re.S)
    return m.group(1) if m else ""


class MockProvider(Provider):
    """Rule-based stand-in for an LLM. It follows the prompt contract: it only reads
    <customer_message> (never <document>), reports contradictions instead of choosing, uses null for
    unknowns, and answers only from <facts>."""

    def __init__(self, name: str):
        self.name = name

    async def complete(self, req: LLMRequest) -> LLMResponse:
        await asyncio.sleep(0.001)
        if req.stage in ("extract", "verify", "arbitrate", "benchmark"):
            text = json.dumps(self._extract(req.user))
        elif req.stage == "answer":
            text = json.dumps(self._answer(req.user))
        elif req.stage == "summarize":
            text = self._summarize(req.user)
        else:
            text = "{}"
        return LLMResponse(text, est_tokens(req.system + req.user), est_tokens(text))

    # -- extraction
    @staticmethod
    def _extract(user: str) -> dict:
        msg = _section(user, "customer_message")
        trusted = user.split("<customer_message>")[0]
        catalog = [{"sku": s, "name": n} for s, n in re.findall(r"^([A-Z]{2,10}-[A-Z0-9]+) \| (.+?) \| standard unit:", trusted, re.M)]
        focus = re.search(r"^Focus product: (\S+)", trusted, re.M)
        conflicts: list[dict] = []

        if focus:  # one line of a multi-product order: read only this product's clauses
            sku = focus.group(1)
            parts, lead = clauses_by_product(msg, catalog)
            scope = parts.get(sku, "") if parts else lead
            if parts and lead and next(iter(parts)) == sku:
                scope = lead + " " + scope
        else:
            named = find_products(msg, catalog)
            code = SKU_RE.search(msg)
            sku, scope = named[0] if len(named) == 1 else code.group(0).upper() if code and not named else None, msg
        low = msg.lower()

        pairs = quantities(scope)
        numbers = list(dict.fromkeys(int(n) for n, _ in pairs if n % 1 == 0 and n >= 1))
        units = list(dict.fromkeys(u for _, u in pairs))
        qty = numbers[0] if len(numbers) == 1 else None
        if len(numbers) > 1:
            conflicts.append({"field": "quantity", "values": [str(q) for q in numbers]})
        if not pairs and sku and not focus:  # "send 5 rice": a bare number directly before the product
            bare = re.search(r"\b(?:send|order|buy|need|want|get)\s+(?:me\s+)?(\d{1,6})\s+(?=[A-Za-z])", scope, re.I)
            qty = int(bare.group(1)) if bare and int(bare.group(1)) > 0 else None
        unit = units[0] if len(units) == 1 else None
        if len(units) > 1:
            conflicts.append({"field": "unit", "values": units})

        pct = PCT_RE.search(scope)
        discount = float(pct.group(1)) if pct and float(pct.group(1)) <= 100 else None

        address = None
        a = re.search(r"(?:deliver(?:y|ed)?(?:\s+it)?\s+to|ship(?:ped)?\s+to|send(?:\s+them|\s+it)?\s+to|\bto)\s+"
                      r"(\d+[^\n.]{4,120}?)(?=\.\s|\.$|$|\n|\s+(?:with|by|and|please|on|before|for|tomorrow|today)\b)", msg, re.I)
        if not a:
            a = re.search(r"(?:deliver(?:y)? to|ship to|address\s*(?:is|:))\s*([A-Za-z\d][^\n.]{4,120}?)"
                          r"(?=\.\s|\.$|$|\n)", msg, re.I)
        if not a:  # a bare address, as people type it when answering a clarification question
            a = re.search(r"(?<![\d.])\b(\d+[A-Za-z]?\s+(?!kg|litre|liter|box|unit)[^\n.,;]{2,60}?\b(?:road|rd|street|st|lane|avenue|nagar|marg)"
                          r"\b[^\n.;]{0,40})", msg, re.I)
        if a:
            address = a.group(1).strip()

        dates = list(dict.fromkeys(d.lower() for d in DATE_RE.findall(msg)))
        date = dates[0] if len(dates) == 1 else None
        if len(dates) > 1:
            conflicts.append({"field": "delivery_date", "values": dates})

        if re.search(r"\bcancel\b", low) and not pairs:
            intent = "cancel"
        elif not pairs and re.search(r"\b(?:my|the) (?:last |recent )?orders?\b.*\?|where(?:'s| is) my|\btrack\b|order status|status of", low):
            intent = "status"
        elif qty is not None or pairs or re.search(r"\b(buy|order|purchase|send|need|want to get)\b", low):
            intent = "query" if (not pairs and qty is None and "?" in msg) else "order"
        elif "?" in msg or re.match(r"\s*(what|which|how|does|do|is|can|tell me|show me|list)\b", low):
            intent = "query"
        elif "discount" in low:
            intent = "negotiate"
        else:
            intent = "other"

        questions = [s.strip()[:200] for s in re.findall(r"[^.?!\n]*\?", msg)][:5]
        return {"intent": intent, "product_sku": sku, "quantity": qty, "unit": unit,
                "requested_discount_pct": discount,
                "delivery_address": address, "delivery_date": date, "questions": questions,
                "conflicts": conflicts, "confidence": 0.9 if sku and qty else 0.6}

    @staticmethod
    def _answer(user: str) -> dict:
        facts = dict(re.findall(r"^(F:\S+) = (.+)$", _section(user, "facts"), re.M))
        known, _ = asked_attrs(_section(user, "questions"))
        picked = [fid for fid in facts if any(fid.endswith(f":{a}") for a in known)] or \
                 [fid for fid in facts if fid.endswith((":price", ":description"))]
        return {"answer": " ".join(facts[f] for f in picked)[:600], "fact_refs": picked, "unavailable": []}

    @staticmethod
    def _summarize(user: str) -> str:
        chunk = _section(user, "chunk")
        keep = [ln.strip() for ln in chunk.split("\n")
                if re.search(r"\b[A-Z]{2,10}-[A-Z0-9]+\b|\bpcs\b|units?\b|deliver|address|ship|%|discount|\border\b", ln, re.I)]
        return ("\n".join(keep)[:400]) or "(no order details in this section)"


def make_providers(registry: ModelRegistry, s: Settings) -> dict[str, Provider]:
    out: dict[str, Provider] = {}
    for fam in registry.providers:
        if fam.startswith("mock-"):
            out[fam] = MockProvider(fam)
        elif fam == "gemini":
            out[fam] = GeminiProvider(os.environ["GEMINI_API_KEY"], timeout=s.timeout_s)
        elif fam == "groq":
            out[fam] = OpenAICompatibleProvider("groq", "https://api.groq.com/openai/v1",
                                                os.environ["GROQ_API_KEY"], s.timeout_s)
        elif fam == "mistral":
            out[fam] = OpenAICompatibleProvider("mistral", "https://api.mistral.ai/v1",
                                                os.environ["MISTRAL_API_KEY"], s.timeout_s)
        elif fam.startswith("ollama-"):
            base = os.environ["OLLAMA_BASE_URL"].rstrip("/")
            out[fam] = OpenAICompatibleProvider("ollama", base if base.endswith("/v1") else base + "/v1",
                                                timeout=float(os.getenv("OLLAMA_TIMEOUT_S", "90")))
    return out
