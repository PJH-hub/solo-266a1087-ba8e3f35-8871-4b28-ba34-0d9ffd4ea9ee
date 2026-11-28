"""Generation-aware local log rotation core.

This module is intentionally independent of Flask so the rotation and cursor
rules can be tested directly.  A generation is one retained log file.  At most
two generations exist for one logical log:

* ``current``  - the active/new-process file and write end;
* ``previous`` - the old-process file, whose write end may still be open.

The previous generation is deleted immediately before it is replaced by the
next rotation.  Readers never block rotation; they only avoid crossing into the
new generation until the previous write end is closed and their cursor has
reached the end of the previous file.
"""

from __future__ import annotations

import base64
import binascii
import json
import os
import re
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO

MAX_READ_LINES = 100
DEFAULT_LOG_NAME = "app.log"
CURSOR_PREFIX = "c1_"


class LogRotationError(Exception):
    """Base class for expected request/state errors."""

    status_code = 400
    code = "LOG_ROTATION_ERROR"

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        status_code: int | None = None,
        extra: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        if code:
            self.code = code
        if status_code is not None:
            self.status_code = status_code
        self.extra = extra or {}


class ValidationError(LogRotationError):
    status_code = 400
    code = "VALIDATION_ERROR"


class CursorError(LogRotationError):
    status_code = 400
    code = "INVALID_CURSOR"


class ConflictError(LogRotationError):
    status_code = 409
    code = "STATE_CONFLICT"


class NotFoundError(LogRotationError):
    status_code = 404
    code = "NOT_FOUND"


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generation_label(generation_id: int) -> str:
    return f"g{generation_id}"


def count_file_lines(path: Path) -> int:
    try:
        with path.open("rb") as handle:
            return sum(1 for _ in handle)
    except FileNotFoundError:
        return 0


def encode_cursor(log_rel: str, generation_id: int, offset: int) -> str:
    payload = json.dumps(
        {"k": log_rel, "g": int(generation_id), "o": max(0, int(offset))},
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode("utf-8")
    token = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return CURSOR_PREFIX + token


def decode_cursor(cursor: str | None) -> dict[str, Any] | None:
    if cursor is None:
        return None
    text = str(cursor).strip()
    if not text or text.lower() in {"start", "begin", "beginning", "head"}:
        return None

    if text.startswith(CURSOR_PREFIX):
        packed = text[len(CURSOR_PREFIX) :]
        packed += "=" * (-len(packed) % 4)
        try:
            raw = base64.urlsafe_b64decode(packed.encode("ascii"))
            data = json.loads(raw.decode("utf-8"))
            generation = data.get("g")
            offset = data.get("o", 0)
            return {
                "k": data.get("k"),
                "g": int(generation) if generation is not None else None,
                "o": max(0, int(offset)),
            }
        except (binascii.Error, ValueError, TypeError, json.JSONDecodeError) as exc:
            raise CursorError("游标无法解析；请使用接口返回的 next_cursor。") from exc

    # Also accept transparent forms such as "g2:15", "2:15", and a bare offset.
    match = re.fullmatch(r"(?:g)?(\d+):(\d+)", text)
    if match:
        return {"k": None, "g": int(match.group(1)), "o": int(match.group(2))}
    if re.fullmatch(r"\d+", text):
        return {"k": None, "g": None, "o": int(text)}

    raise CursorError("游标格式不受支持；请使用接口返回的 next_cursor。")


def normalize_limit(value: Any, default: int = MAX_READ_LINES) -> tuple[int, bool]:
    if value is None or value == "":
        return default, False
    try:
        limit = int(value)
    except (TypeError, ValueError) as exc:
        raise ValidationError("limit 必须是 1 到 100 之间的整数。") from exc
    if limit < 1:
        limit = 1
    if limit > MAX_READ_LINES:
        return MAX_READ_LINES, True
    return limit, False


class LogManager:
    """State and open write ends for one logical local log file."""

    def __init__(
        self,
        rel_path: str,
        abs_path: Path,
        state: dict[str, Any],
        service: "LogRotationService",
    ) -> None:
        self.rel_path = rel_path
        self.abs_path = abs_path
        self.state = state
        self.service = service
        self._handles: dict[int, BinaryIO] = {}
        self._codename_generation: dict[str, int] = {}
        self.reconcile()

    # ---------- basic state helpers ----------

    @property
    def lock(self) -> threading.RLock:
        return self.service.lock

    def _generations(self) -> list[dict[str, Any]]:
        return self.state.setdefault("generations", [])

    def _current(self) -> dict[str, Any]:
        generations = self._generations()
        if not generations:
            self.reconcile()
            generations = self._generations()
        return generations[-1]

    def _previous(self) -> dict[str, Any] | None:
        generations = self._generations()
        return generations[-2] if len(generations) >= 2 else None

    def _earliest(self) -> dict[str, Any]:
        return self._generations()[0]

    def _find_generation(self, reference: Any) -> dict[str, Any] | None:
        if reference is None:
            return None
        if isinstance(reference, int):
            generation_id = reference
        else:
            text = str(reference).strip().lower()
            if text in {"current", "new", "active", "latest", "new-writer", "current-writer"}:
                return self._current()
            if text in {"old", "previous", "prev", "old-writer", "previous-writer"}:
                return self._previous()
            match = re.fullmatch(r"(?:writer[-_:])?g?(\d+)", text)
            if not match:
                return None
            generation_id = int(match.group(1))
        for generation in self._generations():
            if int(generation["id"]) == generation_id:
                return generation
        return None

    def reconcile(self) -> None:
        """Create initial state and reopen current write end after restart."""
        with self.lock:
            self.abs_path.parent.mkdir(parents=True, exist_ok=True)
            generations = self._generations()
            generations.sort(key=lambda item: int(item["id"]))

            if not generations:
                self.abs_path.touch(exist_ok=True)
                generation_id = self._next_id_locked()
                generation = {
                    "id": generation_id,
                    "label": generation_label(generation_id),
                    "file": self.rel_path,
                    "role": "current",
                    "writer_open": True,
                    "line_count": count_file_lines(self.abs_path),
                    "created_at": now_iso(),
                    "closed_at": None,
                    "rotated_at": None,
                    "last_codename": None,
                    "codenames": [],
                }
                generations.append(generation)
                handle = self.abs_path.open("ab")
                self._handles[generation_id] = handle
                return

            # The process cannot retain old OS file descriptors across restart.
            for index, generation in enumerate(generations):
                generation_id = int(generation["id"])
                generation["label"] = generation_label(generation_id)
                relative_file = generation.get("file") or self.rel_path
                path = self.service.root / relative_file
                path.parent.mkdir(parents=True, exist_ok=True)

                is_current = index == len(generations) - 1
                generation["role"] = "current" if is_current else "previous"
                generation["line_count"] = count_file_lines(path)

                if is_current:
                    path.touch(exist_ok=True)
                    generation["writer_open"] = True
                    self._handles[generation_id] = path.open("ab")
                else:
                    if generation.get("writer_open"):
                        generation["writer_open"] = False
                        generation["closed_at"] = generation.get("closed_at") or now_iso()
                        generation["closed_by_reconcile"] = True
                    handle = self._handles.pop(generation_id, None)
                    if handle is not None and not handle.closed:
                        handle.close()

    def _next_id_locked(self) -> int:
        next_id = int(self.state.get("next_id", 1))
        self.state["next_id"] = next_id + 1
        return next_id

    def save(self) -> None:
        self.service.save_state()

    def snapshot(self) -> dict[str, Any]:
        with self.lock:
            generations = []
            for generation in self._generations():
                item = dict(generation)
                item["generation"] = generation["id"]
                item["generation_id"] = generation["label"]
                item["path"] = str(self.service.root / generation["file"])
                item["writable"] = bool(generation.get("writer_open"))
                generations.append(item)

            previous = self._previous()
            current = self._current()
            earliest = self._earliest()
            old_writer_open = bool(previous and previous.get("writer_open"))
            return {
                "ok": True,
                "name": self.rel_path,
                "file": self.rel_path,
                "path": str(self.abs_path),
                "current_generation": current["label"],
                "current_generation_id": current["label"],
                "current_generation_number": current["id"],
                "previous_generation": previous["label"] if previous else None,
                "previous_generation_id": previous["label"] if previous else None,
                "previous_generation_number": previous["id"] if previous else None,
                "old_writer_open": old_writer_open,
                "can_rotate": not old_writer_open,
                "rotation_blocked": old_writer_open,
                "retained_files": [item["file"] for item in self._generations()],
                "generations": generations,
                "reclaimed": list(self.state.get("reclaimed", [])),
                "start_cursor": encode_cursor(self.rel_path, earliest["id"], 0),
            }

    # ---------- writes ----------

    def _resolve_write_generation(
        self,
        target: Any = None,
        writer_id: Any = None,
        codename: str | None = None,
    ) -> dict[str, Any]:
        reference = writer_id if writer_id not in (None, "") else target
        reference_text = "" if reference is None else str(reference).strip()

        if not reference_text or reference_text.lower() == "auto":
            if codename and codename in self._codename_generation:
                generation_id = self._codename_generation[codename]
                generation = self._find_generation(generation_id)
                if generation is not None:
                    return generation
            return self._current()

        generation = self._find_generation(reference_text)
        if generation is not None:
            return generation

        if codename and reference_text == codename and codename in self._codename_generation:
            generation = self._find_generation(self._codename_generation[codename])
            if generation is not None:
                return generation

        if reference_text in {"old", "previous", "prev", "old-writer"}:
            raise ConflictError(
                "当前还没有上一代旧文件或旧写端。",
                code="NO_OLD_GENERATION",
            )
        raise ValidationError(
            f"找不到写入目标 {reference_text!r}；可用 auto、current、old 或 g<代号>。",
            code="UNKNOWN_WRITE_TARGET",
        )

    def append_line(
        self,
        *,
        codename: str | None = None,
        message: str | None = None,
        line: str | None = None,
        target: Any = None,
        writer_id: Any = None,
    ) -> dict[str, Any]:
        codename_text = str(codename).strip() if codename is not None else ""
        codename_value = codename_text or None
        message_value = None if message is None else str(message)

        if line is not None:
            text = str(line)
        elif message_value is not None and message_value != "":
            text = f"[{codename_value}] {message_value}" if codename_value else message_value
        elif codename_value:
            text = codename_value
        else:
            raise ValidationError(
                "请提供代号 codename，或直接提供 line/message 内容。",
                code="MISSING_LINE",
            )

        # Exactly one log line per request.  Accept one trailing newline from
        # curl/JSON users, but reject embedded line breaks.
        text = text.rstrip("\r\n")
        if "\n" in text or "\r" in text:
            raise ValidationError("一次只能追加一行，不能包含换行符。", code="MULTIPLE_LINES")
        if not text:
            raise ValidationError("不能追加空行。", code="EMPTY_LINE")

        payload = text + "\n"

        with self.lock:
            generation = self._resolve_write_generation(target, writer_id, codename_value)
            generation_label_text = generation["label"]
            if not generation.get("writer_open", False):
                raise ConflictError(
                    f"{generation_label_text} 代（{generation['file']}）的写端已关闭；"
                    "关闭后不能再向该代追加。请写入当前代。",
                    code="GENERATION_WRITER_CLOSED",
                    extra={
                        "generation": generation["id"],
                        "generation_id": generation["label"],
                        "file": generation["file"],
                    },
                )

            path = self.service.root / generation["file"]
            path.parent.mkdir(parents=True, exist_ok=True)
            handle = self._handles.get(int(generation["id"]))
            if handle is None or handle.closed:
                handle = path.open("ab")
                self._handles[int(generation["id"])] = handle

            handle.write(payload.encode("utf-8"))
            handle.flush()

            generation["line_count"] = int(generation.get("line_count", 0)) + 1
            generation["last_codename"] = codename_value
            if codename_value:
                codenames = generation.setdefault("codenames", [])
                if codename_value not in codenames:
                    codenames.append(codename_value)
                self._codename_generation[codename_value] = int(generation["id"])

            self.save()
            return {
                "ok": True,
                "appended": True,
                "line": text,
                "line_number": generation["line_count"],
                "codename": codename_value,
                "target": generation.get("role"),
                "generation": generation["id"],
                "generation_id": generation["label"],
                "generation_label": generation["label"],
                "file": generation["file"],
                "path": str(path),
                "writer_open": generation["writer_open"],
                "cursor_after_write": encode_cursor(
                    self.rel_path,
                    generation["id"],
                    int(generation["line_count"]),
                ),
                "state": self.snapshot(),
            }

    # ---------- rotation / close ----------

    def rotate(self) -> dict[str, Any]:
        with self.lock:
            previous = self._previous()
            if previous is not None and previous.get("writer_open", False):
                raise ConflictError(
                    f"上一代 {previous['label']} 的旧写端尚未关闭。"
                    "请先调用“关闭旧写端”；本次轮转已拒绝，现有文件保持原状。",
                    code="OLD_WRITER_OPEN",
                    extra={
                        "previous_generation": previous["id"],
                        "previous_generation_id": previous["label"],
                        "file": previous["file"],
                    },
                )

            reclaimed_info: dict[str, Any] | None = None

            # Retention policy: before adding another previous generation,
            # reclaim the closed generation that is about to become two back.
            if previous is not None:
                old_path = self.service.root / previous["file"]
                handle = self._handles.pop(int(previous["id"]), None)
                if handle is not None and not handle.closed:
                    try:
                        handle.flush()
                        handle.close()
                    except OSError:
                        pass
                try:
                    old_path.unlink()
                except FileNotFoundError:
                    pass
                reclaimed_info = {
                    "id": previous["id"],
                    "label": previous["label"],
                    "file": previous["file"],
                    "reclaimed_at": now_iso(),
                }
                reclaimed = self.state.setdefault("reclaimed", [])
                reclaimed.append(reclaimed_info)
                del reclaimed[:-100]
                self._generations().remove(previous)

            current = self._current()
            current_id = int(current["id"])
            current_handle = self._handles.get(current_id)
            current_path = self.service.root / current["file"]
            if current_handle is None or current_handle.closed:
                current_handle = current_path.open("ab")
                self._handles[current_id] = current_handle
            current_handle.flush()
            try:
                os.fsync(current_handle.fileno())
            except OSError:
                pass

            previous_rel = self.rel_path + ".1"
            previous_path = self.service.root / previous_rel
            previous_path.parent.mkdir(parents=True, exist_ok=True)
            # On POSIX an open handle keeps writing to the renamed inode, which
            # is exactly the old process / old write-end behavior.
            os.replace(current_path, previous_path)

            current["role"] = "previous"
            current["file"] = previous_rel
            current["rotated_at"] = now_iso()
            current["writer_open"] = True

            new_id = self._next_id_locked()
            new_path = self.abs_path
            new_path.parent.mkdir(parents=True, exist_ok=True)
            new_path.touch(exist_ok=True)
            new_handle = new_path.open("ab")
            self._handles[new_id] = new_handle
            new_generation = {
                "id": new_id,
                "label": generation_label(new_id),
                "file": self.rel_path,
                "role": "current",
                "writer_open": True,
                "line_count": 0,
                "created_at": now_iso(),
                "closed_at": None,
                "rotated_at": None,
                "last_codename": None,
                "codenames": [],
            }
            self._generations().append(new_generation)
            self.save()

            return {
                "ok": True,
                "rotated": True,
                "reclaimed": reclaimed_info,
                "old_generation": current_id,
                "old_generation_id": current["label"],
                "previous_generation": current["label"],
                "new_generation": new_id,
                "new_generation_id": new_generation["label"],
                "current_generation": new_generation["label"],
                "previous_file": previous_rel,
                "current_file": self.rel_path,
                "state": self.snapshot(),
            }

    def close_old_writer(
        self,
        *,
        target: Any = None,
        writer_id: Any = None,
        codename: str | None = None,
    ) -> dict[str, Any]:
        with self.lock:
            if target not in (None, "") or writer_id not in (None, ""):
                generation = self._resolve_write_generation(target, writer_id)
            elif codename:
                generation_id = self._codename_generation.get(codename)
                generation = self._find_generation(generation_id) if generation_id else self._previous()
            else:
                generation = self._previous()

            if generation is None:
                return {
                    "ok": True,
                    "closed": False,
                    "changed": False,
                    "already_closed": False,
                    "reason": "NO_OLD_WRITER",
                    "message": "当前没有上一代旧写端需要关闭。",
                    "state": self.snapshot(),
                }

            if generation.get("role") != "previous":
                raise ValidationError(
                    f"{generation['label']} 是当前代写端；本接口只关闭旧（上一代）写端。",
                    code="NOT_OLD_WRITER",
                )

            generation_id = int(generation["id"])
            if not generation.get("writer_open", False):
                return {
                    "ok": True,
                    "closed": True,
                    "changed": False,
                    "already_closed": True,
                    "reason": "ALREADY_CLOSED",
                    "message": f"{generation['label']} 旧写端此前已经关闭。",
                    "generation": generation_id,
                    "generation_id": generation["label"],
                    "file": generation["file"],
                    "state": self.snapshot(),
                }

            handle = self._handles.pop(generation_id, None)
            if handle is not None and not handle.closed:
                handle.flush()
                handle.close()
            generation["writer_open"] = False
            generation["closed_at"] = now_iso()
            self.save()

            return {
                "ok": True,
                "closed": True,
                "changed": True,
                "already_closed": False,
                "message": f"已关闭 {generation['label']} 旧写端；该代不再接受追加。",
                "generation": generation_id,
                "generation_id": generation["label"],
                "file": generation["file"],
                "state": self.snapshot(),
            }

    # ---------- reads ----------

    def _read_file(self, generation: dict[str, Any], offset: int, limit: int) -> dict[str, Any]:
        path = self.service.root / generation["file"]
        lines: list[str] = []
        items: list[dict[str, Any]] = []
        has_more = False

        try:
            handle = path.open("r", encoding="utf-8", errors="replace", newline=None)
        except FileNotFoundError:
            return {
                "lines": [],
                "items": [],
                "has_more": False,
                "next_offset": offset,
                "missing": True,
            }

        with handle:
            for line_number_zero_based, raw_line in enumerate(handle):
                if line_number_zero_based < offset:
                    continue
                if len(lines) >= limit:
                    has_more = True
                    break
                text = raw_line.rstrip("\r\n")
                line_number = line_number_zero_based + 1
                lines.append(text)
                items.append(
                    {
                        "number": line_number,
                        "line_number": line_number,
                        "text": text,
                        "generation": generation["id"],
                        "generation_id": generation["label"],
                        "file": generation["file"],
                    }
                )

        return {
            "lines": lines,
            "items": items,
            "has_more": has_more,
            "next_offset": offset + len(lines),
            "missing": False,
        }

    def read(self, cursor: str | None = None, limit: Any = None) -> dict[str, Any]:
        line_limit, limit_clamped = normalize_limit(limit)
        with self.lock:
            gap = False
            crossed = False
            warning: str | None = None
            decoded = decode_cursor(cursor)
            earliest = self._earliest()
            requested_generation: dict[str, Any] | None = None
            requested_generation_id: int | None = None

            if decoded is None:
                generation = earliest
                offset = 0
            else:
                expected_log = decoded.get("k")
                if expected_log and expected_log != self.rel_path:
                    raise CursorError(
                        f"游标属于 {expected_log}，不能用于当前日志 {self.rel_path}。",
                        code="CURSOR_LOG_MISMATCH",
                    )
                offset = int(decoded.get("o", 0))
                requested_generation_id = decoded.get("g")
                if requested_generation_id is None:
                    generation = earliest
                else:
                    requested_generation = self._find_generation(requested_generation_id)
                    if requested_generation is None:
                        gap = True
                        reclaimed_ids = {
                            int(item.get("id")) for item in self.state.get("reclaimed", [])
                        }
                        if requested_generation_id in reclaimed_ids:
                            reason = "RECLAIMED"
                            warning = (
                                f"游标所在的第 {generation_label(requested_generation_id)} 代文件"
                                "已按保留策略回收，可能有缺口（部分日志缺失）；"
                                f"已从最早保留文件 {earliest['file']} 的开头续读。"
                            )
                        else:
                            reason = "UNKNOWN_GENERATION"
                            warning = (
                                f"游标所在的第 {generation_label(requested_generation_id)} 代文件"
                                "不在当前保留范围内，可能已被回收，可能有缺口；"
                                f"已从最早保留文件 {earliest['file']} 的开头续读。"
                            )
                        generation = earliest
                        offset = 0
                    else:
                        generation = requested_generation

            result = self._read_file(generation, offset, line_limit)

            # If the client is already parked at EOF of a closed previous
            # generation, this next read crosses to the current generation.
            current = self._current()
            if (
                not result["lines"]
                and not result["has_more"]
                and not result.get("missing")
                and int(generation["id"]) != int(current["id"])
                and generation.get("role") == "previous"
                and not generation.get("writer_open", False)
            ):
                crossed = True
                generation = current
                offset = 0
                result = self._read_file(generation, 0, line_limit)

            at_end = not result["has_more"] and not result.get("missing", False)
            is_previous = generation.get("role") == "previous" and int(generation["id"]) != int(
                current["id"]
            )
            writer_open = bool(generation.get("writer_open", False))
            waiting_for_close = bool(is_previous and writer_open and at_end)
            can_cross = bool(is_previous and not writer_open and at_end)

            next_cursor = encode_cursor(
                self.rel_path,
                int(generation["id"]),
                int(result["next_offset"]),
            )
            response_warning = warning
            if result.get("missing"):
                gap = True
                response_warning = (
                    f"游标对应的保留文件 {generation['file']} 不存在，可能已被回收，"
                    "可能有缺口；请使用最早保留文件的新游标。"
                )

            return {
                "ok": True,
                "lines": result["lines"],
                "data": result["lines"],
                "logs": result["lines"],
                "entries": result["items"],
                "items": result["items"],
                "count": len(result["lines"]),
                "returned": len(result["lines"]),
                "limit": line_limit,
                "requested_limit": limit if limit not in (None, "") else MAX_READ_LINES,
                "limit_clamped": limit_clamped,
                "max_limit": MAX_READ_LINES,
                "cursor": next_cursor,
                "next_cursor": next_cursor,
                "requested_cursor": cursor or None,
                "offset": result["next_offset"],
                "generation": generation["id"],
                "generation_id": generation["label"],
                "generation_label": generation["label"],
                "file": generation["file"],
                "path": str(self.service.root / generation["file"]),
                "role": generation.get("role"),
                "crossed": crossed,
                "gap": gap or bool(result.get("missing")),
                "possible_gap": gap or bool(result.get("missing")),
                "warning": response_warning,
                "gap_warning": response_warning,
                "message": response_warning,
                "eof": at_end,
                "at_end": at_end,
                "has_more": bool(result["has_more"]),
                "waiting_for_close": waiting_for_close,
                "waiting_for_old_writer": waiting_for_close,
                "can_cross": can_cross,
                "old_writer_open": self._previous().get("writer_open", False)
                if self._previous()
                else False,
                "start_cursor": encode_cursor(self.rel_path, self._earliest()["id"], 0),
                "state": self.snapshot(),
            }


class LogRotationService:
    """Registry and persisted state for all logs below one root directory."""

    def __init__(self, root: str | os.PathLike[str]) -> None:
        self.root = Path(root).expanduser().resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.state_path = self.root / ".rotation-state.json"
        self.lock = threading.RLock()
        self.managers: dict[str, LogManager] = {}
        self.state: dict[str, Any] = {"version": 1, "logs": {}}
        self._load_state()

    def _load_state(self) -> None:
        if not self.state_path.exists():
            return
        try:
            loaded = json.loads(self.state_path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and isinstance(loaded.get("logs"), dict):
                self.state = loaded
                self.state.setdefault("version", 1)
        except (OSError, json.JSONDecodeError):
            # A broken state file should not make the UI permanently unusable.
            backup = self.state_path.with_suffix(".broken.json")
            try:
                self.state_path.replace(backup)
            except OSError:
                pass
            self.state = {"version": 1, "logs": {}}

    def save_state(self) -> None:
        with self.lock:
            temporary = self.state_path.with_name(
                f".{self.state_path.name}.{os.getpid()}.{threading.get_ident()}.tmp"
            )
            temporary.write_text(
                json.dumps(self.state, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            os.replace(temporary, self.state_path)

    def resolve_path(self, requested: Any) -> tuple[str, Path]:
        raw = DEFAULT_LOG_NAME if requested is None else str(requested).strip()
        if not raw:
            raw = DEFAULT_LOG_NAME
        if raw == "app":
            raw = DEFAULT_LOG_NAME

        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            candidate = self.root / candidate
        candidate = candidate.resolve(strict=False)
        root = self.root.resolve(strict=False)

        try:
            relative = candidate.relative_to(root)
        except ValueError as exc:
            raise ValidationError(
                f"出于安全考虑，只能操作 LOG_DIR={root} 内的文件；收到 {candidate}。",
                code="PATH_OUTSIDE_ROOT",
            ) from exc

        relative_text = relative.as_posix()
        if not relative_text or relative_text == ".":
            raise ValidationError("请提供具体日志文件名，而不是目录。", code="INVALID_LOG_NAME")
        return relative_text, candidate

    def manager(self, requested: Any = DEFAULT_LOG_NAME) -> LogManager:
        relative_text, absolute_path = self.resolve_path(requested)
        with self.lock:
            existing = self.managers.get(relative_text)
            if existing is not None:
                return existing

            log_state = self.state["logs"].setdefault(
                relative_text,
                {
                    "path": relative_text,
                    "next_id": 1,
                    "generations": [],
                    "reclaimed": [],
                },
            )
            manager = LogManager(relative_text, absolute_path, log_state, self)
            self.managers[relative_text] = manager
            self.save_state()
            return manager
