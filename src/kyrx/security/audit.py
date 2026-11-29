"""Tamper-evident audit log.

Every record carries the hash of the previous one, so a missing or altered
record breaks the chain. The log answers the question a premium product gets
asked first: who did what, and can the record be trusted.
"""

from __future__ import annotations

import json
import os
import threading
from dataclasses import dataclass
from pathlib import Path

from blake3 import blake3

from kyrx.reduce.projection import canonical_bytes

__all__ = ["AuditLog", "AuditRecord", "chain_tail"]

GENESIS = "0" * 64

_TAIL_WINDOW_BYTES = 65536


def chain_tail(path: Path) -> tuple[str, int]:
    """The graft point of an audit file: (hash to chain onto, next record index).

    Genesis and 0 when the file is absent, empty, or its tail cannot be
    verified — a torn last line (a crash mid-append) is never continued.
    """
    try:
        with path.open("rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            window = min(size, _TAIL_WINDOW_BYTES)
            handle.seek(size - window)
            tail = handle.read().decode("utf-8", errors="replace")
        lines = [line for line in tail.splitlines() if line.strip()]
        if not lines:
            return GENESIS, 0
        digest, payload = lines[-1].split(" ", 1)
        if blake3(payload.encode("utf-8")).hexdigest() != digest:
            return GENESIS, 0
        body: dict[str, object] = json.loads(payload)
        index = body.get("index")
        if not isinstance(index, int):
            return GENESIS, 0
        return digest, index + 1
    except (OSError, ValueError):
        return GENESIS, 0


@dataclass(frozen=True, slots=True)
class AuditRecord:
    """One recorded action."""

    index: int
    ts: float
    tool: str
    actor: str
    outcome: str
    detail: str
    prev_hash: str
    hash: str


class AuditLog:
    """A hash-chained, append-only record of the calls the server served."""

    def __init__(self, path: Path | None = None) -> None:
        self._path = path
        self._records: list[AuditRecord] = []
        # D19: the chain continues across restarts. A persistent log grafts
        # itself onto the tail of the file; a memory-only one starts at
        # genesis and grafts at attach time.
        base = chain_tail(path) if path is not None else (GENESIS, 0)
        self._chain_base, self._index_base = base
        self._last_hash = self._chain_base
        # Calls reach the log from several threads: the chain position, the
        # in-memory append and the disk write must be one atomic step.
        self._lock = threading.Lock()

    @property
    def last_hash(self) -> str:
        """Hash of the last record."""
        return self._last_hash

    def record(
        self,
        *,
        tool: str,
        actor: str,
        outcome: str,
        detail: str = "",
        ts: float = 0.0,
    ) -> AuditRecord:
        """Append a record to the chain.

        Safe to call from several threads: the file keeps every record, in
        chain order.
        """
        with self._lock:
            index = self._index_base + len(self._records)
            payload = self._payload(
                index=index,
                ts=ts,
                tool=tool,
                actor=actor,
                outcome=outcome,
                detail=detail,
                prev=self._last_hash,
            )
            digest = blake3(payload).hexdigest()
            record = AuditRecord(
                index=index,
                ts=ts,
                tool=tool,
                actor=actor,
                outcome=outcome,
                detail=detail,
                prev_hash=self._last_hash,
                hash=digest,
            )
            self._records.append(record)
            self._last_hash = digest
            self._write([record])
            return record

    def attach(self, path: Path) -> None:
        """Start persisting to ``path``, keeping the history already held.

        D19: the file may already carry a chain (a previous run). The records
        recorded so far are re-chained onto its last hash before being
        written, so the file holds one unbroken chain across restarts.
        """
        with self._lock:
            if self._path is not None:
                return
            base, index = chain_tail(path)
            self._path = path
            if base != GENESIS or index:
                self._chain_base = base
                self._index_base = index
                self._records = self._rechain(self._records, index_base=index, prev=base)
                self._last_hash = self._records[-1].hash if self._records else base
            self._write(self._records)

    def _rechain(
        self, records: list[AuditRecord], *, index_base: int, prev: str
    ) -> list[AuditRecord]:
        """Re-hash the held records onto an existing on-disk chain. Caller holds the lock."""
        rechained: list[AuditRecord] = []
        previous = prev
        for offset, record in enumerate(records):
            index = index_base + offset
            payload = self._payload(
                index=index,
                ts=record.ts,
                tool=record.tool,
                actor=record.actor,
                outcome=record.outcome,
                detail=record.detail,
                prev=previous,
            )
            digest = blake3(payload).hexdigest()
            rechained.append(
                AuditRecord(
                    index=index,
                    ts=record.ts,
                    tool=record.tool,
                    actor=record.actor,
                    outcome=record.outcome,
                    detail=record.detail,
                    prev_hash=previous,
                    hash=digest,
                )
            )
            previous = digest
        return rechained

    @property
    def persistent(self) -> bool:
        """Whether the chain is written to disk."""
        return self._path is not None

    @staticmethod
    def _payload(
        *,
        index: int,
        ts: float,
        tool: str,
        actor: str,
        outcome: str,
        detail: str,
        prev: str,
    ) -> bytes:
        return canonical_bytes(
            {
                "index": index,
                "ts": ts,
                "tool": tool,
                "actor": actor,
                "outcome": outcome,
                "detail": detail,
                "prev": prev,
            }
        )

    @classmethod
    def _payload_of(cls, record: AuditRecord) -> bytes:
        return cls._payload(
            index=record.index,
            ts=record.ts,
            tool=record.tool,
            actor=record.actor,
            outcome=record.outcome,
            detail=record.detail,
            prev=record.prev_hash,
        )

    def _write(self, records: list[AuditRecord]) -> None:
        """Append records to the file, when there is one. Caller holds the lock."""
        if self._path is None or not records:
            return
        self._path.parent.mkdir(parents=True, exist_ok=True)
        with self._path.open("a", encoding="utf-8") as handle:
            for record in records:
                handle.write(record.hash + " " + self._payload_of(record).decode("utf-8") + "\n")

    def records(self) -> list[AuditRecord]:
        """Every record, oldest first."""
        return list(self._records)

    def verify(self) -> bool:
        """Whether the chain is intact.

        Verified from the hash the chain was grafted onto (the tail of the
        file, or genesis): the records before it live on disk, not in memory.
        """
        previous = self._chain_base
        for record in self._records:
            if record.prev_hash != previous:
                return False
            payload = self._payload_of(record)
            if blake3(payload).hexdigest() != record.hash:
                return False
            previous = record.hash
        return True
