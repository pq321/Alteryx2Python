"""Generated audit logger and stage summaries."""

from __future__ import annotations

import textwrap


def render_audit_utils_py() -> str:
    """Emit a framework-free stdlib logging module for step-by-step pipeline auditing."""
    return (
        textwrap.dedent(
            '''
        """Step-by-step pipeline auditing utilities backed by Python stdlib logging."""

        from __future__ import annotations

        from datetime import datetime, timezone
        from importlib.resources import files
        import json
        import logging
        from pathlib import Path
        import sys
        import time
        from uuid import uuid4

        import pandas as pd

        PACKAGE_DIR = Path(__file__).resolve().parent
        _SENSITIVE_KEYS = ("password", "secret", "token", "api_key", "apikey", "credential", "cookie", "authorization")
        _LEVEL_MAP = {
            "DEBUG": logging.DEBUG,
            "INFO": logging.INFO,
            "WARNING": logging.WARNING,
            "WARN": logging.WARNING,
            "ERROR": logging.ERROR,
        }


        _METADATA = json.loads(files(__package__).joinpath("audit.json").read_text(encoding="utf-8"))
        _STAGE_AUDIT = _METADATA["stages"]
        SOURCE_LABELS = _METADATA["labels"]


        def _redact_params(params: dict | None) -> dict:
            if not params:
                return {}
            redacted: dict = {}
            for key, val in params.items():
                low = str(key).lower()
                redacted[str(key)] = "***REDACTED***" if any(part in low for part in _SENSITIVE_KEYS) else val
            return redacted


        def _frame_shape(frame: pd.DataFrame) -> dict:
            return {
                "rows": int(len(frame)),
                "cols": int(len(frame.columns)),
                "columns": [str(col) for col in frame.columns],
            }


        def _extract_frames(value: object) -> list[pd.DataFrame]:
            if isinstance(value, pd.DataFrame):
                return [value]
            if isinstance(value, (tuple, list)):
                return [item for item in value if isinstance(item, pd.DataFrame)]
            if isinstance(value, dict):
                return [item for item in value.values() if isinstance(item, pd.DataFrame)]
            return []


        class _AuditFormatter(logging.Formatter):
            def __init__(self, fmt_mode: str) -> None:
                super().__init__()
                self.fmt_mode = fmt_mode

            def format(self, record: logging.LogRecord) -> str:
                payload = getattr(record, "audit_payload", None)
                if self.fmt_mode == "jsonl":
                    if payload is None:
                        payload = {
                            "kind": "log",
                            "logger": record.name,
                            "level": record.levelname,
                            "message": record.getMessage(),
                            "timestamp": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
                        }
                    return json.dumps(payload, ensure_ascii=False, default=str)
                ts = datetime.fromtimestamp(record.created).strftime("%Y-%m-%d %H:%M:%S")
                return f"[{ts}] {record.levelname:<5} {record.getMessage()}"


        class AuditLogger:
            """Structured and human-readable step auditor for migrated data pipelines."""

            def __init__(
                self,
                *,
                enabled: bool = True,
                level: str = "INFO",
                fmt_mode: str = "text",
                log_file: str | Path | None = None,
                scope: str | None = None,
            ) -> None:
                self.run_id = uuid4().hex[:8]
                self.scope = scope
                self.records: list[dict] = []
                self._step_counter = 0
                self.output_groups = {}
                self._started_perf = time.perf_counter()
                norm_level = str(level or "INFO").strip().upper()
                self.enabled = bool(enabled) and norm_level != "OFF"
                self._handlers: list[logging.Handler] = []
                self._workflow_loggers: list[tuple[logging.Logger, int, bool]] = []
                self._logger = logging.getLogger(f"pipeline.audit.{self.run_id}" + (f".{scope}" if scope else ""))
                self._logger.propagate = False
                self._logger.handlers.clear()

                if self.enabled:
                    py_level = _LEVEL_MAP.get(norm_level, logging.INFO)
                    self._logger.setLevel(py_level)
                    stream_handler = logging.StreamHandler(sys.stderr)
                    stream_handler.setLevel(py_level)
                    stream_handler.setFormatter(_AuditFormatter(fmt_mode))
                    self._logger.addHandler(stream_handler)
                    self._handlers.append(stream_handler)

                    if log_file:
                        file_path = Path(log_file)
                        if not file_path.is_absolute():
                            file_path = (PACKAGE_DIR / file_path).resolve()
                        file_path.parent.mkdir(parents=True, exist_ok=True)
                        file_fmt = "jsonl" if file_path.suffix.lower() == ".jsonl" and fmt_mode == "text" else fmt_mode
                        file_handler = logging.FileHandler(file_path, encoding="utf-8")
                        file_handler.setLevel(py_level)
                        file_handler.setFormatter(_AuditFormatter(file_fmt))
                        self._logger.addHandler(file_handler)
                        self._handlers.append(file_handler)

                    for name in ("workflow.python", "workflow.message"):
                        logger = logging.getLogger(name)
                        self._workflow_loggers.append((logger, logger.level, logger.propagate))
                        logger.setLevel(py_level)
                        logger.propagate = False
                        for handler in self._handlers:
                            logger.addHandler(handler)

            def _emit(self, py_level: int, text_msg: str, payload: dict) -> None:
                self.records.append(payload)
                if self.enabled:
                    prefix = f"[run={self.run_id}" + (f" scope={self.scope}] " if self.scope else "] ")
                    self._logger.log(py_level, prefix + text_msg, extra={"audit_payload": payload})

            def close(self) -> None:
                for logger, level, propagate in self._workflow_loggers:
                    for handler in self._handlers:
                        logger.removeHandler(handler)
                    logger.setLevel(level)
                    logger.propagate = propagate
                self._workflow_loggers.clear()
                for handler in list(self._handlers):
                    self._logger.removeHandler(handler)
                    try:
                        handler.flush()
                        handler.close()
                    except OSError:
                        pass
                self._handlers.clear()

            def start_pipeline(self, *, parameters: dict | None = None) -> None:
                self._started_perf = time.perf_counter()
                safe_params = _redact_params(parameters)
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_start",
                    "status": "started",
                    "parameters": safe_params,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                param_text = f" | params={safe_params}" if safe_params else ""
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(lvl, f"START pipeline{param_text}", payload)

            def record_io(
                self,
                kind: str,
                key: str,
                tool_label: str,
                df: pd.DataFrame,
                path: Path | str | dict[Path, str | None] | None,
                duration_ms: float,
                *,
                matched: int = 1,
                skipped: int = 0,
            ) -> None:
                self._step_counter += 1
                shape = _frame_shape(df)
                if isinstance(path, dict):
                    self.output_groups[key] = {file.name: group for file, group in path.items()}
                    path = next(iter(path)) if len(path) == 1 else None
                artifact_name = Path(path).name if path else key
                if kind == "output" and path:
                    self.output_groups.setdefault(key, {}).setdefault(artifact_name, None)
                direction = "<-" if kind in {"input", "reference"} else "->"
                col_preview = shape["columns"][:6]
                col_str = "[" + ", ".join(col_preview) + (", ..." if len(shape["columns"]) > 6 else "") + "]"
                tool_part = f" ({tool_label})" if tool_label else ""
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": self._step_counter,
                    "kind": kind,
                    "step": key,
                    "tool": tool_label,
                    "status": "ok",
                    "rows": shape["rows"],
                    "cols": shape["cols"],
                    "matched": matched,
                    "skipped": skipped,
                    "columns": shape["columns"],
                    "artifact": artifact_name,
                    "artifact_path": str(path) if path else None,
                    "duration_ms": round(duration_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                if kind == "output" and path and isinstance(df, pd.DataFrame):
                    widths = {field["name"]: field["size"] for field in df.attrs.get("alteryx_schema", ())
                              if field.get("type") in {"String", "WString", "V_String", "V_WString"}
                              and field.get("size") and field.get("name") in df.columns}
                    if widths:
                        payload["string_widths"] = widths
                self._emit(
                    lvl,
                    f"[Step {self._step_counter}] {kind.upper()} {key}{tool_part} | {shape['rows']} rows x {shape['cols']} cols {col_str} {direction} {artifact_name} ({duration_ms:.2f} ms)",
                    payload,
                )

            def run_stage(self, func, /, *args, _stage=None, **kwargs):
                name, label, description = self._stage_metadata(func, _stage)
                return self.run_step(name, label, description, func, *args, **kwargs)

            def skip_stage(self, func, *, _stage=None):
                name, label, description = self._stage_metadata(func, _stage)
                self.skip_step(name, label, description)

            @staticmethod
            def _stage_metadata(func, stage):
                name = stage or func.__name__
                doc = (func.__doc__ or "").strip()
                label, description = _STAGE_AUDIT.get(name, ("CustomStage", (doc or name).splitlines()[0]))
                return name, label, description

            def run_step(self, step_name: str, tool_label: str, description: str, func, /, *args, **kwargs):
                self._step_counter += 1
                step_idx = self._step_counter
                in_frames = [arg for arg in args if isinstance(arg, pd.DataFrame)]
                in_shapes = [_frame_shape(f) for f in in_frames]
                step_params = _redact_params({k: v for k, v in kwargs.items() if k != "config" and not isinstance(v, pd.DataFrame)})
                t0 = time.perf_counter()
                try:
                    result = func(*args, **kwargs)
                except Exception as exc:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    err_payload = {
                        "run_id": self.run_id,
                        "scope": self.scope,
                        "step_index": step_idx,
                        "kind": "transform",
                        "step": step_name,
                        "tool": tool_label,
                        "summary": description,
                        "status": "failed",
                        "inputs": in_shapes,
                        "parameters": step_params,
                        "error_type": type(exc).__name__,
                        "error": str(exc),
                        "duration_ms": round(elapsed_ms, 2),
                        "timestamp": datetime.now(timezone.utc).isoformat(),
                    }
                    self._emit(
                        logging.ERROR,
                        f"[Step {step_idx}] FAIL {step_name} ({tool_label}) | {description} | {type(exc).__name__}: {exc} ({elapsed_ms:.2f} ms)",
                        err_payload,
                    )
                    raise

                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                out_frames = _extract_frames(result)
                out_shapes = [_frame_shape(f) for f in out_frames]

                row_delta: int | None = None
                cols_added: list[str] = []
                cols_removed: list[str] = []
                if len(in_shapes) == 1 and len(out_shapes) == 1:
                    row_delta = out_shapes[0]["rows"] - in_shapes[0]["rows"]
                    in_col_set = set(in_shapes[0]["columns"])
                    out_col_set = set(out_shapes[0]["columns"])
                    cols_added = [c for c in out_shapes[0]["columns"] if c not in in_col_set]
                    cols_removed = [c for c in in_shapes[0]["columns"] if c not in out_col_set]
                    details = [f"rows {row_delta:+d}"]
                    if cols_added:
                        details.append(f"+cols={cols_added[:5]}" + ("..." if len(cols_added) > 5 else ""))
                    if cols_removed:
                        details.append(f"-cols={cols_removed[:5]}" + ("..." if len(cols_removed) > 5 else ""))
                    shape_msg = f"{in_shapes[0]['rows']}x{in_shapes[0]['cols']} -> {out_shapes[0]['rows']}x{out_shapes[0]['cols']} ({', '.join(details)})"
                else:
                    in_str = "[" + ", ".join(f"{s['rows']}x{s['cols']}" for s in in_shapes) + "]" if in_shapes else "0"
                    out_str = (
                        f"{out_shapes[0]['rows']}x{out_shapes[0]['cols']}"
                        if len(out_shapes) == 1
                        else "[" + ", ".join(f"{s['rows']}x{s['cols']}" for s in out_shapes) + "]"
                    )
                    shape_msg = f"{in_str} -> {out_str}"

                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": step_idx,
                    "kind": "transform",
                    "step": step_name,
                    "tool": tool_label,
                    "summary": description,
                    "status": "ok",
                    "inputs": in_shapes,
                    "outputs": out_shapes,
                    "row_delta": row_delta,
                    "columns_added": cols_added,
                    "columns_removed": cols_removed,
                    "parameters": step_params,
                    "duration_ms": round(elapsed_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"[Step {step_idx}] STEP {step_name} ({tool_label}) | {description} | {shape_msg} ({elapsed_ms:.2f} ms)",
                    payload,
                )
                return result

            def skip_step(
                self,
                step_name: str,
                tool_label: str,
                description: str,
                *,
                reason: str = "guard_condition_false",
            ) -> None:
                self._step_counter += 1
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "step_index": self._step_counter,
                    "kind": "skip",
                    "step": step_name,
                    "tool": tool_label,
                    "summary": description,
                    "status": "skipped",
                    "reason": reason,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"[Step {self._step_counter}] SKIP {step_name} ({tool_label}) | {description} | reason={reason}",
                    payload,
                )

            def finish_pipeline(self, *, outputs: dict | None = None) -> None:
                total_ms = (time.perf_counter() - self._started_perf) * 1000.0
                out_names = {k: Path(v).name if isinstance(v, (Path, str)) else str(v) for k, v in (outputs or {}).items()}
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_end",
                    "status": "completed",
                    "steps_executed": self._step_counter,
                    "outputs": out_names,
                    "output_groups": {
                        **self.output_groups,
                        **{key: value for key, value in (outputs or {}).items() if isinstance(value, dict)},
                    },
                    "duration_ms": round(total_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                lvl = logging.DEBUG if self.scope else logging.INFO
                self._emit(
                    lvl,
                    f"DONE pipeline | steps={self._step_counter} | outputs={len(out_names)} | total={total_ms:.2f} ms",
                    payload,
                )
                self.close()

            def fail_pipeline(self, error: BaseException) -> None:
                total_ms = (time.perf_counter() - self._started_perf) * 1000.0
                payload = {
                    "run_id": self.run_id,
                    "scope": self.scope,
                    "kind": "pipeline_end",
                    "status": "failed",
                    "steps_executed": self._step_counter,
                    **({"output_groups": self.output_groups} if self.output_groups else {}),
                    "error_type": type(error).__name__,
                    "error": str(error),
                    "duration_ms": round(total_ms, 2),
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                }
                self._emit(
                    logging.ERROR,
                    f"FAIL pipeline | steps={self._step_counter} | {type(error).__name__}: {error} | total={total_ms:.2f} ms",
                    payload,
                )
                self.close()


        def create_audit_logger(config: dict | None = None, *, scope: str | None = None) -> AuditLogger:
            log_cfg = (config or {}).get("logging") or {}
            return AuditLogger(
                enabled=bool(log_cfg.get("enabled", True)),
                level=str(log_cfg.get("level", "INFO")),
                fmt_mode=str(log_cfg.get("format", "text")).strip().lower() or "text",
                log_file=log_cfg.get("file") or None,
                scope=scope,
            )
        '''
        )
        .lstrip()
    )
