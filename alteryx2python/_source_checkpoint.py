"""Durable per-source results and atomic report writes for portfolio commands."""
from __future__ import annotations

import json
import os
from pathlib import Path
from threading import Lock
from uuid import uuid4


def atomic_text(path: Path, content: str) -> None:
    temp = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp.write_text(content, encoding="utf-8")
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def atomic_json(path: Path, payload) -> None:
    atomic_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


class CheckpointCompatibilityError(ValueError):
    """The saved results cannot be reused with the requested scan options."""


class SourceCheckpoint:
    def __init__(self, output_dir: Path, *, resume: bool, compatibility: dict | None = None,
                 allow_existing: bool = False):
        if output_dir.exists() and (not output_dir.is_dir()
                                    or (not (resume or allow_existing) and any(output_dir.iterdir()))):
            raise FileExistsError(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        self.path = output_dir / "checkpoint.jsonl"
        self.records: dict[str, dict] = {}
        self._lock = Lock()
        if compatibility is not None:
            metadata_path = output_dir / "checkpoint-metadata.json"
            if resume and metadata_path.exists():
                saved = json.loads(metadata_path.read_text(encoding="utf-8"))
                for key, value in compatibility.items():
                    if key not in saved or saved[key] != value:
                        raise CheckpointCompatibilityError(
                            f"Checkpoint {key} mismatch: saved {saved.get(key)!r}, requested {value!r}"
                        )
            elif resume and self.path.exists() and self.path.stat().st_size:
                raise CheckpointCompatibilityError(
                    "Checkpoint has no compatibility metadata; use --rescan or a new output directory"
                )
            else:
                atomic_json(metadata_path, compatibility)
        if resume and self.path.exists():
            self.reload()
        else:
            self.path.touch()

    def reload(self) -> None:
        self.records.clear()
        with self.path.open("r+b") as stream:
            while line := stream.readline():
                try:
                    record = json.loads(line)
                except (json.JSONDecodeError, UnicodeDecodeError):
                    if line.endswith(b"\n"):
                        raise
                    # Remove a torn tail before any new record is appended.
                    stream.truncate(stream.tell() - len(line))
                    break
                self.records[record["source"]] = record
                if not line.endswith(b"\n"):
                    stream.write(b"\n")
                    break

    def append(self, source: str, rows: list[dict], **metadata) -> None:
        record = {"source": source, "rows": rows, **metadata}
        line = json.dumps(record, ensure_ascii=False) + "\n"
        with self._lock, self.path.open("a", encoding="utf-8", newline="\n") as stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
            self.records[source] = record
