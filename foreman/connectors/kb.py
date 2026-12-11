"""Obsidian vault (plain markdown folder): search, read, and save notes."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from ..events import Event, Tool


class KBConnector:
    name = "kb"

    def __init__(self, path: str):
        self.root = Path(path) if path else None

    def available(self) -> tuple[bool, str]:
        ok = bool(self.root and self.root.is_dir())
        return ok, "" if ok else "kb_path not set or missing"

    def _safe(self, rel: str) -> Path:
        p = (self.root / rel).resolve()
        if self.root.resolve() not in p.parents and p != self.root.resolve():
            raise ValueError("path escapes the vault")
        return p

    def collect(self, since: datetime) -> list[Event]:
        out = []
        for f in self.root.rglob("*.md"):
            if ".obsidian" in f.parts:
                continue
            when = datetime.fromtimestamp(f.stat().st_mtime).astimezone()
            if when >= since:
                out.append(
                    Event(
                        "kb",
                        "note_edited",
                        f.stem,
                        when,
                        project=str(f.parent.relative_to(self.root)),
                    )
                )
        return out

    def search(self, query: str, limit: int = 8) -> str:
        terms = [t.lower() for t in re.findall(r"\w+", query) if len(t) > 2]
        scored = []
        for f in self.root.rglob("*.md"):
            if ".obsidian" in f.parts:
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            low = text.lower()
            score = sum(low.count(t) for t in terms) + 5 * sum(t in f.stem.lower() for t in terms)
            if score:
                line = next(
                    (ln.strip() for ln in text.splitlines() if any(t in ln.lower() for t in terms)),
                    "",
                )
                scored.append((score, f.relative_to(self.root).as_posix(), line[:160]))
        scored.sort(reverse=True)
        return "\n".join(f"{p} (score {s}): {ln}" for s, p, ln in scored[:limit]) or "(no matches)"

    def read(self, path: str) -> str:
        return self._safe(path).read_text(encoding="utf-8")[:12000]

    def save(self, path: str, content: str) -> str:
        if not path.endswith(".md"):
            path += ".md"
        p = self._safe(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content, encoding="utf-8")
        return f"saved {path}"

    def tools(self) -> list[Tool]:
        return [
            Tool(
                "kb_search",
                "Keyword search over your notes vault.",
                {
                    "type": "object",
                    "properties": {"query": {"type": "string"}},
                    "required": ["query"],
                },
                self.search,
            ),
            Tool(
                "kb_read",
                "Read a note by vault-relative path.",
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                self.read,
            ),
            Tool(
                "kb_save",
                "Create or overwrite a note in the vault.",
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                },
                self.save,
                writes=True,
            ),
        ]
