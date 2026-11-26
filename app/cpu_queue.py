"""Compatibility import path for the CPU queue drill engine.

The canonical implementation lives in :mod:`app.queue_drill`; this module
re-exports its public API under the alternate ``app.cpu_queue`` name.
"""
from .queue_drill import (  # noqa: F401
    build_query_index,
    normalize_batches,
    normalize_queue_request,
    query_report_index,
    run_queue_drill,
    simulate_cpu_queue,
    simulate_queue_drill,
)

simulate = simulate_queue_drill
query = query_report_index

__all__ = [
    "build_query_index",
    "normalize_batches",
    "normalize_queue_request",
    "query_report_index",
    "run_queue_drill",
    "simulate",
    "simulate_cpu_queue",
    "simulate_queue_drill",
    "query",
]
