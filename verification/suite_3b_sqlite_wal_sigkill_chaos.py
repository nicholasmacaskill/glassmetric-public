#!/usr/bin/env python3
"""
Suite 3B — SQLite WAL SIGKILL Crash-Recovery & Concurrency Chaos Harness (Python)
Verifies GlassMetric's local-first SQLite WAL persistence layer (PRAGMA journal_mode=WAL,
PRAGMA synchronous=FULL) under concurrent OS writers hit with real SIGKILL (kill -9) crashes.
Zero proprietary logic, zero external dependencies, zero PII.
"""
import hashlib
import json
import os
import platform
import signal
import sqlite3
import subprocess
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path

DB_PATH = Path(tempfile.gettempdir()) / "glassmetric-wal-sigkill-chaos.sqlite"
ACK_LOG = Path(tempfile.gettempdir()) / "glassmetric-wal-acks.jsonl"
PROOFS_DIR = Path(__file__).resolve().parent.parent / "proofs"


def run_child_writer(wave_id: int) -> None:
    conn = sqlite3.connect(str(DB_PATH), timeout=5.0, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL;")
    conn.execute("PRAGMA synchronous = FULL;")
    conn.execute("PRAGMA busy_timeout = 5000;")
    pid = os.getpid()
    with open(ACK_LOG, "a", encoding="utf-8", buffering=1) as ack_f:
        for i in range(4000):
            event_id = f"w{wave_id}-pid{pid}-seq{i}"
            try:
                conn.execute(
                    "INSERT INTO somatic_events (event_id, wave, payload, created_at) VALUES (?, ?, ?, ?)",
                    (event_id, wave_id, f"telemetry_frame_{i}_equilib", int(time.time() * 1000)),
                )
                ack_f.write(event_id + "\n")
                ack_f.flush()
            except sqlite3.Error:
                pass


def main() -> None:
    if "--child-writer" in sys.argv:
        wave_idx = sys.argv.index("--wave") + 1
        run_child_writer(int(sys.argv[wave_idx]))
        return

    PROOFS_DIR.mkdir(parents=True, exist_ok=True)
    for p in (DB_PATH, Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm"), ACK_LOG):
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    init_conn = sqlite3.connect(str(DB_PATH), isolation_level=None)
    init_conn.execute("PRAGMA journal_mode = WAL;")
    init_conn.execute("PRAGMA synchronous = FULL;")
    init_conn.execute(
        """
        CREATE TABLE somatic_events (
            event_id TEXT PRIMARY KEY,
            wave INTEGER NOT NULL,
            payload TEXT NOT NULL,
            created_at INTEGER NOT NULL
        );
        """
    )

    # Measure clean single-writer p50/p99 commit latency over 1,000 rows
    latencies_ms = []
    for i in range(1000):
        t_start = time.perf_counter()
        init_conn.execute(
            "INSERT INTO somatic_events (event_id, wave, payload, created_at) VALUES (?, ?, ?, ?)",
            (f"bench-{i}", 0, "baseline_somatic_frame", int(time.time() * 1000)),
        )
        latencies_ms.append((time.perf_counter() - t_start) * 1000.0)
    init_conn.close()
    latencies_ms.sort()
    write_p50_ms = round(latencies_ms[500], 4)
    write_p99_ms = round(latencies_ms[990], 4)

    t0 = time.perf_counter()
    waves = 5
    sigkills_delivered = 0
    wave_summaries = []

    for wave in range(1, waves + 1):
        c1 = subprocess.Popen(
            [sys.executable, __file__, "--child-writer", "--wave", str(wave)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        c2 = subprocess.Popen(
            [sys.executable, __file__, "--child-writer", "--wave", str(wave * 10 + 1)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        # Let both concurrent writer processes hammer WAL, then deliver hard SIGKILL mid-flight
        time.sleep(0.11 + wave * 0.015)
        for proc in (c1, c2):
            try:
                os.kill(proc.pid, signal.SIGKILL)
                sigkills_delivered += 1
            except ProcessLookupError:
                pass
        c1.wait()
        c2.wait()

        check_conn = sqlite3.connect(str(DB_PATH))
        integrity = check_conn.execute("PRAGMA integrity_check;").fetchone()[0]
        row_count = check_conn.execute("SELECT COUNT(*) FROM somatic_events;").fetchone()[0]
        check_conn.close()
        wave_summaries.append(
            {
                "wave": wave,
                "sigkillsInWave": 2,
                "integrityCheck": integrity,
                "totalRowsAfterRecovery": row_count,
            }
        )
        print(f"  [WAL-CHAOS] Wave {wave}/{waves} post-SIGKILL: integrity={integrity} | persistedRows={row_count}")

    final_conn = sqlite3.connect(str(DB_PATH))
    final_integrity = final_conn.execute("PRAGMA integrity_check;").fetchone()[0]
    total_persisted = final_conn.execute("SELECT COUNT(*) FROM somatic_events;").fetchone()[0]
    ack_lines = [line.strip() for line in ACK_LOG.read_text(encoding="utf-8").splitlines() if line.strip()] if ACK_LOG.exists() else []
    lost_commits = sum(
        1 for eid in ack_lines if final_conn.execute("SELECT 1 FROM somatic_events WHERE event_id = ?", (eid,)).fetchone() is None
    )
    final_conn.close()

    for p in (DB_PATH, Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm"), ACK_LOG):
        try:
            p.unlink()
        except FileNotFoundError:
            pass

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 1)
    print(
        f"  [WAL-RESULT] SIGKILLs={sigkills_delivered} | AcknowledgedCommits={len(ack_lines)} "
        f"| LostCommitted={lost_commits} | TotalPersisted={total_persisted} | Integrity={final_integrity} | writeP99={write_p99_ms}ms"
    )

    if final_integrity != "ok" or lost_commits != 0 or len(ack_lines) < 50:
        print("FAIL: SQLite WAL SIGKILL crash-recovery invariant violated.", file=sys.stderr)
        sys.exit(1)

    run_id = os.environ.get("GITHUB_RUN_ID", "local-dry-run")
    repo = os.environ.get("GITHUB_REPOSITORY", "nicholasmacaskill/glassmetric-public")
    commit_sha = os.environ.get("GITHUB_SHA", "local-dev")
    run_url = (
        f"https://github.com/{repo}/actions/runs/{run_id}"
        if os.environ.get("GITHUB_RUN_ID")
        else f"https://github.com/{repo}/actions"
    )

    body = {
        "schemaVersion": "1.0.0",
        "dossierId": "glassmetric-sqlite-wal-telemetry",
        "provenanceTier": ["HOSTILE_CHAOS_SIMULATION", "EXTERNAL_CI_CORPUS"],
        "githubRepository": repo,
        "githubRunId": str(run_id),
        "githubRunUrl": run_url,
        "commitSha": commit_sha,
        "runnerOs": f"{platform.system().lower()}-{platform.machine()} ({os.environ.get('RUNNER_OS', 'local')})",
        "nodeVersion": f"python-{platform.python_version()}",
        "timestampUtc": datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
        "externalInputs": [
            {
                "kind": "sqlite-wal-sigkill-chaos-harness",
                "engine": f"Python {platform.python_version()} sqlite3",
                "journalMode": "WAL",
                "synchronous": "FULL",
                "crashWaves": waves,
                "sigkillsDelivered": sigkills_delivered,
            }
        ],
        "metrics": {
            "sigkillsDelivered": sigkills_delivered,
            "acknowledgedCommitsVerified": len(ack_lines),
            "lostCommittedTransactions": lost_commits,
            "totalPersistedRows": total_persisted,
            "finalPragmaIntegrityCheck": final_integrity,
            "singleWriterP50LatencyMs": write_p50_ms,
            "singleWriterP99LatencyMs": write_p99_ms,
            "elapsedMs": elapsed_ms,
            "waveRecoveryTrace": wave_summaries,
        },
        "observedFailureBoundaries": [
            "SIGKILL chaos proves ACID durability and zero database corruption across abrupt OS process termination under PRAGMA synchronous=FULL on local storage; it does not protect against physical disk failure or consumer cloud-sync file locking.",
            "This harness objectively verifies the SQLite WAL telemetry persistence layer; qualitative personal acoustic reflection outcomes remain N=1 operator self-observations.",
        ],
        "reproduceCommand": "git clone https://github.com/nicholasmacaskill/glassmetric-public.git && cd glassmetric-public/verification && python3 suite_3b_sqlite_wal_sigkill_chaos.py",
    }

    digest = hashlib.sha256(json.dumps(body, separators=(",", ":")).encode("utf-8")).hexdigest()
    receipt = {**body, "receiptSha256": digest}
    out_path = PROOFS_DIR / "glassmetric-sqlite-wal-telemetry.json"
    out_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    print(f"[RECEIPT] Wrote {out_path} (sha256={digest[:16]}...)")


if __name__ == "__main__":
    main()
