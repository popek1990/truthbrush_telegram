"""Optional translation of posts via Anthropic Claude, OpenAI GPT, or Google Translate fallback.

Provider is chosen with the TRANSLATE_PROVIDER env var (``anthropic`` | ``openai`` |
``google``). When unset, it auto-detects: OpenAI if OPENAI_API_KEY is set (keeps the
previous behaviour), otherwise Anthropic if ANTHROPIC_API_KEY is set, otherwise the free
Google Translate fallback. A provider whose API key is missing falls back to Google Translate.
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
    """Translates text to a target language.

    Backend selected via TRANSLATE_PROVIDER (anthropic | openai | google); when unset,
    prefers OpenAI, then Anthropic, then the free Google Translate fallback.
    """

    def __init__(self, target_lang: str = "pl"):
        self.target_lang = target_lang
        self._anthropic_client = None
        self._openai_client = None
        self._google_translator = None
        self._model = "google-translate"
        self._usage = UsageTracker()

        provider = self._resolve_provider()

        if provider == "anthropic":
            from anthropic import Anthropic
            self._anthropic_client = Anthropic(
                api_key=ANTHROPIC_API_KEY,
                timeout=TIMEOUT_SECONDS,
                max_retries=MAX_RETRIES,
            )
            self._model = ANTHROPIC_MODEL
            logger.info(f"Translator: Anthropic {self._model} → {target_lang}")
        elif provider == "openai":
            from openai import OpenAI
            self._openai_client = OpenAI(
                api_key=OPENAI_API_KEY,
                timeout=TIMEOUT_SECONDS,
                max_retries=MAX_RETRIES,
            )
            self._model = OPENAI_MODEL
            logger.info(f"Translator: OpenAI {self._model} → {target_lang}")
        else:
            from deep_translator import GoogleTranslator
            self._google_translator = GoogleTranslator(source="auto", target=target_lang)
            logger.info(f"Translator: Google Translate → {target_lang}")

    @staticmethod
    def _resolve_provider() -> str:
        """Pick the backend from TRANSLATE_PROVIDER, falling back to google when its key is missing."""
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

    def _system_prompt(self) -> str:
        return (
            f"You are a translator. Translate the following text to {self.target_lang}. "
            "Keep it natural and fluent. Preserve names, @handles, hashtags, "
            "and URLs exactly as they are. Return ONLY the translation, nothing else."
        )

    def _translate_anthropic(self, text: str) -> str:
        """Translate using Anthropic Claude (Messages API)."""
        response = self._anthropic_client.messages.create(
            model=self._model,
            max_tokens=MAX_TOKENS,
            temperature=0.3,
            system=self._system_prompt(),
            messages=[{"role": "user", "content": text}],
        )
        usage = response.usage
        self._usage.record(self._model, usage.input_tokens, usage.output_tokens)

        # If the model hit the token cap the translation is cut off — returning a
        # truncated translation is worse than the original, so fall back to it.
        if response.stop_reason == "max_tokens":
            logger.warning(
                "Translation hit the token limit and was truncated; using original text"
            )
            raise ValueError("translation truncated (stop_reason=max_tokens)")

        parts = [block.text for block in response.content if getattr(block, "type", None) == "text"]
        return "".join(parts).strip()

    def _translate_openai(self, text: str) -> str:
        """Translate using OpenAI GPT."""
        response = self._openai_client.chat.completions.create(
            model=self._model,
            messages=[
                {"role": "system", "content": self._system_prompt()},
                {"role": "user", "content": text},
            ],
            temperature=0.3,
            max_tokens=MAX_TOKENS,
        )
        usage = response.usage
        self._usage.record(self._model, usage.prompt_tokens, usage.completion_tokens)

        choice = response.choices[0]
        # If the model hit the token cap the translation is cut off — returning a
        # truncated translation is worse than the original, so fall back to it.
        if choice.finish_reason == "length":
            logger.warning(
                "Translation hit the token limit and was truncated; using original text"
            )
            raise ValueError("translation truncated (finish_reason=length)")
        return choice.message.content.strip()

    def _translate_google(self, text: str) -> str:
        """Translate using Google Translate (free fallback)."""
        truncated = text[:4500] if len(text) > 4500 else text
        self._usage.record("google-translate", len(truncated), len(truncated))
        return self._google_translator.translate(truncated)

    def translate(self, text: str) -> str:
        """Translate text. Returns original if translation fails."""
        if not text or not text.strip():
            return text

        try:
            if self._anthropic_client:
                translated = self._translate_anthropic(text)
            elif self._openai_client:
                translated = self._translate_openai(text)
            else:
                translated = self._translate_google(text)

            if translated:
                return translated
            return text
        except Exception as e:
            logger.warning(f"Translation failed, using original text: {e}")
            return text
