"""SQLite-backed node inventory and resource occupancy."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Callable

from .probe import probe_node

Probe = Callable[[dict], dict]


def default_state_path(root: Path) -> Path:
    return root / "rsi" / ".rsi" / "resources.db"


def _connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=30)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS resources (
            resource_key TEXT PRIMARY KEY, node TEXT NOT NULL, host TEXT NOT NULL,
            gpu_model TEXT, memory_gb INTEGER, gpu_count INTEGER, free_gpus INTEGER,
            gpu_ids TEXT, lock_mhz INTEGER, healthy INTEGER NOT NULL DEFAULT 0,
            base_status TEXT NOT NULL DEFAULT 'offline', checks TEXT NOT NULL DEFAULT '{}',
            reason TEXT, last_seen REAL NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS leases (
            lease_id TEXT PRIMARY KEY, resource_key TEXT NOT NULL, owner TEXT NOT NULL,
            requirements TEXT NOT NULL, gpu_ids TEXT, created_at REAL NOT NULL,
            expires_at REAL NOT NULL, FOREIGN KEY(resource_key) REFERENCES resources(resource_key)
        );
        CREATE INDEX IF NOT EXISTS leases_resource_idx ON leases(resource_key);
    """)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(resources)")}
    if "memory_gb" not in columns:
        conn.execute("ALTER TABLE resources ADD COLUMN memory_gb INTEGER")
    return conn


def register_node(state_path: Path, node: str, host: str | None = None,
                  gpu_model: str | None = None, memory_gb: int | None = None,
                  gpu_count: int | None = None, lock_mhz: int | None = None) -> dict:
    if not node:
        raise ValueError("node 不能为空")
    if gpu_count is not None and gpu_count <= 0:
        raise ValueError("gpu_count 必须大于 0")
    with _connect(state_path) as conn:
        conn.execute("""
            INSERT INTO resources(resource_key,node,host,gpu_model,memory_gb,gpu_count,lock_mhz)
            VALUES(?,?,?,?,?,?,?)
            ON CONFLICT(resource_key) DO UPDATE SET
                host=excluded.host, gpu_model=excluded.gpu_model,
                memory_gb=excluded.memory_gb, gpu_count=excluded.gpu_count,
                lock_mhz=excluded.lock_mhz
        """, (node, node, host or node, gpu_model, memory_gb, gpu_count, lock_mhz))
    return {"registered": node, "state": str(state_path)}


def _expire_leases(conn: sqlite3.Connection, now: float) -> None:
    conn.execute("DELETE FROM leases WHERE expires_at <= ?", (now,))


def _row_to_resource(row: sqlite3.Row, reserved: bool = False) -> dict:
    return {
        "node": row["node"], "host": row["host"],
        "gpu_model": row["gpu_model"], "memory_gb": row["memory_gb"],
        "gpu_count": row["gpu_count"], "free_gpus": row["free_gpus"],
        "lock_mhz": row["lock_mhz"], "healthy": bool(row["healthy"]),
        "checks": json.loads(row["checks"]), "reason": row["reason"],
        "last_seen": row["last_seen"],
        "status": "reserved" if reserved else row["base_status"],
    }


def _resources(conn: sqlite3.Connection) -> list[dict]:
    rows = conn.execute("""
        SELECT r.*, EXISTS(SELECT 1 FROM leases l WHERE l.resource_key = r.resource_key) AS reserved
        FROM resources r ORDER BY r.node
    """).fetchall()
    return [_row_to_resource(row, bool(row["reserved"])) for row in rows]


def refresh(state_path: Path, probe: Probe | None = None, now: float | None = None) -> dict:
    probe = probe or _probe_entry
    timestamp = time.time() if now is None else now
    with _connect(state_path) as conn:
        nodes = [dict(row) for row in conn.execute("SELECT * FROM resources ORDER BY node").fetchall()]
        conn.execute("BEGIN IMMEDIATE")
        _expire_leases(conn, timestamp)
        for entry in nodes:
            result = probe(entry)
            conn.execute("""
                UPDATE resources SET gpu_count=?, free_gpus=?, healthy=?, base_status=?,
                    checks=?, reason=?, last_seen=? WHERE resource_key=?
            """, (
                result.get("gpu_count", entry.get("gpu_count")), result.get("free_gpus"),
                int(bool(result.get("healthy"))),
                "available" if result.get("healthy") else result.get("status", "unhealthy"),
                json.dumps(result.get("checks", {}), ensure_ascii=False),
                result.get("reason"), timestamp, entry["resource_key"],
            ))
        rows = _resources(conn)
    return {"updated_at": timestamp, "resources": rows, "count": len(rows)}


def watch(state_path: Path, interval: int = 30) -> None:
    if interval <= 0:
        raise ValueError("刷新间隔必须大于 0")
    while True:
        refresh(state_path)
        time.sleep(interval)


def _probe_entry(entry: dict) -> dict:
    checks = probe_node(entry['host'], require_gpu=entry.get('gpu_model'),
                        require_manual_mhz=entry.get('lock_mhz'),
                        max_vram_pct=int(entry.get('max_vram_pct', 5)))
    vram = checks['vram']
    gpu_count = entry.get('gpu_count') or vram['gpus']
    busy_count = len(vram['busy'])
    failure = next((check for check in checks.values() if not check['ok']), None)
    status = 'available'
    if failure:
        status = 'busy' if busy_count else 'unhealthy'
    return {
        'healthy': failure is None,
        'status': status,
        'gpu_count': gpu_count,
        'free_gpus': max(vram['gpus'] - busy_count, 0),
        'checks': checks,
        'reason': failure['reason'] if failure else None,
    }


def list_resources(state_path: Path, now: float | None = None) -> dict:
    timestamp = time.time() if now is None else now
    with _connect(state_path) as conn:
        _expire_leases(conn, timestamp)
        rows = _resources(conn)
        updated = conn.execute("SELECT MAX(last_seen) AS value FROM resources").fetchone()["value"]
    return {"updated_at": updated, "resources": rows, "count": len(rows)}


def acquire(state_path: Path, requirements: dict, owner: str = "rsi", ttl: int = 3600,
            freshness: int = 600, now: float | None = None) -> dict:
    if ttl <= 0 or freshness <= 0:
        raise ValueError("占用 ttl 和状态 freshness 必须大于 0")
    timestamp = time.time() if now is None else now
    with _connect(state_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_leases(conn, timestamp)
        candidates = [row for row in _resources(conn) if row["status"] == "available"
                      and timestamp - float(row["last_seen"]) <= freshness
                      and _matches(row, requirements)]
        if not candidates:
            raise ValueError("没有满足要求的可用节点")
        selected = candidates[0]
        lease_id = "lease-" + uuid.uuid4().hex[:12]
        lease = {"lease_id": lease_id, "owner": owner, "node": selected["node"],
                 "host": selected["host"], "requirements": requirements,
                 "created_at": timestamp, "expires_at": timestamp + ttl}
        conn.execute("INSERT INTO leases VALUES (?,?,?,?,?,?,?)", (
            lease_id, selected["node"], owner, json.dumps(requirements),
            None, timestamp, timestamp + ttl))
    return lease


def release(state_path: Path, lease_id: str, owner: str | None = None, now: float | None = None) -> dict:
    timestamp = time.time() if now is None else now
    with _connect(state_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        _expire_leases(conn, timestamp)
        row = conn.execute("SELECT owner FROM leases WHERE lease_id = ?", (lease_id,)).fetchone()
        if row is None:
            raise ValueError(f"占用不存在或已过期：{lease_id}")
        if owner is not None and row["owner"] != owner:
            raise ValueError(f"占用不属于 owner：{lease_id}")
        conn.execute("DELETE FROM leases WHERE lease_id = ?", (lease_id,))
    return {"released": lease_id}


def status(state_path: Path, now: float | None = None) -> dict:
    timestamp = time.time() if now is None else now
    with _connect(state_path) as conn:
        _expire_leases(conn, timestamp)
        rows = _resources(conn)
        leases = [dict(row) for row in conn.execute("SELECT * FROM leases ORDER BY created_at").fetchall()]
    for lease in leases:
        lease["requirements"] = json.loads(lease["requirements"])
    return {"updated_at": max((row["last_seen"] for row in rows), default=None),
            "resources": rows, "leases": leases, "count": len(rows)}


def _matches(row: dict, requirements: dict) -> bool:
    for key in ("node", "gpu_model"):
        expected = requirements.get(key)
        if expected is not None and row.get(key) != expected:
            return False
    if requirements.get("gpu_count") is not None and int(row.get("free_gpus") or 0) < int(requirements["gpu_count"]):
        return False
    if requirements.get("memory_gb") is not None and int(row.get("memory_gb") or 0) != int(requirements["memory_gb"]):
        return False
    if requirements.get("lock_mhz") is not None and row.get("lock_mhz") != requirements["lock_mhz"]:
        return False
    return True
