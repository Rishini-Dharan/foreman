"""Obsidian vault (plain markdown folder): search, read, and save notes."""

from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from ..events import Event, Tool
from ..shaping import clip


class KBConnector:
    name = "kb"

    def __init__(self, path: str) -> None:
        self.root = Path(path) if path else None

    def available(self) -> tuple[bool, str]:
        ok = bool(self.root and self.root.is_dir())
        return ok, "" if ok else "kb_path not set or missing"

    def _root(self) -> Path:
        if self.root is None:
            raise ValueError("kb_path not set")
        return self.root

    def _safe(self, rel: str) -> Path:
        root = self._root()
        p = (root / rel).resolve()
        root_resolved = root.resolve()
        if root_resolved not in p.parents and p != root_resolved:
            raise ValueError("path escapes the vault")
        return p

    def collect(self, since: datetime) -> list[Event]:
        root = self._root()
        out: list[Event] = []
        for f in root.rglob("*.md"):
            if ".obsidian" in f.parts or not f.is_file():
                continue
            when = datetime.fromtimestamp(f.stat().st_mtime).astimezone()
            if when >= since:
                out.append(
                    Event(
                        "kb",
                        "note_edited",
                        f.stem,
                        when,
                        project=str(f.parent.relative_to(root)),
                    )
                )
        return out

    def search(self, query: str, limit: int = 8) -> str:
        root = self._root()
        terms = [t.lower() for t in re.findall(r"\w+", query) if len(t) > 2]
        scored: list[tuple[int, str, str]] = []
        for f in root.rglob("*.md"):
            if ".obsidian" in f.parts or not f.is_file():
                continue
            text = f.read_text(encoding="utf-8", errors="ignore")
            low = text.lower()
            score = sum(low.count(t) for t in terms) + 5 * sum(t in f.stem.lower() for t in terms)
            if score:
                line = next(
                    (ln.strip() for ln in text.splitlines() if any(t in ln.lower() for t in terms)),
                    "",
                )
                scored.append((score, f.relative_to(root).as_posix(), line[:160]))
        scored.sort(reverse=True)
        return "\n".join(f"{p} (score {s}): {ln}" for s, p, ln in scored[:limit]) or "(no matches)"

    def read(self, path: str, offset: int = 0) -> str:
        start = max(0, int(offset))
        text = self._safe(path).read_text(encoding="utf-8")[start:]
        return clip(text, 12000, f"call kb_read again with offset={start + 12000}")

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
                    "properties": {
                        "path": {"type": "string"},
                        "offset": {"type": "integer", "description": "start at this character"},
                    },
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
