"""Shared key-value store: a coordination scratchpad for agents.

Agents can leave results for each other, track task state, and take simple locks
(compare-and-set with a TTL). Backed by SQLite in the toolkit's data dir.

Scaling note: SQLite on a PVC means one replica. For several replicas, implement
KVBackend against Redis/Postgres and select it with `options.backend`.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
import weakref
from pathlib import Path
from typing import Any, Literal, Protocol

from mcp.server.mcpserver import MCPServer
from mcp.server.mcpserver.exceptions import ToolError

from mcptemplate.auth import current_principal, requires_scope
from mcptemplate.toolkit import Toolkit, ToolkitContext


Scope = Literal["shared", "private"]


class KVBackend(Protocol):
    def get(self, ns: str, key: str) -> dict[str, Any] | None: ...
    def put(self, ns: str, key: str, value: Any, ttl: float | None, owner: str) -> None: ...
    def cas(self, ns: str, key: str, expected: Any, value: Any, ttl: float | None, owner: str) -> bool: ...
    def delete(self, ns: str, key: str) -> bool: ...
    def list(self, ns: str, prefix: str, limit: int) -> list[str]: ...
    def counts(self) -> dict[str, int]: ...
    def ping(self) -> bool: ...


class SQLiteKV:
    def __init__(self, path: Path | str):
        self._lock = threading.Lock()
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute(
            """CREATE TABLE IF NOT EXISTS kv (
                ns TEXT NOT NULL, key TEXT NOT NULL, value TEXT NOT NULL,
                owner TEXT, updated REAL NOT NULL, expires REAL,
                PRIMARY KEY (ns, key))"""
        )

    def _purge(self, ns: str, key: str | None = None) -> None:
        now = time.time()
        if key is None:
            self._db.execute("DELETE FROM kv WHERE ns=? AND expires IS NOT NULL AND expires<?", (ns, now))
        else:
            self._db.execute("DELETE FROM kv WHERE ns=? AND key=? AND expires IS NOT NULL AND expires<?",
                             (ns, key, now))

    def get(self, ns: str, key: str) -> dict[str, Any] | None:
        with self._lock:
            self._purge(ns, key)
            row = self._db.execute(
                "SELECT value, owner, updated, expires FROM kv WHERE ns=? AND key=?", (ns, key)).fetchone()
        if not row:
            return None
        return {"value": json.loads(row[0]), "owner": row[1], "updated": row[2], "expires": row[3]}

    def _write(self, ns: str, key: str, value: Any, ttl: float | None, owner: str) -> None:
        now = time.time()
        self._db.execute(
            "INSERT OR REPLACE INTO kv (ns, key, value, owner, updated, expires) VALUES (?,?,?,?,?,?)",
            (ns, key, json.dumps(value), owner, now, now + ttl if ttl else None))

    def put(self, ns: str, key: str, value: Any, ttl: float | None, owner: str) -> None:
        with self._lock:
            self._write(ns, key, value, ttl, owner)

    def cas(self, ns: str, key: str, expected: Any, value: Any, ttl: float | None, owner: str) -> bool:
        with self._lock:
            self._purge(ns, key)
            row = self._db.execute("SELECT value FROM kv WHERE ns=? AND key=?", (ns, key)).fetchone()
            current = json.loads(row[0]) if row else None
            if current != expected:
                return False
            self._write(ns, key, value, ttl, owner)
            return True

    def delete(self, ns: str, key: str) -> bool:
        with self._lock:
            return self._db.execute("DELETE FROM kv WHERE ns=? AND key=?", (ns, key)).rowcount > 0

    def list(self, ns: str, prefix: str, limit: int) -> list[str]:
        with self._lock:
            self._purge(ns)
            esc = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            rows = self._db.execute(
                "SELECT key FROM kv WHERE ns=? AND key LIKE ? ESCAPE '\\' ORDER BY key LIMIT ?",
                (ns, esc + "%", limit)).fetchall()
        return [r[0] for r in rows]

    def counts(self) -> dict[str, int]:
        """Live keys by namespace kind ("shared" / "private"), for metrics."""
        with self._lock:
            rows = self._db.execute(
                "SELECT CASE WHEN ns='shared' THEN 'shared' ELSE 'private' END, COUNT(*) FROM kv "
                "WHERE expires IS NULL OR expires>=? GROUP BY 1", (time.time(),)).fetchall()
        return {"shared": 0, "private": 0, **dict(rows)}

    def ping(self) -> bool:
        with self._lock:
            return self._db.execute("SELECT 1").fetchone() == (1,)


# OpenTelemetry keeps the first instrument registered under a name, so the gauge is created
# once per process and observes every live store (normally exactly one).
_LIVE_STORES: "weakref.WeakSet[SQLiteKV]" = weakref.WeakSet()
_GAUGE_REGISTERED = False


def _register_store_for_metrics(store: SQLiteKV, ctx: ToolkitContext) -> None:
    global _GAUGE_REGISTERED
    _LIVE_STORES.add(store)
    if _GAUGE_REGISTERED or ctx.meter is None:
        return
    from opentelemetry.metrics import Observation

    def observe(_options: Any) -> list[Observation]:
        totals = {"shared": 0, "private": 0}
        for st in list(_LIVE_STORES):
            for kind, n in st.counts().items():
                totals[kind] += n
        return [Observation(n, {"namespace.kind": kind}) for kind, n in totals.items()]

    ctx.meter.create_observable_gauge(
        "mcptemplate.kv.keys", callbacks=[observe], unit="{key}",
        description="Live (unexpired) keys in the shared store, by namespace kind")
    _GAUGE_REGISTERED = True


class KVToolkit(Toolkit):
    name = "kv"
    description = "Shared key-value scratchpad with TTLs and compare-and-set locks"

    def __init__(self) -> None:
        self.backend: KVBackend | None = None

    def register(self, mcp: MCPServer, ctx: ToolkitContext) -> None:
        self.backend = SQLiteKV(ctx.data_dir / "kv.sqlite3")
        kv = self.backend
        max_bytes = int(ctx.options.get("max_value_bytes", 256_000))
        # namespace "shared" is visible to everyone; "private" is per-agent.
        def ns_for(scope: str) -> str:
            return f"agent:{current_principal().name}" if scope == "private" else "shared"

        def check_size(value: Any) -> None:
            if len(json.dumps(value)) > max_bytes:
                raise ToolError(f"value exceeds {max_bytes} bytes")

        # Example of a toolkit-defined metric: exported as mcptemplate_kv_keys{namespace_kind=...}
        _register_store_for_metrics(kv, ctx)

        @mcp.tool()
        @requires_scope("read")
        def kv_get(key: str, scope: Scope = "shared") -> dict[str, Any] | None:
            """Read a key. scope='shared' (all agents) or 'private' (only you).
            Returns {value, owner, updated, expires} or null if missing."""
            return kv.get(ns_for(scope), key)

        @mcp.tool()
        @requires_scope("read")
        def kv_list(prefix: str = "", scope: Scope = "shared", limit: int = 100) -> list[str]:
            """List keys starting with prefix (max 1000)."""
            return kv.list(ns_for(scope), prefix, min(max(limit, 1), 1000))

        @mcp.tool()
        @requires_scope("write")
        def kv_put(key: str, value: Any, scope: Scope = "shared", ttl_seconds: float | None = None) -> str:
            """Store any JSON value under key, optionally expiring after ttl_seconds."""
            check_size(value)
            kv.put(ns_for(scope), key, value, ttl_seconds, current_principal().name)
            return "ok"

        @mcp.tool()
        @requires_scope("write")
        def kv_compare_and_set(key: str, expected: Any, value: Any, scope: Scope = "shared",
                               ttl_seconds: float | None = None) -> bool:
            """Atomically set key to value only if it currently equals expected (null = absent).
            Returns true on success. Use for locks: expected=null, value='<your name>', ttl_seconds=60."""
            check_size(value)
            return kv.cas(ns_for(scope), key, expected, value, ttl_seconds, current_principal().name)

        @mcp.tool()
        @requires_scope("write")
        def kv_delete(key: str, scope: Scope = "shared") -> bool:
            """Delete a key. Returns true if it existed."""
            return kv.delete(ns_for(scope), key)

    async def ready(self) -> bool:
        return self.backend is not None and self.backend.ping()
