"""Create the chat model from config.yaml (provider-swappable via init_chat_model)."""
from __future__ import annotations

import os

from dotenv import load_dotenv
from langchain.chat_models import init_chat_model

from app.config import ROOT, load_config

# Which environment variable each provider needs (for a clear startup error).
KEY_VARS = {"anthropic": "ANTHROPIC_API_KEY", "openai": "OPENAI_API_KEY",
            "google_genai": "GOOGLE_API_KEY"}


def make_llm(config: dict | None = None):
    load_dotenv(ROOT / ".env")
    cfg = (config or load_config()).get("llm", {})
    provider, model = cfg.get("provider", "anthropic"), cfg["model"]
    var = KEY_VARS.get(provider)
    if var and not os.environ.get(var):
        raise SystemExit(f"{var} is not set. Copy .env.example to .env and add your key.")
    kwargs = {"max_tokens": cfg["max_tokens"]} if cfg.get("max_tokens") else {}
    return init_chat_model(model, model_provider=provider, **kwargs)
