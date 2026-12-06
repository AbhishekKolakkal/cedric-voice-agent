"""Load config.yaml from the project root.

With CEDRIC_ENV=production (set in the Docker image), config.production.yaml
is merged over it: only the keys it lists change (headless browser, bundled
Chromium, session limits, recording)."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parent.parent


def deep_merge(base: dict, over: dict) -> dict:
    out = dict(base)
    for k, v in (over or {}).items():
        out[k] = deep_merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def load_config(path: Path | None = None, env: str | None = None) -> dict[str, Any]:
    with open(path or ROOT / "config.yaml", encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    env = os.environ.get("CEDRIC_ENV", "") if env is None else env
    if env and path is None:
        overlay = ROOT / f"config.{env}.yaml"
        if overlay.exists():
            cfg = deep_merge(cfg, yaml.safe_load(overlay.read_text(encoding="utf-8")) or {})
    cfg["crm_base_url"] = cfg["crm_base_url"].rstrip("/")
    cfg.setdefault("browser", {})
    return cfg


def video_enabled(config: dict) -> bool:
    """The CRM video is on unless config video.enabled is false or CEDRIC_VIDEO=off."""
    return bool((config.get("video") or {}).get("enabled", True)) and \
        os.environ.get("CEDRIC_VIDEO", "").lower() not in ("0", "off", "false")
