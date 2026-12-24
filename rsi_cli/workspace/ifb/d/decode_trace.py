"""Offline validation of an eight-rank Decode profiler window."""

import gzip
import json
import math
import re
import zlib
from pathlib import Path


_RANKS = tuple(f"dp{i}" for i in range(8))
_EXECUTE = re.compile(r"execute_context_(\d+)\((\d+)\)_generation_(\d+)\((\d+)\)")
_WINDOW = 5


def _read_rank(path):
    opener = gzip.open if path.suffix == ".gz" else open
    try:
        with opener(path, "rb") as stream:
            trace = json.load(stream)
    except (EOFError, zlib.error, ValueError) as exc:
        raise ValueError(f"{path.name}: {exc}") from exc

    events = trace.get("traceEvents") if isinstance(trace, dict) else None
    if not isinstance(events, list):
        raise ValueError(f"{path.name}: invalid traceEvents")
    base = trace.get("baseTimeNanoseconds", 0)
    if type(base) is not int:
        raise ValueError(f"{path.name}: invalid baseTimeNanoseconds")

    kernels = 0
    annotations = []
    for event in events:
        if not isinstance(event, dict):
            raise ValueError(f"{path.name}: invalid trace event")
        if event.get("cat") == "kernel":
            kernels += 1
        if event.get("cat") != "user_annotation":
            continue
        name = event.get("name")
        if not isinstance(name, str):
            raise ValueError(f"{path.name}: invalid annotation name")
        if name.startswith(("execute_context_", "ProfilerStep#")):
            ts = event.get("ts")
            if type(ts) not in (int, float) or not math.isfinite(ts):
                raise ValueError(f"{path.name}: invalid timestamp for {name}")
            annotations.append(event)
    if not kernels:
        raise ValueError(f"{path.name}: no GPU kernels")

    steps = []
    profiler_step = None
    for event in sorted(annotations, key=lambda e: e["ts"]):
        name = event["name"]
        if name.startswith("ProfilerStep#"):
            profiler_step = int(name.partition("#")[2])
            continue
        match = _EXECUTE.fullmatch(name)
        dur = event.get("dur")
        if not match or type(dur) not in (int, float):
            raise ValueError(f"{path.name}: malformed execution event {name}")
        prefill, tokens, bs, rows = map(int, match.groups())
        steps.append({
            "profiler_step": profiler_step,
            "ts_us": event["ts"],
            "dur_us": dur if math.isfinite(dur) else None,
            "prefill": bool(prefill or tokens),
            "bs": bs,
            "rows": rows,
        })
    return {"file": path.name, "base_ns": base, "kernels": kernels, "steps": steps}


def _check_step(steps, concurrency):
    for dp, step in enumerate(steps):
        if step["prefill"]:
            return f"dp{dp}: mixed Prefill"
        if step["bs"] <= 0 or step["rows"] != 6 * step["bs"]:
            return f"dp{dp}: invalid BS={step['bs']}, rows={step['rows']}"
        if step["dur_us"] is None or step["dur_us"] <= 0:
            return f"dp{dp}: invalid duration"
    total = sum(step["bs"] for step in steps)
    if total != concurrency:
        return f"total BS={total}, expected {concurrency}"
    return ""


def inspect_window(trace_dir: Path, concurrency: int) -> dict:
    """Return all execution steps and the zero-based start per rank on success."""
    files = {}
    for path in trace_dir.iterdir():
        if not path.name.endswith((".pt.trace.json", ".pt.trace.json.gz")):
            continue
        workers = re.findall(r"(dp\d+)_", path.name)
        if len(workers) != 1 or workers[0] not in _RANKS:
            raise ValueError(f"invalid worker name: {path.name}")
        rank = workers[0]
        if rank in files:
            raise ValueError(f"duplicate {rank}: {files[rank].name}, {path.name}")
        files[rank] = path
    missing = [rank for rank in _RANKS if rank not in files]
    if missing:
        raise ValueError(f"missing traces: {', '.join(missing)}")

    ranks = {rank: _read_rank(files[rank]) for rank in _RANKS}
    counts = [len(r["steps"]) for r in ranks.values()]
    result = {"ok": False, "reason": "", "ranks": ranks}
    if min(counts) < _WINDOW:
        result["reason"] = f"need {_WINDOW} steps per rank, got {counts}"
        return result

    # Match overlapping execution intervals. A skipped event breaks the streak.
    base = min(r["base_ns"] for r in ranks.values())
    offsets = [(r["base_ns"] - base) / 1000 for r in ranks.values()]
    indices = [0] * len(ranks)
    streak = 0
    previous_bs = previous_id = None
    while all(i < count for i, count in zip(indices, counts)):
        steps = [r["steps"][i] for r, i in zip(ranks.values(), indices)]
        starts = [offset + s["ts_us"] for offset, s in zip(offsets, steps)]
        ends = [t + (s["dur_us"] or 0) for t, s in zip(starts, steps)]
        reason = _check_step(steps, concurrency)
        if min(ends) <= max(starts):
            result["reason"] = reason or "no common execution interval"
            latest = max(starts)
            for dp, end in enumerate(ends):
                if end <= latest:
                    indices[dp] += 1
            streak = 0
            continue

        ids = {s["profiler_step"] for s in steps}
        step_id = steps[0]["profiler_step"]
        bs = [s["bs"] for s in steps]
        if reason or len(ids) != 1:
            result["reason"] = reason or "profiler steps differ across ranks"
            streak = 0
        else:
            if streak and bs != previous_bs:
                result["reason"] = "per-rank BS changed"
                streak = 0
            if streak and previous_id is not None and step_id != previous_id + 1:
                result["reason"] = "non-consecutive profiler steps"
                streak = 0
            streak += 1
            if streak == _WINDOW:
                for rank, i in zip(ranks.values(), indices):
                    rank["window_start"] = i + 1 - _WINDOW
                result.update(ok=True, reason="")
                return result
        previous_bs, previous_id = bs, step_id
        indices = [i + 1 for i in indices]
    return result
