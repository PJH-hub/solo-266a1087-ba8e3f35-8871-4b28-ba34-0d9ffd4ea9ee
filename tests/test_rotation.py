from __future__ import annotations

from pathlib import Path

import pytest

from log_rotation import (
    MAX_READ_LINES,
    ConflictError,
    LogRotationService,
    ValidationError,
)


def test_rotation_reader_cross_generation_and_close_rules(tmp_path: Path):
    service = LogRotationService(tmp_path)
    logs = service.manager("app.log")

    logs.append_line(codename="alpha", message="before rotation")
    first_rotate = logs.rotate()
    assert first_rotate["old_generation_id"] == "g1"
    assert first_rotate["new_generation_id"] == "g2"
    assert (tmp_path / "app.log").exists()
    assert (tmp_path / "app.log.1").exists()

    # A new codename writes the new/current generation immediately.
    new_write = logs.append_line(codename="beta", message="new process")
    assert new_write["generation_id"] == "g2"

    # Reusing the old codename finds its still-open old write end.
    old_write = logs.append_line(codename="alpha", message="old process catch-up")
    assert old_write["generation_id"] == "g1"
    assert "old process catch-up" in old_write["line"]

    first_read = logs.read(limit=100)
    assert first_read["generation_id"] == "g1"
    assert first_read["lines"] == [
        "[alpha] before rotation",
        "[alpha] old process catch-up",
    ]
    assert first_read["waiting_for_close"] is True
    old_cursor = first_read["next_cursor"]

    # Caught-up polling remains on g1 while its write end is open.
    waiting = logs.read(cursor=old_cursor)
    assert waiting["generation_id"] == "g1"
    assert waiting["lines"] == []
    assert waiting["waiting_for_close"] is True
    assert waiting["next_cursor"] == old_cursor

    # Another rotation is rejected before any file changes.
    before = sorted(p.name for p in tmp_path.iterdir())
    with pytest.raises(ConflictError) as exc_info:
        logs.rotate()
    assert exc_info.value.code == "OLD_WRITER_OPEN"
    after = sorted(p.name for p in tmp_path.iterdir())
    assert before == after

    closed = logs.close_old_writer()
    assert closed["changed"] is True
    assert closed["already_closed"] is False

    # Idempotent close.
    closed_again = logs.close_old_writer()
    assert closed_again["changed"] is False
    assert closed_again["already_closed"] is True

    with pytest.raises(ConflictError) as append_error:
        logs.append_line(codename="alpha", target="old")
    assert append_error.value.code == "GENERATION_WRITER_CLOSED"

    # The cursor is at old EOF.  The first read after close crosses and reads g2.
    crossed = logs.read(cursor=old_cursor)
    assert crossed["crossed"] is True
    assert crossed["generation_id"] == "g2"
    assert crossed["lines"] == ["[beta] new process"]
    assert crossed["waiting_for_close"] is False


def test_only_current_and_previous_are_retained_and_cursor_gap_recovers(tmp_path: Path):
    service = LogRotationService(tmp_path)
    logs = service.manager("app.log")
    logs.append_line(codename="g1-code")
    old_g1_cursor = logs.read()["next_cursor"]

    logs.rotate()  # g1 previous, g2 current
    logs.append_line(codename="g2-code")
    logs.close_old_writer()  # close g1

    logs.rotate()  # reclaim g1; g2 previous, g3 current
    retained = sorted(p.name for p in tmp_path.glob("app.log*"))
    assert retained == ["app.log", "app.log.1"]

    logs.append_line(codename="g3-code")

    gap_read = logs.read(cursor=old_g1_cursor)
    assert gap_read["gap"] is True
    assert "回收" in (gap_read["warning"] or "")
    assert "可能有缺口" in (gap_read["warning"] or "")
    assert gap_read["generation_id"] == "g2"
    assert gap_read["lines"] == ["g2-code"]

    # Continue from the recovered cursor.  g2 is still open from rotation, so
    # after its only line the reader waits rather than jumping to g3.
    parked = logs.read(cursor=gap_read["next_cursor"])
    assert parked["generation_id"] == "g2"
    assert parked["waiting_for_close"] is True
    assert "[g3-code]" not in "\n".join(parked["lines"])

    logs.close_old_writer()
    crossed = logs.read(cursor=parked["next_cursor"])
    assert crossed["generation_id"] == "g3"
    assert crossed["crossed"] is True
    assert crossed["lines"] == ["g3-code"]


def test_read_limit_is_at_most_100(tmp_path: Path):
    service = LogRotationService(tmp_path)
    logs = service.manager("page.log")
    for index in range(250):
        logs.append_line(line=f"line-{index + 1:03d}")

    first = logs.read(limit=100)
    assert len(first["lines"]) == MAX_READ_LINES == 100
    assert first["lines"][0] == "line-001"
    assert first["lines"][-1] == "line-100"
    assert first["has_more"] is True

    second = logs.read(cursor=first["next_cursor"], limit=100)
    assert len(second["lines"]) == 100
    assert second["lines"][0] == "line-101"

    third = logs.read(cursor=second["next_cursor"], limit=100)
    assert len(third["lines"]) == 50
    assert third["has_more"] is False

    clamped = logs.read(limit=1000)
    assert clamped["limit"] == 100
    assert clamped["limit_clamped"] is True
    assert len(clamped["lines"]) == 100


def test_path_traversal_is_rejected(tmp_path: Path):
    service = LogRotationService(tmp_path)
    with pytest.raises(ValidationError):
        service.manager("../../outside.log")
