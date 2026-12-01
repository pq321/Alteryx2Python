"""Read native evidence through a common capture contract."""

from dataclasses import dataclass
import json
from pathlib import Path
from typing import Protocol

from alteryx2python.yxdb_amp import YxdbAmpError

from .runner import file_hash, native_render_artifacts, native_sink_artifacts, read_yxdb, verify_manifest


@dataclass(frozen=True)
class NativeCapture:
    status: str
    anchors: tuple[dict, ...] = ()
    artifacts: dict | None = None


class AnchorCaptureProvider(Protocol):
    def capture(self) -> NativeCapture: ...


@dataclass(frozen=True)
class OutputsOnlyCapture:
    directory: Path

    def capture(self) -> NativeCapture:
        manifest = verify_manifest(self.directory)
        sinks = native_sink_artifacts(self.directory, manifest)
        renders = native_render_artifacts(self.directory, manifest)
        complete = bool(sinks or renders) and sinks.keys() == manifest.get("sink_files", {}).keys()
        complete = complete and all(renders.values())
        return NativeCapture("readable" if complete else "incomplete",
                             artifacts={"sinks": sinks, "renders": renders})


@dataclass(frozen=True)
class TargetedProbeCapture:
    directory: Path
    anchors: tuple[tuple[str, str], ...]
    source_sha256: str | None = None

    def capture(self) -> NativeCapture:
        manifest = verify_manifest(self.directory)
        if self.source_sha256 is not None and manifest["source_sha256"] != self.source_sha256:
            raise ValueError("Targeted probes belong to a different workflow")
        evidence_path = self.directory / "designer-evidence.json"
        receipt_path = self.directory / "designer-run.json"
        if not evidence_path.is_file() and receipt_path.is_file():
            from .designer_evidence import record_designer_evidence

            receipt, = json.loads(receipt_path.read_text(encoding="utf-8-sig"))
            record_designer_evidence(self.directory, manifest, receipt, receipt_path=receipt_path,
                                     skip_amp_probes=True)
        evidence = json.loads(evidence_path.read_text(encoding="utf-8"))
        if evidence["status"] != "success" or evidence["instrumented_sha256"] != manifest["instrumented_sha256"]:
            raise ValueError("Targeted probes require a successful, matching Designer run")
        files = {
            (probe["node_id"], probe["anchor"]): self.directory / probe["file"]
            for probe in manifest["probes"] if probe.get("direction", "output") == "output"
        }
        results = []
        for node_id, anchor in self.anchors:
            row = {"node_id": node_id, "anchor": anchor}
            filename = files.get((node_id, anchor))
            try:
                if filename is None:
                    raise ValueError("No probe file is declared for the requested output anchor")
                digest = evidence["output_sha256"].get(filename.relative_to(self.directory).as_posix())
                if not digest or file_hash(filename) != digest:
                    raise ValueError("Probe file is missing or changed since the Designer run")
                snapshot = read_yxdb(filename)
                if file_hash(filename) != digest:
                    raise ValueError("Probe file changed while it was being read")
            except (OSError, ValueError, NotImplementedError, YxdbAmpError) as error:
                row.update(status="incomplete", reason=str(error))
            else:
                row.update(status="readable", native_snapshot=snapshot)
            results.append(row)
        complete = bool(results) and all(row["status"] == "readable" for row in results)
        return NativeCapture("readable" if complete else "incomplete", tuple(results))


@dataclass(frozen=True)
class BrowseEverywhereCapture:
    """Validate the complete response from the offline Designer cache reader."""

    response: Path
    anchors: tuple[tuple[str, str], ...]

    def capture(self) -> NativeCapture:
        rows = json.loads(self.response.read_text(encoding="utf-8-sig"))
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise ValueError("Designer cache reader returned invalid anchor records")
        actual = tuple((row.get("node_id"), row.get("anchor")) for row in rows)
        if not self.anchors or actual != self.anchors:
            raise ValueError("Designer cache reader did not return exactly the requested anchors")
        for row in rows:
            if row.get("status") != "readable":
                row.update(status="incomplete")
                continue
            fields, records = row.get("schema"), row.get("rows")
            if not isinstance(fields, list) or not all(isinstance(field, dict) and field.get("name") for field in fields):
                raise ValueError("Designer cache reader returned invalid field metadata")
            if not isinstance(records, list) or not all(
                isinstance(record, list) and len(record) == len(fields) for record in records
            ):
                raise ValueError("Designer cache reader returned malformed rows")
            if len(records) != row.get("total_rows") or len(records) != row.get("stored_rows"):
                row.update(status="incomplete", reason="Native row count is absent or differs from the decoded records")
        complete = all(row.get("status") == "readable" for row in rows)
        return NativeCapture("readable" if complete else "incomplete", tuple(rows))
