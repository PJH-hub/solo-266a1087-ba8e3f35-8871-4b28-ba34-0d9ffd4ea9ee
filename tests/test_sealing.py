"""Tests for the log sealing (evidence preservation) feature."""

from __future__ import annotations

import threading
from pathlib import Path

import pytest

from app import create_app
from log_rotation import LogRotationService
from sealing import SEAL_MAX_BYTES, SealNoMatchError, SealStore, SealTooLargeError


@pytest.fixture()
def client(tmp_path):
    app = create_app(tmp_path / "logs")
    app.config.update(TESTING=True)
    with app.test_client() as test_client:
        yield test_client


def _populate_file(service: LogRotationService, name: str, lines: list[str]) -> None:
    """Bulk-write complete lines directly, keeping generation metadata in sync."""
    manager = service.manager(name)
    with service.lock:
        generation = manager._current()
        path = service.root / generation["file"]
        handle = manager._handles[int(generation["id"])]
        handle.write(("".join(line + "\n" for line in lines)).encode("utf-8"))
        handle.flush()
        generation["line_count"] = int(generation.get("line_count", 0)) + len(lines)
        service.save_state()


def test_seal_collects_matching_lines_across_generations(client):
    for index in range(3):
        client.post(
            "/api/append",
            json={"file": "svc.log", "codename": "alpha", "message": f"req-fault-42 line {index}"},
        )
    client.post("/api/append", json={"file": "svc.log", "codename": "beta", "message": "unrelated"})
    client.post("/api/rotate", json={"file": "svc.log"})
    client.post("/api/append",
                json={"file": "svc.log", "codename": "gamma", "message": "req-fault-42 in new gen"})
    # Old write end still open after rotation: a catch-up line lands in g1.
    client.post(
        "/api/append",
        json={"file": "svc.log", "codename": "alpha", "target": "old", "message": "req-fault-42 catchup"},
    )

    response = client.post("/api/seal", json={"file": "svc.log", "marker": "req-fault-42"})
    assert response.status_code == 200
    data = response.get_json()
    assert data["count"] == 5
    entries = data["latest"]["entries"]

    # Generation order first, original line number second.
    ordered = [(entry["generation_id"], entry["line_number"]) for entry in entries]
    assert ordered == [("g1", 1), ("g1", 2), ("g1", 3), ("g1", 5), ("g2", 1)]
    # The full original line is preserved.
    assert entries[0]["text"] == "[alpha] req-fault-42 line 0"
    assert entries[-1]["text"] == "[gamma] req-fault-42 in new gen"
    assert entries[0]["codename"] == "alpha"

    download = client.get("/api/seal/download?file=svc.log")
    assert download.status_code == 200
    assert "attachment" in download.headers["Content-Disposition"]
    fragment = download.get_data(as_text=True)
    body_lines = [line for line in fragment.splitlines() if not line.startswith("#")]
    assert body_lines == [
        "g1:1\t[alpha] req-fault-42 line 0",
        "g1:2\t[alpha] req-fault-42 line 1",
        "g1:3\t[alpha] req-fault-42 line 2",
        "g1:5\t[alpha] req-fault-42 catchup",
        "g2:1\t[gamma] req-fault-42 in new gen",
    ]


def test_scope_excludes_lines_appended_after_acceptance(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["MARKER keep-1", "other", "MARKER keep-2"])

    def hook(rel_path, label, line_number):
        # A matching line appended while the scan runs must stay out of scope.
        if label == "g1" and line_number == 2:
            manager.append_line(line="MARKER appended-during-scan")

    result = store.seal(manager, "MARKER", scan_hook=hook)
    texts = [entry["text"] for entry in result["latest"]["entries"]]
    assert texts == ["MARKER keep-1", "MARKER keep-2"]
    assert all("appended-during-scan" not in text for text in texts)
    # The snapshot rows recorded at acceptance exclude the late line.
    assert result["latest"]["scope"][0]["line_count"] == 3


def test_generation_reclaimed_during_scan_still_collected(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(
        service,
        "app.log",
        [f"g1 MARKER line {index}" for index in range(20)] + ["g1 plain"],
    )
    manager.rotate()  # g1 previous (write end open), g2 current
    _populate_file(service, "app.log", ["g2 MARKER here"])
    # At acceptance both g1 and g2 are still retained.
    assert [gen["label"] for gen in manager._generations()] == ["g1", "g2"]

    reclaimed_once = threading.Event()
    reclaimed_twice = threading.Event()

    def hook(rel_path, label, line_number):
        # While the scan still holds g1's read handle, close it and rotate:
        # g1 is reclaimed (unlinked) but its open descriptor stays readable.
        if label == "g1" and line_number == 2 and not reclaimed_once.is_set():
            manager.close_old_writer()
            manager.rotate()  # g1 unlinked; g2 previous, g3 current
            manager.append_line(line="g3 MARKER here")
            reclaimed_once.set()
        # Then reclaim g2 as well while the scan continues.
        if label == "g1" and line_number == 5 and not reclaimed_twice.is_set():
            manager.close_old_writer()
            manager.rotate()  # g2 unlinked; g3 previous, g4 current
            manager.append_line(line="g4 MARKER late")
            reclaimed_twice.set()

    result = store.seal(manager, "MARKER", scan_hook=hook)
    assert reclaimed_once.is_set() and reclaimed_twice.is_set()
    entries = result["latest"]["entries"]
    labels = [entry["generation_id"] for entry in entries]
    # Every in-scope g1 match is collected even though g1 was reclaimed.
    assert labels.count("g1") == 20
    assert ("g2", 1) in [(e["generation_id"], e["line_number"]) for e in entries]
    # g3/g4 did not exist (or had no accepted rows) at seal acceptance.
    assert all(entry["generation_id"] not in {"g3", "g4"} for entry in entries)
    scope_labels = [item["generation_id"] for item in result["latest"]["scope"]]
    assert scope_labels == ["g1", "g2"]


def test_concurrent_seal_on_same_log_is_rejected(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", [f"MARKER line {index}" for index in range(50)])

    entered = threading.Event()
    release = threading.Event()

    def slow_hook(rel_path, label, line_number):
        if line_number == 1:
            entered.set()
            release.wait(timeout=5)

    result_holder: dict = {}

    def run_first():
        result_holder["first"] = store.seal(manager, "MARKER", scan_hook=slow_hook)

    worker = threading.Thread(target=run_first)
    worker.start()
    assert entered.wait(timeout=5)

    # Same log: conflict while the first seal is in progress.
    with pytest.raises(Exception) as exc:
        store.seal(manager, "MARKER")
    assert exc.value.status_code == 409
    assert exc.value.code == "SEAL_IN_PROGRESS"

    # A different log is unaffected.
    other = service.manager("other.log")
    _populate_file(service, "other.log", ["other MARKER x"])
    other_result = store.seal(other, "MARKER")
    assert other_result["count"] == 1

    release.set()
    worker.join(timeout=5)
    assert result_holder["first"]["count"] == 50
    # After completion a new seal on the same log works again.
    assert store.seal(manager, "MARKER")["count"] == 50


def test_fragment_over_four_mib_fails_and_keeps_previous(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["first MARKER seed"])
    first = store.seal(manager, "MARKER")
    assert first["count"] == 1

    big_line = "x" * 560 + " MARKER"
    _populate_file(service, "app.log", [big_line for _ in range(8000)])

    with pytest.raises(SealTooLargeError) as exc:
        store.seal(manager, "MARKER")
    assert exc.value.status_code == 413
    assert exc.value.extra["limit_bytes"] == SEAL_MAX_BYTES

    # The previous successful fragment stays available and unchanged.
    status = store.status("app.log")
    assert status["latest"]["count"] == 1
    assert status["last_error"]["code"] == "SEAL_TOO_LARGE"
    fragment = store.latest_fragment_path("app.log").read_text(encoding="utf-8")
    assert "first MARKER seed" in fragment


def test_read_failure_keeps_previous_fragment(tmp_path: Path, monkeypatch):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["good MARKER line"])
    store.seal(manager, "MARKER")

    from pathlib import Path

    real_path_open = Path.open

    class FailingHandle:
        def __init__(self, real):
            self._real = real

        def __iter__(self):
            raise OSError("simulated read failure")

        def close(self):
            self._real.close()

    def failing_path_open(self, mode="r", *args, **kwargs):
        handle = real_path_open(self, mode, *args, **kwargs)
        if "b" in mode and "r" in mode:
            return FailingHandle(handle)
        return handle

    monkeypatch.setattr(Path, "open", failing_path_open)

    with pytest.raises(Exception) as exc:
        store.seal(manager, "MARKER")
    assert exc.value.status_code == 500
    assert exc.value.code == "SEAL_IO_ERROR"
    status = store.status("app.log")
    assert status["latest"]["count"] == 1
    assert status["last_error"]["code"] == "SEAL_IO_ERROR"
    assert "good MARKER line" in store.latest_fragment_path("app.log").read_text(encoding="utf-8")


def test_no_match_and_invalid_marker(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["nothing relevant"])

    with pytest.raises(SealNoMatchError) as exc:
        store.seal(manager, "MISSING-MARKER")
    assert exc.value.status_code == 404
    assert exc.value.code == "SEAL_NO_MATCH"
    assert store.status("app.log")["latest"] is None

    from log_rotation import ValidationError

    with pytest.raises(ValidationError):
        store.seal(manager, "   ")
    with pytest.raises(ValidationError):
        store.seal(manager, "line\nbreak")


def test_unexpected_scan_error_releases_in_progress_slot(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["MARKER line 1", "MARKER line 2"])

    def boom(rel_path, label, line_number):
        raise RuntimeError("unexpected scan hook failure")

    with pytest.raises(RuntimeError):
        store.seal(manager, "MARKER", scan_hook=boom)

    # The in-progress slot must be released so later seals still work.
    assert store.is_in_progress("app.log") is False
    result = store.seal(manager, "MARKER")
    assert result["count"] == 2


def test_seal_persists_across_store_restart(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["MARKER one", "noise", "MARKER two"])
    manager.rotate()
    _populate_file(service, "app.log", ["new MARKER three"])
    result = store.seal(manager, "MARKER")
    seal_id = result["seal_id"]

    # Simulate a process restart: brand new service + store over the same root.
    reloaded_service = LogRotationService(tmp_path)
    reloaded_store = SealStore(reloaded_service)
    status = reloaded_store.status("app.log")
    assert status["latest"] is not None
    assert status["latest"]["seal_id"] == seal_id
    assert [entry["text"] for entry in status["latest"]["entries"]] == [
        "MARKER one",
        "MARKER two",
        "new MARKER three",
    ]
    fragment = reloaded_store.latest_fragment_path("app.log")
    assert "g2:1\tnew MARKER three" in fragment.read_text(encoding="utf-8")


def test_only_latest_successful_fragment_is_kept(tmp_path: Path):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", ["alpha MARKER", "beta MARKER"])
    first = store.seal(manager, "alpha")
    second = store.seal(manager, "beta")

    status = store.status("app.log")
    assert status["latest"]["seal_id"] == second["seal_id"]
    assert status["latest"]["seal_id"] != first["seal_id"]
    assert status["latest"]["count"] == 1
    fragment = store.latest_fragment_path("app.log").read_text(encoding="utf-8")
    assert "beta MARKER" in fragment and "alpha MARKER" not in fragment

    # Only one fragment/meta pair per log remains on disk.
    seal_files = list(store.dir.iterdir())
    assert len([p for p in seal_files if p.name.startswith("seal-")]) == 1
    assert len([p for p in seal_files if p.name.startswith("meta-")]) == 1


def test_download_without_seal_returns_404(client):
    client.post("/api/append", json={"file": "fresh.log", "line": "hello"})
    response = client.get("/api/seal/download?file=fresh.log")
    assert response.status_code == 404
    assert response.get_json()["code"] == "SEAL_NO_MATCH"


def test_api_conflict_and_too_large_status_codes(client):
    for index in range(10):
        client.post("/api/append", json={"file": "api.log", "line": f"MARKER {index}"})

    service = client.application.extensions["log_rotation_service"]
    store = client.application.extensions["seal_store"]
    entered = threading.Event()
    release = threading.Event()

    def hook(rel_path, label, line_number):
        if line_number == 1:
            entered.set()
            release.wait(timeout=5)

    worker = threading.Thread(
        target=store.seal, args=(service.manager("api.log"), "MARKER"), kwargs={"scan_hook": hook}
    )
    worker.start()
    assert entered.wait(timeout=5)
    conflict = client.post("/api/seal", json={"file": "api.log", "marker": "MARKER"})
    assert conflict.status_code == 409
    assert conflict.get_json()["code"] == "SEAL_IN_PROGRESS"
    release.set()
    worker.join(timeout=5)

    missing = client.post("/api/seal", json={"file": "api.log", "marker": "no-such-token"})
    assert missing.status_code == 404
    assert missing.get_json()["code"] == "SEAL_NO_MATCH"


def test_page_contains_seal_controls_and_initial_state(client):
    client.post("/api/append", json={"file": "app.log", "line": "MARKER page"})
    client.post("/api/seal", json={"file": "app.log", "marker": "MARKER"})
    page = client.get("/")
    assert page.status_code == 200
    html = page.get_data(as_text=True)
    assert "故障请求封存" in html
    assert "封存并下载" in html
    assert "__INITIAL_SEAL__" in html
    assert "4 MiB" in html


def test_seal_scan_is_streaming_not_whole_file_buffered(tmp_path: Path, monkeypatch):
    service = LogRotationService(tmp_path)
    manager = service.manager("app.log")
    store = SealStore(service)
    _populate_file(service, "app.log", [f"line {index} MARKER" for index in range(1000)])

    from pathlib import Path

    real_path_open = Path.open
    iterations: list[int] = []

    class StreamingGuard:
        """Allows line iteration but fails if a whole-file read is attempted."""

        def __init__(self, real):
            self._real = real

        def __iter__(self):
            for line in self._real:
                iterations.append(1)
                yield line

        def read(self, *args, **kwargs):
            raise AssertionError("sealing must not call read() on a generation file")

        def readlines(self, *args, **kwargs):
            raise AssertionError("sealing must not call readlines() on a generation file")

        def close(self):
            self._real.close()

    def guarded_open(self, mode="r", *args, **kwargs):
        handle = real_path_open(self, mode, *args, **kwargs)
        if "b" in mode and "r" in mode:
            return StreamingGuard(handle)
        return handle

    monkeypatch.setattr(Path, "open", guarded_open)
    result = store.seal(manager, "MARKER")
    assert result["count"] == 1000
    # Every line was delivered through the streaming iterator, one at a time.
    assert len(iterations) == 1000
