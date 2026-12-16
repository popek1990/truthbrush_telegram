"""Optional translation of posts via Anthropic Claude, OpenAI GPT, or Google Translate.

TRANSLATE_PROVIDER (``anthropic`` | ``openai`` | ``google``) picks the primary
backend; unset auto-detects (OpenAI, then Anthropic, then Google). The translator
builds an ordered chain: the primary first, then the other LLM as plan B (when its
key is set) and Google Translate as the last resort. A backend that errors, is out
of credit or returns empty automatically fails over to the next one in the chain.
"""

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path

from loguru import logger

# Keep a single translation from blocking the poll loop for minutes.
TIMEOUT_SECONDS = 30
MAX_RETRIES = 2
MAX_TOKENS = 2000

# Which backend to use: "anthropic" | "openai" | "google" (empty = auto-detect).
TRANSLATE_PROVIDER = (os.getenv("TRANSLATE_PROVIDER") or "").strip().lower()

OPENAI_API_KEY = os.getenv("OPENAI_API_KEY")
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")

ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY")
# Translation is a simple task, so the cheapest Claude is the sensible default.
ANTHROPIC_MODEL = os.getenv("ANTHROPIC_MODEL", "claude-haiku-5-5")

USAGE_FILE = os.getenv("USAGE_FILE", "/data/usage.json")

# Pricing per 1M tokens (USD). OpenAI checked from OpenAI pricing; Claude from
# tgramAI benchmark note (platform.claude.com/docs pricing, 2026-12-08).
MODEL_PRICING = {
    "gpt-4o-mini": {"input": 0.15, "output": 0.60},
    "gpt-4o": {"input": 2.50, "output": 10.00},
    "gpt-4.1-mini": {"input": 0.40, "output": 1.60},
    "gpt-4.1": {"input": 2.00, "output": 8.00},
    "claude-haiku-5-5": {"input": 0.10, "output": 0.50},
    "claude-sonnet-5-5": {"input": 2.00, "output": 10.00},
    "claude-opus-5-5": {"input": 4.00, "output": 20.00},
    "google-translate": {"input": 0.00, "output": 0.00},
}


class UsageTracker:
    """Tracks translation API usage and costs."""

    def __init__(self, usage_file: str = USAGE_FILE):
        self.usage_file = Path(usage_file)
        self._data = self._load()

    def _load(self) -> dict:
        if self.usage_file.exists():
            try:
                with open(self.usage_file, "r") as f:
                    return json.load(f)
            except (json.JSONDecodeError, OSError):
                return {"total": {}, "daily": {}}
        return {"total": {}, "daily": {}}

    def _save(self) -> None:
        """Atomically write usage data (write tmp → os.replace), like state.py."""
        self.usage_file.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                dir=self.usage_file.parent,
                prefix=".usage_",
                suffix=".tmp",
            )
            with os.fdopen(fd, "w") as f:
                json.dump(self._data, f, indent=2)
            os.replace(tmp_path, self.usage_file)
        except OSError as e:
            logger.warning(f"Failed to save usage data: {e}")
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    def record(self, model: str, input_tokens: int, output_tokens: int) -> None:
        pricing = MODEL_PRICING.get(model, {"input": 0, "output": 0})
        cost = (input_tokens * pricing["input"] + output_tokens * pricing["output"]) / 1_000_000
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Update totals
        if model not in self._data["total"]:
            self._data["total"][model] = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        self._data["total"][model]["requests"] += 1
        self._data["total"][model]["input_tokens"] += input_tokens
        self._data["total"][model]["output_tokens"] += output_tokens
        self._data["total"][model]["cost_usd"] = round(self._data["total"][model]["cost_usd"] + cost, 6)

        # Update daily
        if today not in self._data["daily"]:
            self._data["daily"][today] = {}
        if model not in self._data["daily"][today]:
            self._data["daily"][today][model] = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}
        self._data["daily"][today][model]["requests"] += 1
        self._data["daily"][today][model]["input_tokens"] += input_tokens
        self._data["daily"][today][model]["output_tokens"] += output_tokens
        self._data["daily"][today][model]["cost_usd"] = round(self._data["daily"][today][model]["cost_usd"] + cost, 6)

        self._save()
        logger.info(f"Translation cost: ${cost:.6f} | {model} {input_tokens}in/{output_tokens}out | daily: ${self._data['daily'][today][model]['cost_usd']:.4f} | total: ${self._data['total'][model]['cost_usd']:.4f}")


class PostTranslator:
    """Translates text to a target language through an ordered chain of backends.

    TRANSLATE_PROVIDER picks the primary backend (anthropic | openai | google);
    when unset it auto-detects (OpenAI, then Anthropic, then Google). When the
    primary is an LLM, the other LLM (when its key is set) is added as plan B and
    Google Translate as the last resort, so a provider that is down or out of
    credit automatically fails over to the next one in the chain.
    """

    def __init__(self, target_lang: str = "pl"):
        self.target_lang = target_lang
        self._anthropic_client = None
        self._openai_client = None
        self._google_translator = None
        self._usage = UsageTracker()
        # Ordered (name, model, fn) tried until one returns a translation.
        self._backends = []

        for name in self._chain_order(self._resolve_provider()):
            try:
                if name == "anthropic" and ANTHROPIC_API_KEY:
                    from anthropic import Anthropic
                    self._anthropic_client = Anthropic(
                        api_key=ANTHROPIC_API_KEY, timeout=TIMEOUT_SECONDS, max_retries=MAX_RETRIES)
                    self._backends.append(("anthropic", ANTHROPIC_MODEL, self._translate_anthropic))
                elif name == "openai" and OPENAI_API_KEY:
                    from openai import OpenAI
                    self._openai_client = OpenAI(
                        api_key=OPENAI_API_KEY, timeout=TIMEOUT_SECONDS, max_retries=MAX_RETRIES)
                    self._backends.append(("openai", OPENAI_MODEL, self._translate_openai))
                elif name == "google":
                    from deep_translator import GoogleTranslator
                    self._google_translator = GoogleTranslator(source="auto", target=target_lang)
                    self._backends.append(("google-translate", "google-translate", self._translate_google))
            except Exception as e:
                logger.warning(f"Translator backend {name!r} unavailable, skipping: {e}")

        if not self._backends and self._google_translator is None:
            try:
                from deep_translator import GoogleTranslator
                self._google_translator = GoogleTranslator(source="auto", target=target_lang)
                self._backends.append(("google-translate", "google-translate", self._translate_google))
            except Exception as e:
                logger.error(f"No translation backend available: {e}")

        chain = " → ".join(name for name, _m, _f in self._backends) or "(none)"
        logger.info(f"Translator chain → {target_lang}: {chain}")

    @staticmethod
    def _resolve_provider() -> str:
        """Pick the primary backend from TRANSLATE_PROVIDER, falling back to google when its key is missing."""
        requested = TRANSLATE_PROVIDER
        if requested:
            if requested == "anthropic" and not ANTHROPIC_API_KEY:
                logger.warning("TRANSLATE_PROVIDER=anthropic but ANTHROPIC_API_KEY is unset; using Google Translate")
                return "google"
            if requested == "openai" and not OPENAI_API_KEY:
                logger.warning("TRANSLATE_PROVIDER=openai but OPENAI_API_KEY is unset; using Google Translate")
                return "google"
            if requested not in ("anthropic", "openai", "google"):
                logger.warning(f"Unknown TRANSLATE_PROVIDER={requested!r}; using Google Translate")
                return "google"
            return requested
        # Auto-detect: keep the previous OpenAI-first behaviour for existing deployments.
        if OPENAI_API_KEY:
            return "openai"
        if ANTHROPIC_API_KEY:
            return "anthropic"
        return "google"

    @staticmethod
    def _chain_order(provider: str) -> list:
        """Primary first, then the other LLM as plan B, then Google as last resort.
        A Google primary stays Google only (no LLM failover)."""
        if provider == "anthropic":
            return ["anthropic", "openai", "google"]
        if provider == "openai":
            return ["openai", "anthropic", "google"]
        return ["google"]

    def _system_prompt(self) -> str:
        return (
            f"You are a translator. Translate the following text to {self.target_lang}. "
            "Keep it natural and fluent. Preserve names, @handles, hashtags, "
            "and URLs exactly as they are. Return ONLY the translation, nothing else."
        )

    def _translate_anthropic(self, text: str, model: str) -> str:
        """Translate using Anthropic Claude (Messages API)."""
        response = self._anthropic_client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            # Bez temperature: obecne modele Claude odrzucają ten parametr
            # (invalid_request_error: "`temperature` is deprecated for this model").
            system=self._system_prompt(),
            messages=[{"role": "user", "content": text}],
        )
        usage = response.usage
        self._usage.record(model, usage.input_tokens, usage.output_tokens)

        # If the model hit the token cap the translation is cut off — returning a
        # truncated translation is worse than the original, so fail over instead.
        if response.stop_reason == "max_tokens":
            raise ValueError("translation truncated (stop_reason=max_tokens)")

        parts = [block.text for block in response.content if getattr(block, "type", None) == "text"]
        return "".join(parts).strip()

    def _translate_openai(self, text: str, model: str) -> str:
        """Translate using OpenAI GPT."""
        response = self._openai_client.chat.completions.create(
            model=model,
            messages=[
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": text},
            ],
            temperature=0.3,
            max_tokens=MAX_TOKENS,
        )
        usage = response.usage
        self._usage.record(model, usage.prompt_tokens, usage.completion_tokens)

        choice = response.choices[0]
        # If the model hit the token cap the translation is cut off — fail over.
        if choice.finish_reason == "length":
            raise ValueError("translation truncated (finish_reason=length)")
        return choice.message.content.strip()

    def _translate_google(self, text: str, model: str = "google-translate") -> str:
        """Translate using Google Translate (free, last-resort fallback)."""
        truncated = text[:4500] if len(text) > 4500 else text
        self._usage.record("google-translate", len(truncated), len(truncated))
        return self._google_translator.translate(truncated)

    def translate(self, text: str) -> str:
        """Translate text through the backend chain. Returns the original if every
        backend fails (e.g. primary down and fallbacks also unavailable)."""
        if not text or not text.strip():
            return text
        for name, model, fn in self._backends:
            try:
                translated = fn(text, model)
            except Exception as e:
                logger.warning(f"Translation via {name} failed, trying next backend: "
                               f"{type(e).__name__}: {e}")
                continue
            if translated:
                return translated
            logger.warning(f"Translation via {name} returned empty, trying next backend")
        return text
