"""Versioned prompt registry.

Seed prompts live in prompts/<worker>.md with a `<!-- version: vN -->` header. An approved
improvement deploys a new version into the prompt_versions table and marks it ACTIVE; the
active DB version wins over the file.
"""
from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass

from dentrebair.config import PROMPTS_DIR
from dentrebair.persistence.db import Database

_VERSION_RE = re.compile(r"<!--\s*version:\s*([\w.-]+)\s*-->")


@dataclass(frozen=True)
class Prompt:
    worker: str
    version: str
    text: str

    @property
    def sha256(self) -> str:
        return hashlib.sha256(self.text.encode()).hexdigest()

    @property
    def label(self) -> str:
        return f"{self.worker}@{self.version}"


def load_file_prompt(worker: str) -> Prompt:
    path = PROMPTS_DIR / f"{worker}.md"
    text = path.read_text(encoding="utf-8")
    m = _VERSION_RE.search(text)
    version = m.group(1) if m else "v0"
    return Prompt(worker, version, _VERSION_RE.sub("", text).strip())


class PromptRegistry:
    def __init__(self, db: Database | None = None, overrides: dict[str, Prompt] | None = None):
        self.db = db
        self.overrides = overrides or {}

    def get(self, worker: str) -> Prompt:
        if worker in self.overrides:
            return self.overrides[worker]
        if self.db is not None:
            row = self.db.one("SELECT version, content FROM prompt_versions WHERE worker=%s AND status='ACTIVE'", (worker,))
            if row:
                return Prompt(worker, row["version"], row["content"])
        return load_file_prompt(worker)
