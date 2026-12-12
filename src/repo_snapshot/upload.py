"""Checkpointed scheduling shared by staging uploads and in-place promotion."""

from __future__ import annotations

import hashlib
import itertools
import json
import time
from collections import deque
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from pydantic import BaseModel, Field

from ._foundation import atomic_write_text, get_logger

if TYPE_CHECKING:
    from threading import Event

    from .remote import Rclone, RemoteError

log = get_logger("upload")


class Batch(BaseModel):
    group: str
    files: list[str]
    file_list_digest: str
    content_digest: str
    bytes: int
    state: Literal["pending", "done", "failed"] = "pending"
    attempts: int = 0
    duration_seconds: float = 0


class UploadProgress(BaseModel):
    snapshot_name: str
    scope: str
    remote_root: str
    created_at: str
    target: str
    base: str | None = None
    reconciled_paths: str = ""
    adaptive_limits: tuple[int, int] | None = None
    complete: bool = False
    batches: dict[str, Batch] = Field(default_factory=dict)
    superseded: list[Batch] = Field(default_factory=list)

    @property
    def outstanding(self) -> list[str]:
        return [key for key, batch in self.batches.items() if batch.state != "done"]

    def summary(self) -> dict:
        outstanding = self.outstanding
        return {
            "snapshot_name": self.snapshot_name,
            "complete": self.complete,
            "outstanding": outstanding,
            "outstanding_batches": [
                {
                    "id": key,
                    "repo": self.batches[key].group,
                    "state": self.batches[key].state,
                    "files": len(self.batches[key].files),
                    "bytes": self.batches[key].bytes,
                }
                for key in outstanding
            ],
            "done": len(self.batches) - len(outstanding),
            "total": len(self.batches),
            "bytes_done": sum(b.bytes for b in self.batches.values() if b.state == "done"),
            "bytes_total": sum(b.bytes for b in self.batches.values()),
        }

    @classmethod
    def load(cls, state_dir: Path, snapshot_name: str) -> UploadProgress | None:
        path = state_dir / "uploads" / f"{snapshot_name}.json"
        if path.is_file():
            return cls.model_validate_json(path.read_bytes())
        return None

    def save(self, state_dir: Path) -> None:
        doc = self.model_dump()
        doc["outstanding"] = self.outstanding
        payload = json.dumps(doc, indent=2) + "\n"
        # The snapshot journal is authoritative after an interruption. Status reads the
        # latest publication, which a resumed upload refreshes from the journal.
        journal = state_dir / "uploads" / f"{self.snapshot_name}.json"
        for path in (journal, state_dir / "progress.json"):
            if not path.is_file() or path.read_text("utf-8") != payload:
                atomic_write_text(path, payload)
        if self.complete:
            completed = journal.parent / "completed"
            completed.mkdir(exist_ok=True)
            journal.replace(completed / journal.name)


def read_upload_summary(state_dir: Path) -> dict | None:
    path = state_dir / "progress.json"
    if not path.is_file():
        return None
    upload = UploadProgress.model_validate_json(path.read_bytes())
    journal = state_dir / "uploads" / f"{upload.snapshot_name}.json"
    if upload.complete and not journal.is_file():
        journal = journal.parent / "completed" / journal.name
    if journal.is_file():
        upload = UploadProgress.model_validate_json(journal.read_bytes())
    return upload.summary()


def upload_journals(state_dir: Path) -> list[UploadProgress]:
    return [
        UploadProgress.model_validate_json(path.read_bytes())
        for path in sorted((state_dir / "uploads").glob("*.json"), reverse=True)
    ]


Inventory = dict[str, tuple[int, str]]
Limits = tuple[int, int]


def inventory(root: Path) -> Inventory:
    contents = {}
    for path in sorted(root.rglob("*")):
        if path.is_file():
            with path.open("rb") as stream:
                digest = hashlib.file_digest(stream, "sha256").hexdigest()
            contents[path.relative_to(root).as_posix()] = (path.stat().st_size, digest)
    return contents


def _digest(value: object) -> str:
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def _batches(group: str, files: list[str], entries: Inventory, limits: Limits) -> list[Batch]:
    max_files, max_bytes = limits
    batches = []
    paths: list[str] = []
    size = 0
    for name in files:
        nbytes = entries[name][0]
        # The raw rclone list uses line delimiters. Copy such paths individually.
        special = "\n" in name or "\r" in name
        if paths and (len(paths) >= max_files or size + nbytes > max_bytes or special):
            batches.append(_batch(group, paths, size, entries))
            paths, size = [], 0
        paths.append(name)
        size += nbytes
        if special:
            batches.append(_batch(group, paths, size, entries))
            paths, size = [], 0
    if paths:
        batches.append(_batch(group, paths, size, entries))
    return batches


def _batch(group: str, files: list[str], size: int, entries: Inventory) -> Batch:
    return Batch(
        group=group,
        bytes=size,
        files=files,
        file_list_digest=_digest(files),
        content_digest=_digest([entries[file] for file in files]),
    )


_METADATA = "snapshot/metadata"


def _group(path: str) -> str:
    parts = path.split("/")
    if parts[0] == "repos" and len(parts) > 2:
        return parts[1]
    if parts[0] == "zips" and len(parts) == 2:
        return parts[1].removesuffix(".zip")
    return _METADATA


def upload_batches(
    rc: Rclone,
    root: Path,
    remote: str,
    progress: UploadProgress,
    entries: Inventory,
    required: set[str],
    stop: Event | None = None,
) -> None:
    from .remote import RemoteError

    cfg = rc.cfg.remote
    state_dir = rc.cfg.state_dir
    maximum = cfg.batch_max_files, cfg.batch_max_bytes
    minimum = cfg.batch_min_files, cfg.batch_min_bytes
    limits = maximum
    if cfg.batch_adaptive and progress.adaptive_limits is not None:
        files, nbytes = progress.adaptive_limits
        limits = (
            min(maximum[0], max(minimum[0], files)),
            min(maximum[1], max(minimum[1], nbytes)),
        )
    groups: dict[str, list[str]] = {}
    for path in entries:
        groups.setdefault(_group(path), []).append(path)

    previous = progress.batches
    progress.batches = {}
    queue: deque[tuple[Batch, bool]] = deque()
    priority = rc.cfg.source.priority_order()
    unlisted = len(rc.cfg.source.priority) + 1
    for group, paths in sorted(
        groups.items(),
        key=lambda item: (
            item[0] == _METADATA,
            priority.get(item[0], (unlisted, 0)),
            sum(entries[p][0] for p in item[1]),
            item[0],
        ),
    ):
        remaining = set(paths)
        for saved in previous.values():
            if saved.group != group or not remaining.issuperset(saved.files):
                continue
            fits = len(saved.files) == 1 or (
                len(saved.files) <= maximum[0] and saved.bytes <= maximum[1]
            )
            if (
                saved.state == "done"
                and fits
                and saved.content_digest == _digest([entries[p] for p in saved.files])
            ):
                remaining.difference_update(saved.files)
                queue.append((saved, True))
        queue.extend((b, False) for b in _batches(group, sorted(remaining), entries, limits))

    run_attempts: dict[str, int] = {}
    errors: dict[str, RemoteError] = {}
    split_children: set[str] = set()

    def add(batch: Batch) -> None:
        key = batch.file_list_digest
        saved = previous.get(key)
        if saved and not batch.attempts and saved.content_digest == batch.content_digest:
            batch.attempts = saved.attempts
        progress.batches[key] = batch

    def reshape() -> None:
        planned = list(queue)
        queue.clear()
        for group, segment in itertools.groupby(
            planned,
            key=lambda item: (
                item[0].group,
                item[1]
                or item[0].file_list_digest in run_attempts
                or item[0].file_list_digest in split_children,
            ),
        ):
            old = list(segment)
            if group[1]:
                queue.extend(old)
                continue
            for batch, _ in old:
                progress.batches.pop(batch.file_list_digest)
            paths = [path for batch, _ in old for path in batch.files]
            for batch in _batches(group[0], paths, entries, limits):
                add(batch)
                queue.append((batch, False))

    def transfer(batch: Batch, verify: bool) -> tuple[float, RemoteError | None, bool]:
        started = time.monotonic()

        def time_left() -> float:
            remaining = cfg.batch_timeout_seconds - (time.monotonic() - started)
            if remaining <= 0:
                raise RemoteError("upload batch timed out", timed_out=True, code=124)
            return remaining

        try:
            if verify and rc.batch_present(remote, batch.files, batch.bytes, timeout=time_left()):
                return time.monotonic() - started, None, True
            rc.copy_batch(root, remote, batch.files, timeout=time_left())
            must_verify = [path for path in batch.files if path in required]
            if must_verify and not rc.batch_present(
                remote,
                must_verify,
                sum(entries[path][0] for path in must_verify),
                timeout=time_left(),
            ):
                raise RemoteError("required files in the upload batch failed verification")
        except RemoteError as exc:
            return time.monotonic() - started, exc, False
        return time.monotonic() - started, None, False

    for batch, _ in queue:
        add(batch)
    progress.save(state_dir)
    started = time.monotonic()
    sent = 0
    with ThreadPoolExecutor(max_workers=rc.batch_slots) as pool:
        running = {}
        while queue or running:
            while queue and len(running) < rc.batch_slots and (stop is None or not stop.is_set()):
                busy = {batch.group for batch, _ in running.values()}
                ready = next(
                    (n for n, (batch, _) in enumerate(queue) if batch.group not in busy), None
                )
                if ready is None:
                    break
                queue.rotate(-ready)
                batch, verify = queue.popleft()
                queue.rotate(ready)
                key = batch.file_list_digest
                run_attempts[key] = run_attempts.get(key, 0) + 1
                if not verify:
                    batch.state = "pending"
                    batch.attempts += 1
                    # A pending batch can be safely repeated with --checksum after interruption.
                    progress.save(state_dir)
                elapsed = max(time.monotonic() - started, 0.001)
                rate = sent / elapsed
                remaining = sum(b.bytes for b in progress.batches.values() if b.state != "done")
                log.info(
                    "batch_started",
                    batch_id=key[:12],
                    repo=batch.group,
                    files=len(batch.files),
                    bytes=batch.bytes,
                    attempt=batch.attempts,
                    verify=verify,
                    bytes_per_second=round(rate),
                    eta_seconds=round(remaining / rate) if rate else None,
                )
                running[pool.submit(transfer, batch, verify)] = batch, verify

            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for job in finished:
                batch, verify = running.pop(job)
                elapsed, error, reused = job.result()
                key = batch.file_list_digest
                if not reused:
                    batch.attempts += int(verify)
                    batch.duration_seconds = round(elapsed, 3)
                batch.state = "failed" if error else "done"
                updated_limits = limits
                if error:
                    if error.timed_out and cfg.batch_adaptive:
                        updated_limits = (
                            min(limits[0], max(minimum[0], len(batch.files) // 2)),
                            min(limits[1], max(minimum[1], batch.bytes // 2)),
                        )
                    smaller = _batches(batch.group, batch.files, entries, updated_limits)
                    if error.timed_out and len(smaller) > 1:
                        progress.batches.pop(key)
                        progress.superseded.append(batch)
                        for child in smaller:
                            split_children.add(child.file_list_digest)
                            add(child)
                            queue.append((child, False))
                    elif run_attempts[key] <= cfg.batch_retries and not error.auth:
                        queue.append((batch, False))
                    else:
                        errors[key] = error
                else:
                    if not reused:
                        sent += batch.bytes
                    if cfg.batch_adaptive and elapsed < cfg.batch_timeout_seconds / 4:
                        updated_limits = (
                            min(maximum[0], limits[0] * 2),
                            min(maximum[1], limits[1] * 2),
                        )
                if updated_limits != limits:
                    limits = updated_limits
                    progress.adaptive_limits = limits
                    reshape()
                progress.save(state_dir)
                rate = sent / max(time.monotonic() - started, 0.001)
                remaining = sum(b.bytes for b in progress.batches.values() if b.state != "done")
                log.info(
                    "batch_finished",
                    batch_id=key[:12],
                    repo=batch.group,
                    files=len(batch.files),
                    bytes=batch.bytes,
                    state=batch.state,
                    seconds=round(elapsed, 3),
                    reused=reused,
                    bytes_per_second=round(rate),
                    eta_seconds=round(remaining / rate) if rate else None,
                )

    if stop is not None and stop.is_set():
        raise RemoteError("upload interrupted")
    if errors:
        first = next(iter(errors.values()))
        raise RemoteError(
            f"{len(errors)} upload batch(es) outstanding; {first}",
            auth=first.auth,
            code=first.code,
            timed_out=first.timed_out,
        )
