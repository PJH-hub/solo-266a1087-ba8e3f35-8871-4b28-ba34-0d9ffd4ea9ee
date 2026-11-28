"""Log sealing (evidence preservation) for the generation-aware rotator.

A sealing request takes a marker (fault-request token) and produces a
fragment containing every complete log line that contains the marker.

Concurrency and rotation semantics implemented here:

* At acceptance time a snapshot is taken under the service lock: every
  generation still retained, together with the number of lines that had
  already been written to each one.  Read file handles are opened for all
  snapshot files before the lock is released.
* The scan itself streams files line by line -- a whole generation is never
  read into memory -- and never reads past the line count captured at
  acceptance, so lines appended while the scan runs are excluded.
* Appending, closing old write ends and rotating may continue during the
  scan.  Rotation may even reclaim (unlink) a generation that is still being
  scanned: the already-open handle keeps the inode alive, so every in-scope
  matching line of that generation is still collected.
* At most one sealing request per logical log may run at a time; a second
  request receives a 409 conflict while the first is in progress.
* A fragment larger than :data:`SEAL_MAX_BYTES`, or any read/write failure,
  fails the request without replacing the previous successful fragment.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from log_rotation import (
    LogRotationError,
    LogRotationService,
    now_iso,
)

# A sealed fragment must never exceed 4 MiB.
SEAL_MAX_BYTES = 4 * 1024 * 1024

SEAL_DIR_NAME = ".seals"
META_PREFIX = "meta-"
FRAGMENT_PREFIX = "seal-"

_CODENAME_RE = re.compile(r"^\[([^\]]+)\]")
_FRAGMENT_LINE_RE = re.compile(r"^(g\d+):(\d+)\t(.*)$")


class SealError(LogRotationError):
    """Base class for sealing failures."""

    code = "SEAL_ERROR"


class SealConflictError(SealError):
    status_code = 409
    code = "SEAL_IN_PROGRESS"


class SealTooLargeError(SealError):
    status_code = 413
    code = "SEAL_TOO_LARGE"


class SealNoMatchError(SealError):
    status_code = 404
    code = "SEAL_NO_MATCH"


class SealReadWriteError(SealError):
    status_code = 500
    code = "SEAL_IO_ERROR"


def _seal_id() -> str:
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")
    return f"seal-{stamp}-{uuid.uuid4().hex[:8]}"


def _log_digest(rel_path: str) -> str:
    return hashlib.sha256(rel_path.encode("utf-8")).hexdigest()[:16]


def _extract_codename(text: str) -> str | None:
    match = _CODENAME_RE.match(text)
    return match.group(1) if match else None


class SealStore:
    """Runs sealing requests and remembers the last result of each log."""

    def __init__(self, service: LogRotationService) -> None:
        self.service = service
        self.dir = service.root / SEAL_DIR_NAME
        # rel log path -> in-progress marker / seal id, guarded by service.lock
        self._in_progress: dict[str, str] = {}
        # rel log path -> latest successful seal metadata
        self._latest: dict[str, dict[str, Any]] = {}
        # rel log path -> cached parsed entries of the latest fragment
        self._entries: dict[str, list[dict[str, Any]]] = {}
        # rel log path -> last failure description
        self._failures: dict[str, dict[str, Any]] = {}
        self._reload()

    # ---------- persistence helpers ----------

    def _ensure_dir(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise SealReadWriteError(
                f"无法创建封存目录 {self.dir}：{exc}",
            ) from exc

    def _paths_for(self, rel_path: str) -> tuple[Path, Path]:
        digest = _log_digest(rel_path)
        fragment = self.dir / f"{FRAGMENT_PREFIX}{digest}.txt"
        meta = self.dir / f"{META_PREFIX}{digest}.json"
        return fragment, meta

    def _reload(self) -> None:
        """Rebuild the in-memory index from meta files left on disk."""
        if not self.dir.exists():
            return
        try:
            meta_files = sorted(self.dir.glob(f"{META_PREFIX}*.json"))
        except OSError:
            return
        for meta_path in meta_files:
            try:
                meta = json.loads(meta_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                continue
            if not isinstance(meta, dict) or not meta.get("file"):
                continue
            fragment = self.dir / str(meta.get("fragment", ""))
            if not fragment.exists():
                # Orphan metadata without a downloadable fragment: drop it.
                try:
                    meta_path.unlink()
                except OSError:
                    pass
                continue
            rel_path = str(meta["file"])
            previous = self._latest.get(rel_path)
            if previous is None or str(meta.get("created_at", "")) >= str(
                previous.get("created_at", "")
            ):
                self._latest[rel_path] = meta

    def _write_atomic(self, path: Path, data: bytes) -> None:
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            with temporary.open("wb") as handle:
                handle.write(data)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            raise SealReadWriteError(
                f"写入封存文件 {path.name} 失败：{exc}",
            ) from exc

    def _load_entries(self, rel_path: str) -> list[dict[str, Any]]:
        cached = self._entries.get(rel_path)
        if cached is not None:
            return cached
        meta = self._latest.get(rel_path)
        entries: list[dict[str, Any]] = []
        if meta is not None:
            fragment = self.dir / str(meta["fragment"])
            try:
                with fragment.open("r", encoding="utf-8", errors="replace") as handle:
                    for raw in handle:
                        text = raw.rstrip("\r\n")
                        if not text or text.startswith("#"):
                            continue
                        match = _FRAGMENT_LINE_RE.fullmatch(text)
                        if not match:
                            continue
                        label, line_no, original = match.groups()
                        entries.append(
                            {
                                "generation_id": label,
                                "line_number": int(line_no),
                                "text": original,
                                "codename": _extract_codename(original),
                            }
                        )
            except OSError:
                entries = []
        self._entries[rel_path] = entries
        return entries

    # ---------- status ----------

    def is_in_progress(self, rel_path: str) -> bool:
        with self.service.lock:
            return rel_path in self._in_progress

    def status(self, rel_path: str) -> dict[str, Any]:
        with self.service.lock:
            latest = self._latest.get(rel_path)
            payload: dict[str, Any] = {
                "ok": True,
                "file": rel_path,
                "in_progress": rel_path in self._in_progress,
                "max_bytes": SEAL_MAX_BYTES,
                "latest": None,
                "last_error": self._failures.get(rel_path),
            }
            if latest is not None:
                meta = dict(latest)
                meta["entries"] = self._load_entries(rel_path)
                meta["download_url"] = f"/api/seal/download?file={rel_path}"
                payload["latest"] = meta
            return payload

    def latest_fragment_path(self, rel_path: str) -> Path:
        with self.service.lock:
            meta = self._latest.get(rel_path)
            if meta is None:
                raise SealNoMatchError(
                    f"日志 {rel_path} 还没有成功封存的片段；请先执行一次封存。",
                )
            fragment = self.dir / str(meta["fragment"])
        if not fragment.exists():
            raise SealReadWriteError(f"封存片段文件 {fragment.name} 已不存在。")
        return fragment

    # ---------- the sealing scan ----------

    def _snapshot_locked(self, manager: Any) -> list[dict[str, Any]]:
        """Capture the acceptance scope and open every retained file."""
        scope: list[dict[str, Any]] = []
        for generation in manager._generations():
            path = self.service.root / generation["file"]
            try:
                handle = path.open("rb")
            except FileNotFoundError as exc:
                for item in scope:
                    item["handle"].close()
                raise SealReadWriteError(
                    f"封存范围内的保留文件 {generation['file']} 不存在，读取失败。",
                ) from exc
            except OSError as exc:
                for item in scope:
                    item["handle"].close()
                raise SealReadWriteError(
                    f"打开保留文件 {generation['file']} 失败：{exc}",
                ) from exc
            scope.append(
                {
                    "id": int(generation["id"]),
                    "label": generation["label"],
                    "file": generation["file"],
                    "line_count": int(generation.get("line_count", 0)),
                    "writer_open": bool(generation.get("writer_open")),
                    "handle": handle,
                }
            )
        return scope

    def seal(
        self,
        manager: Any,
        marker: Any,
        *,
        scan_hook: Callable[[str, str, int], None] | None = None,
    ) -> dict[str, Any]:
        rel_path = manager.rel_path
        marker_text = "" if marker is None else str(marker).strip()
        if not marker_text:
            from log_rotation import ValidationError

            raise ValidationError(
                "请填写故障请求标记 marker 后再封存。",
                code="SEAL_MISSING_MARKER",
            )
        if "\n" in marker_text or "\r" in marker_text:
            from log_rotation import ValidationError

            raise ValidationError(
                "故障请求标记不能包含换行符。",
                code="SEAL_INVALID_MARKER",
            )
        marker_bytes = marker_text.encode("utf-8")

        with self.service.lock:
            if rel_path in self._in_progress:
                raise SealConflictError(
                    f"日志 {rel_path} 已有封存请求正在处理；请等待本次封存结束后再试。",
                    extra={"seal_id": self._in_progress[rel_path]},
                )
            seal_id = _seal_id()
            self._in_progress[rel_path] = seal_id
            try:
                scope = self._snapshot_locked(manager)
                reclaimed = [
                    int(item.get("id"))
                    for item in manager.state.get("reclaimed", [])
                    if item.get("id") is not None
                ]
            except BaseException:
                self._in_progress.pop(rel_path, None)
                raise

        def record_failure(error: SealError) -> None:
            with self.service.lock:
                self._failures[rel_path] = {
                    "seal_id": seal_id,
                    "marker": marker_text,
                    "at": now_iso(),
                    "code": error.code,
                    "message": error.message,
                    **error.extra,
                }

        scope_meta = [
            {
                "generation": item["id"],
                "generation_id": item["label"],
                "file": item["file"],
                "line_count": item["line_count"],
                "writer_open": item["writer_open"],
            }
            for item in scope
        ]
        header = (
            f"# seal_id: {seal_id}\n"
            f"# log: {rel_path}\n"
            f"# marker: {marker_text}\n"
            f"# created_at: {now_iso()}\n"
            f"# scope: "
            + ",".join(
                f"{item['generation_id']}(rows={item['line_count']})"
                for item in scope_meta
            )
            + "\n"
        )

        entries: list[dict[str, Any]] = []
        buffer = bytearray(header.encode("utf-8"))
        try:
            try:
                # Streaming, line by line: never load a whole generation at once.
                for item in scope:
                    handle = item["handle"]
                    label = item["label"]
                    accepted_rows = item["line_count"]
                    line_number = 0
                    try:
                        for raw_line in handle:
                            line_number += 1
                            if line_number > accepted_rows:
                                # Written after the request was accepted: out of scope.
                                break
                            if marker_bytes in raw_line:
                                text = raw_line.rstrip(b"\r\n").decode(
                                    "utf-8", errors="replace"
                                )
                                fragment_line = f"{label}:{line_number}\t{text}\n"
                                line_bytes = fragment_line.encode("utf-8")
                                if len(buffer) + len(line_bytes) > SEAL_MAX_BYTES:
                                    raise SealTooLargeError(
                                        "封存片段超过 4 MiB 上限，已停止封存；"
                                        "请缩小标记范围或时间窗口后重试。原有封存片段仍可下载。",
                                        extra={
                                            "limit_bytes": SEAL_MAX_BYTES,
                                            "size_bytes": len(buffer) + len(line_bytes),
                                        },
                                    )
                                buffer.extend(line_bytes)
                                entries.append(
                                    {
                                        "generation": item["id"],
                                        "generation_id": label,
                                        "line_number": line_number,
                                        "text": text,
                                        "codename": _extract_codename(text),
                                    }
                                )
                            if scan_hook is not None:
                                scan_hook(rel_path, label, line_number)
                    except SealError as exc:
                        record_failure(exc)
                        raise
                    except OSError as exc:
                        error = SealReadWriteError(
                            f"逐行读取 {item['file']} 失败：{exc}；原有封存片段仍可下载。",
                        )
                        record_failure(error)
                        raise error from exc
            finally:
                for item in scope:
                    try:
                        item["handle"].close()
                    except OSError:
                        pass

            if not entries:
                error = SealNoMatchError(
                    f"封存范围内没有任何包含标记 {marker_text!r} 的日志行；"
                    "原有封存片段仍可下载。",
                )
                record_failure(error)
                raise error

            self._ensure_dir()
            fragment_path, meta_path = self._paths_for(rel_path)
            payload = bytes(buffer)
            try:
                # Fragment first (atomic temp+replace keeps the old file on
                # error), then the metadata that points at it.
                self._write_atomic(fragment_path, payload)
                meta = {
                    "seal_id": seal_id,
                    "file": rel_path,
                    "marker": marker_text,
                    "created_at": now_iso(),
                    "size_bytes": len(payload),
                    "count": len(entries),
                    "fragment": fragment_path.name,
                    "scope": scope_meta,
                    "reclaimed_at_acceptance": reclaimed,
                }
                self._write_atomic(
                    meta_path,
                    json.dumps(meta, ensure_ascii=False, indent=2).encode("utf-8"),
                )
            except SealReadWriteError as exc:
                record_failure(exc)
                raise

            with self.service.lock:
                self._latest[rel_path] = meta
                self._entries[rel_path] = entries
                self._failures.pop(rel_path, None)
        finally:
            # The in-progress slot is released on every path, including
            # unexpected errors raised by scan hooks or storage failures.
            with self.service.lock:
                self._in_progress.pop(rel_path, None)

        result = self.status(rel_path)
        result["sealed"] = True
        result["seal_id"] = seal_id
        result["count"] = len(entries)
        result["size_bytes"] = len(payload)
        result["marker"] = marker_text
        result["download_url"] = f"/api/seal/download?file={rel_path}"
        return result
