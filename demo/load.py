# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Open-loop load for the demo: Poisson arrivals at a fixed rate per step, through the router."""
from __future__ import annotations

import collections
import random
import statistics
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Callable


@dataclass(frozen=True)
class Step:
    name: str
    rps: float
    max_seconds: float


def schedule(capacity_rps: float) -> list[Step]:
    """A staircase, in multiples of what one copy serves.

    The controller's utilization (60 s mean of 10 s maximum concurrency) reads above the load fraction:
    around 0.5x (by 0.8x at the latest) it crosses prewarm_at (0.7) and the hunt starts before home is
    full. The peak, 1.5x, fits home plus one overflow (the default on-demand blueprint allows one
    instance), so neither saturates. Recover at 0.25x read ~0.45 in the first measured run, below
    close_at (0.6), so the spill closes. A higher peak or a jump straight to it overloads both copies,
    and they keep working through abandoned requests."""
    return [Step("baseline", capacity_rps * 0.25, 180),
            Step("ramp-0.5x", capacity_rps * 0.5, 180),
            Step("ramp-0.8x", capacity_rps * 0.8, 180),
            Step("ramp-1.2x", capacity_rps * 1.2, 120),
            Step("overload", capacity_rps * 1.5, 1200),
            Step("recover", capacity_rps * 0.25, 1800)]


def summarize(records: list[dict]) -> dict:
    ok = [r for r in records if r.get("ok")]
    lat = sorted(r["latency"] for r in ok)
    regions = collections.Counter(r["region"] for r in ok)
    return {"done": len(records), "ok": len(ok), "errors": len(records) - len(ok),
            "p50": statistics.median(lat) if lat else 0.0,
            "p90": lat[int(0.9 * (len(lat) - 1))] if lat else 0.0,
            "share": {k: v / len(ok) for k, v in regions.items()} if ok else {},
            "error_codes": dict(collections.Counter(r["error"] for r in records if not r.get("ok")))}


def _error_code(e: Exception) -> str:
    response = getattr(e, "response", None)
    if isinstance(response, dict):
        return str(response.get("Error", {}).get("Code") or type(e).__name__)
    return type(e).__name__


def run_load(send: Callable[[], tuple[str, str, bool]], steps: list[Step], on_window: Callable[[dict], None],
             until: Callable[[Step, float], bool], rng: random.Random | None = None,
             window_seconds: float = 10.0, check_seconds: float = 5.0) -> list[dict]:
    """send() -> (region, reason, retried). until(step, elapsed) True ends the step early.

    until() is evaluated at most once per check_seconds per step (the result is cached in between),
    so a slow until() (a DynamoDB read) does not throttle the open-loop sender.
    """
    for step in steps:
        if step.rps <= 0:
            raise ValueError(f"step {step.name!r}: rps must be > 0, got {step.rps}")
    rng = rng or random.Random()
    lock, window, all_records = threading.Lock(), [], []
    current = {"step": steps[0].name if steps else ""}  # the step being sent, for the window label
    stop = threading.Event()
    t0 = time.time()

    def one(step: Step, submitted: float) -> None:
        rec = {"t": round(submitted - t0, 3), "step": step.name}
        try:
            region, reason, retried = send()
            rec.update(ok=True, region=region, reason=reason, retried=retried)
        except Exception as e:  # noqa: BLE001 - every failure is a data point
            rec.update(ok=False, error=_error_code(e))
        rec["latency"] = round(time.time() - submitted, 3)
        with lock:
            window.append(rec)
            all_records.append(rec)

    def drain() -> list[dict]:
        with lock:
            w, window[:] = list(window), []
        return w

    def emit(w: list[dict]) -> None:
        try:
            on_window({**summarize(w), "step": current["step"]})
        except Exception as e:  # noqa: BLE001 - a reporting bug must not stop the load
            print(f"on_window failed: {type(e).__name__}: {e}", file=sys.stderr)

    def reporter() -> None:
        while not stop.wait(window_seconds):
            emit(drain())

    thread = threading.Thread(target=reporter, daemon=True)
    thread.start()
    try:
        with ThreadPoolExecutor(max_workers=256) as pool:
            for step in steps:
                current["step"] = step.name
                started = nxt = time.time()
                last_check, finished = None, False
                while time.time() - started < step.max_seconds:
                    now = time.time()
                    if last_check is None or now - last_check >= check_seconds:
                        last_check = now
                        finished = bool(until(step, now - started))
                    if finished:
                        break
                    pool.submit(one, step, time.time())
                    nxt += rng.expovariate(step.rps)
                    time.sleep(max(0.0, nxt - time.time()))
    finally:
        stop.set()
        thread.join()
    last = drain()
    if last:
        emit(last)
    return all_records
