from concurrent.futures import ThreadPoolExecutor
import importlib
import json
from pathlib import Path, PureWindowsPath
from threading import Event
from zipfile import ZipFile

import pytest

from alteryx2python import portfolio
from alteryx2python.cli import main
from alteryx2python.workflow_generator import WorkflowBuilder


batch = importlib.import_module("alteryx2python.batch_convert")


def _workflow():
    builder = WorkflowBuilder()
    source = builder.add_text_input(["ID"], [["1"]])
    builder.connect(source, builder.add_csv_output("output.csv"))
    return builder.render()


def _json(path):
    return json.loads(path.read_bytes())


def _checkpoint(output):
    return [json.loads(line) for line in (output / "checkpoint.jsonl").read_bytes().splitlines()]


def _archive(path):
    with ZipFile(path, "w") as archive:
        archive.writestr(path.with_suffix(".yxmd").name, _workflow())


def test_scan_refreshes_while_earlier_archive_is_still_running(tmp_path, monkeypatch):
    slow = tmp_path / "a-slow.yxzp"
    fast = tmp_path / "z-fast.yxmd"
    output = tmp_path / "reports"
    _archive(slow)
    fast.write_text(_workflow(), encoding="utf-8")
    published = Event()
    release_slow = Event()
    scan = portfolio._scan
    atomic_json = portfolio.atomic_json

    def controlled_scan(job, macro_roots):
        if job[0] == slow:
            assert release_slow.wait(15)
        return scan(job, macro_roots)

    def observe_progress(path, payload):
        atomic_json(path, payload)
        if path.name == "progress.json" and payload["completed_sources"] == 1:
            published.set()

    monkeypatch.setattr(portfolio, "_scan", controlled_scan)
    monkeypatch.setattr(portfolio, "atomic_json", observe_progress)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(portfolio.scan_portfolio, [slow, fast], jobs=2, output_dir=output, refresh_every=1)
        try:
            assert published.wait(15)
            assert [record["source"] for record in _checkpoint(output)] == [str(fast)]
            assert _json(output / "progress.json") == {
                "completed_sources": 1, "total_sources": 2, "workflows": 1,
                "skipped_assets": 0, "scan_errors": 0, "status": "running",
            }
            assert "Portfolio blocker summary" in (output / "blocker-summary.md").read_text(encoding="utf-8")
        finally:
            release_slow.set()
        _, summary = future.result(timeout=15)
    assert summary["workflow_count"] == 2
    assert _json(output / "progress.json")["status"] == "completed"


def test_scan_resume_skips_completed_source_and_repairs_truncated_tail(tmp_path, monkeypatch, capsys):
    output = tmp_path / "reports"
    first = tmp_path / "a" / "same.yxmd"
    duplicate = tmp_path / "b" / first.name
    other = tmp_path / "z.yxmd"
    for path in (first, duplicate, other):
        path.parent.mkdir(exist_ok=True)
        path.write_text(_workflow(), encoding="utf-8")
    scan = portfolio._scan

    def interrupt_second(job, roots):
        if job[0] == duplicate:
            raise KeyboardInterrupt
        return scan(job, roots)

    monkeypatch.setattr(portfolio, "_scan", interrupt_second)
    with pytest.raises(KeyboardInterrupt):
        portfolio.scan_portfolio([first, duplicate], jobs=1, output_dir=output)
    assert _json(output / "progress.json")["status"] == "interrupted"
    assert [record["source"] for record in _checkpoint(output)] == [str(first)]
    first.unlink()  # A completed explicit source may be offline on resume.
    with (output / "checkpoint.jsonl").open("ab") as stream:
        stream.write(b'{"source":"torn-\xc3')

    calls = []

    def track_scan(job, roots):
        calls.append(job[0])
        return scan(job, roots)

    monkeypatch.setattr(portfolio, "_scan", track_scan)
    assert main(["scan-portfolio", str(first), str(duplicate), str(other), "--output-dir", str(output),
                 "--resume", "-v", "--jobs", "1"]) == 0
    assert calls == [duplicate, other]
    assert [record["source"] for record in _checkpoint(output)] == [str(first), str(duplicate), str(other)]
    rows = _json(output / "local-details.json")["rows"]
    assert [item["source"] for item in rows[0]["occurrences"]] == [str(first), str(duplicate)]
    assert rows[1]["source"] == str(other)
    captured = capsys.readouterr()
    assert json.loads(captured.out)["workflow_count"] == 2
    assert "3/3 sources completed" in captured.err


def test_batch_reports_live_and_resumes_only_remaining_source(tmp_path, monkeypatch, capsys):
    sources = tmp_path / "inputs"
    sources.mkdir()
    output = tmp_path / "converted"
    archive = sources / "00.yxzp"
    _archive(archive)
    for index in range(1, 11):
        (sources / f"{index:02}.yxmd").write_text("invalid" if index == 9 else _workflow(), encoding="utf-8")
    compile_one = batch._compile_one
    archive_dirs = []

    def interrupt_last(path, **kwargs):
        source = kwargs["source"]
        if source == archive:
            archive_dirs.append(path.parent)
        if source.stem == "10":
            assert len(_checkpoint(output)) == 10
            live = _json(output / "batch-report.json")
            assert live["status"] == "running"
            assert live["summary"]["completed_sources"] == 10
            assert "10 / 11" in (output / "batch-report.md").read_text(encoding="utf-8")
            assert archive_dirs and not archive_dirs[0].exists()
            raise KeyboardInterrupt
        return compile_one(path, **kwargs)

    monkeypatch.setattr(batch, "_compile_one", interrupt_last)
    # Keep the final source behind the archive to observe ten committed sources with one worker.
    last = sources / "10.yxmd"
    nested = sources / "last"
    nested.mkdir()
    last.rename(nested / last.name)
    last = nested / last.name
    with pytest.raises(KeyboardInterrupt):
        batch.batch_convert([sources], output, jobs=1)
    assert _json(output / "batch-report.json")["status"] == "interrupted"
    completed_package = output / "packages" / "00" / "cli.py"
    before = completed_package.stat().st_mtime_ns
    calls = []

    def track_compile(path, **kwargs):
        calls.append(kwargs["source"])
        return compile_one(path, **kwargs)

    monkeypatch.setattr(batch, "_compile_one", track_compile)
    assert main(["batch-convert", str(sources), "--output-dir", str(output), "--resume"]) == 1
    assert calls == [last]
    assert completed_package.stat().st_mtime_ns == before
    assert len(_checkpoint(output)) == 11
    report = json.loads(capsys.readouterr().out)
    assert report["status"] == "completed_with_blockers"
    assert report["summary"]["converted"] == 10
    assert report["summary"]["blocked"] == 1


def test_batch_checkpoints_independent_siblings_out_of_order(tmp_path, monkeypatch):
    sources = tmp_path / "inputs"
    desk = sources / "desk"
    desk.mkdir(parents=True)
    slow = desk / "a.yxmd"
    fast = desk / "b.yxmd"
    for path in (slow, fast):
        path.write_text(_workflow(), encoding="utf-8")
    output = tmp_path / "converted"
    checkpointed = Event()
    release_slow = Event()
    compile_one = batch._compile_one
    append = batch.SourceCheckpoint.append

    def controlled_compile(path, **kwargs):
        if kwargs["source"] == slow:
            assert release_slow.wait(15)
        return compile_one(path, **kwargs)

    def observe_append(checkpoint, source, rows, **metadata):
        append(checkpoint, source, rows, **metadata)
        if source == str(fast):
            checkpointed.set()

    monkeypatch.setattr(batch, "_compile_one", controlled_compile)
    monkeypatch.setattr(batch.SourceCheckpoint, "append", observe_append)
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(batch.batch_convert, [sources], output, jobs=2)
        try:
            assert checkpointed.wait(15)
            assert [record["source"] for record in _checkpoint(output)] == [str(fast)]
        finally:
            release_slow.set()
        assert future.result(timeout=15)["summary"]["converted"] == 2


def test_batch_retries_a_package_published_before_its_checkpoint(tmp_path, monkeypatch):
    source = tmp_path / "workflow.yxmd"
    source.write_text(_workflow(), encoding="utf-8")
    output = tmp_path / "converted"

    def interrupt_append(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(batch.SourceCheckpoint, "append", interrupt_append)
        with pytest.raises(KeyboardInterrupt):
            batch.batch_convert([source], output, jobs=1)
    package = output / "packages" / "workflow" / "cli.py"
    assert package.is_file()
    assert _checkpoint(output) == []
    assert batch.batch_convert([source], output, jobs=1, resume=True)["summary"]["converted"] == 1
    assert package.is_file()
    assert not (output / ".pending-packages").exists()


def test_unc_stages_sequentially_before_zip_reads_and_checks_size(tmp_path, monkeypatch):
    assert portfolio._remote(PureWindowsPath(r"\\server\share\file.yxzp"))
    archive = tmp_path / "remote.yxzp"
    _archive(archive)
    monkeypatch.setattr(portfolio, "_remote", lambda path: path == archive)
    path_open = Path.open
    zip_file = portfolio.ZipFile
    opened = []
    read_lengths = []

    class SequentialReader:
        def __enter__(self):
            self.stream = path_open(archive, "rb")
            return self

        def __exit__(self, *args):
            self.stream.close()

        def read(self, size):
            read_lengths.append(size)
            return self.stream.read(size)

    def sequential_open(path, *args, **kwargs):
        if path == archive:
            opened.append(path)
            return SequentialReader()
        return path_open(path, *args, **kwargs)

    def local_zip(path):
        assert path != archive and not portfolio._remote(path)
        assert opened == [archive]
        return zip_file(path)

    monkeypatch.setattr(Path, "open", sequential_open)
    monkeypatch.setattr(portfolio, "ZipFile", local_zip)
    _, summary = portfolio.scan_portfolio([archive], jobs=1)
    assert summary["workflow_count"] == 1
    assert read_lengths and set(read_lengths) == {1024**2}
    actual_size = archive.stat().st_size
    monkeypatch.setattr(portfolio, "MAX_PACKAGE_BYTES", actual_size - 1)
    with pytest.raises(ValueError, match=rf"is {actual_size:,} bytes"):
        portfolio.stage_remote_source(archive, tmp_path / "oversized")
    assert opened == [archive]
    assert not (tmp_path / "oversized").exists()


def test_batch_discovers_macro_dirs_in_one_walk(tmp_path, monkeypatch):
    sources = tmp_path / "inputs"
    macros = sources / "macros"
    macros.mkdir(parents=True)
    workflow = sources / "workflow.yxmd"
    workflow.write_text(_workflow(), encoding="utf-8")
    (macros / "shared.YXMC").touch()
    walk = portfolio.os.walk
    walks = []
    roots = []
    compile_one = batch._compile_one

    def track_walk(root, **kwargs):
        if Path(root).is_relative_to(sources):
            walks.append(Path(root))
        return walk(root, **kwargs)

    def track_compile(path, **kwargs):
        roots.extend(kwargs["macro_roots"])
        return compile_one(path, **kwargs)

    monkeypatch.setattr(portfolio.os, "walk", track_walk)
    monkeypatch.setattr(batch, "_compile_one", track_compile)
    report = batch.batch_convert([sources], tmp_path / "converted", macro_roots=(macros,))
    assert report["summary"]["converted"] == 1
    assert roots == [sources, macros]
    assert walks == [sources]
