"""Role-specific Codex requests and observations. A request is never a receipt."""

import json
import os
import re
from pathlib import Path
from typing import Literal, get_args

from pydantic import BaseModel, ConfigDict, Field

Role = Literal["lead", "dev", "review", "integrated_review"]
Effort = Literal["low", "medium", "high", "xhigh", "max"]
EFFORTS = get_args(Effort)
DEFAULT_MODEL = "gpt-6.3-astra"
DEFAULT_EFFORTS: dict[Role, Effort] = {
    "lead": "max",
    "dev": "xhigh",
    "review": "high",
    "integrated_review": "max",
}


class Choice(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    model: str = Field(pattern=r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,99}$")
    effort: Effort


Choices = dict[Role, Choice]


def defaults(settings):
    return {
        role: Choice(model=settings.model or DEFAULT_MODEL, effort=settings.reasoning_effort or effort)
        for role, effort in DEFAULT_EFFORTS.items()
    } | settings.role_models


def role(row):
    return "integrated_review" if row.get("integrated") else row["role"]


def codex_home():
    return Path(os.getenv("CODEX_HOME", Path.home() / ".codex"))


def catalog():
    """Return only the model IDs and supported ordinary effort levels from this Codex install."""
    try:
        models = json.loads((codex_home() / "models_cache.json").read_text())["models"]
        return {
            m["slug"]: levels
            for m in models
            if m.get("visibility") == "list"
            and (
                levels := [
                    v["effort"] for v in m["supported_reasoning_levels"] if v["effort"] in EFFORTS
                ]
            )
        }
    except (ValueError, KeyError, AttributeError, TypeError, OSError):
        return {}


def validate(choices):
    supported = catalog()
    for choice in choices.values():
        if choice.model in supported and choice.effort not in supported[choice.model]:
            raise ValueError(f"{choice.model} 不支持 {choice.effort} 推理强度")


def cli_receipt(directory, thread):
    """Only read configuration from the turn started in this invocation's unique client directory."""
    if not thread or not re.fullmatch(r"[a-fA-F0-9-]{32,36}", thread):
        return {}
    sessions = codex_home() / "sessions"
    try:
        paths = list(sessions.glob(f"*/*/*/rollout-*-{thread}.jsonl"))
        if len(paths) != 1 or paths[0].resolve() != paths[0]:
            return {}
        last = {}
        with paths[0].open("rb") as file:
            for line in file:
                if b'"turn_context"' not in line[:160]:
                    continue
                item = json.loads(line)
                p = item["payload"]
                if item["type"] == "turn_context" and p.get("cwd") == str(directory / "client"):
                    last = p
        return {k: last[k] for k in ("model", "effort") if last.get(k)}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
