"""Lightweight, thread-safe Prometheus SLO metrics registry (zero extra dependencies)."""

from __future__ import annotations

from collections import defaultdict
import threading
from typing import Iterable, Mapping

_DEFAULT_HTTP_BUCKETS = (0.01, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0)
_MAX_SERIES_PER_METRIC = 2048


def _esc_label(val: str) -> str:
    return str(val).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def _fmt_labels(labels: tuple[tuple[str, str], ...]) -> str:
    if not labels:
        return ""
    inner = ",".join(f'{k}="{_esc_label(v)}"' for k, v in labels)
    return "{" + inner + "}"


class MetricsRegistry:
    """In-process thread-safe counter & cumulative histogram collector."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._help: dict[str, tuple[str, str]] = {}
        self._counters: dict[str, dict[tuple[tuple[str, str], ...], float]] = defaultdict(dict)
        self._histograms: dict[str, dict[tuple[tuple[str, str], ...], dict]] = defaultdict(dict)

    def _register_meta(self, name: str, metric_type: str, help_text: str) -> None:
        if name not in self._help and help_text:
            self._help[name] = (metric_type, help_text)

    def inc_counter(
        self,
        name: str,
        value: float = 1.0,
        labels: Mapping[str, str] | None = None,
        help_text: str = "",
    ) -> None:
        key = tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items()))
        with self._lock:
            self._register_meta(name, "counter", help_text)
            series = self._counters[name]
            if key not in series and len(series) >= _MAX_SERIES_PER_METRIC:
                return
            series[key] = series.get(key, 0.0) + float(value)

    def observe_histogram(
        self,
        name: str,
        value: float,
        labels: Mapping[str, str] | None = None,
        buckets: Iterable[float] = _DEFAULT_HTTP_BUCKETS,
        help_text: str = "",
    ) -> None:
        val = max(0.0, float(value))
        key = tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items()))
        b_tuple = tuple(sorted(float(b) for b in buckets))
        with self._lock:
            self._register_meta(name, "histogram", help_text)
            series = self._histograms[name]
            entry = series.get(key)
            if entry is None:
                if len(series) >= _MAX_SERIES_PER_METRIC:
                    return
                entry = {
                    "buckets": b_tuple,
                    "counts": [0 for _ in b_tuple],
                    "sum": 0.0,
                    "count": 0,
                }
                series[key] = entry
            for idx, bound in enumerate(entry["buckets"]):
                if val <= bound:
                    entry["counts"][idx] += 1
            entry["sum"] += val
            entry["count"] += 1

    def render_prometheus_text(
        self,
        gauges: Iterable[tuple[str, str, float, Mapping[str, str] | None]] = (),
    ) -> str:
        lines: list[str] = []
        emitted_gauge_headers: set[str] = set()
        for name, help_text, val, labels in gauges:
            if name not in emitted_gauge_headers:
                lines.append(f"# HELP {name} {help_text}")
                lines.append(f"# TYPE {name} gauge")
                emitted_gauge_headers.add(name)
            lkey = tuple(sorted((str(k), str(v)) for k, v in (labels or {}).items()))
            num_str = str(int(val)) if isinstance(val, int) or float(val).is_integer() else f"{float(val):.4f}"
            lines.append(f"{name}{_fmt_labels(lkey)} {num_str}")

        with self._lock:
            counters_snap = {n: dict(s) for n, s in self._counters.items()}
            hist_snap = {
                n: {k: {**v, "counts": list(v["counts"])} for k, v in s.items()}
                for n, s in self._histograms.items()
            }
            help_snap = dict(self._help)

        for name in sorted(counters_snap):
            _, help_text = help_snap.get(name, ("counter", name))
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} counter")
            for lkey, val in counters_snap[name].items():
                num_str = str(int(val)) if float(val).is_integer() else f"{val:.4f}"
                lines.append(f"{name}{_fmt_labels(lkey)} {num_str}")

        for name in sorted(hist_snap):
            _, help_text = help_snap.get(name, ("histogram", name))
            lines.append(f"# HELP {name} {help_text}")
            lines.append(f"# TYPE {name} histogram")
            for lkey, entry in hist_snap[name].items():
                base_labels = dict(lkey)
                for bound, cnt in zip(entry["buckets"], entry["counts"]):
                    blabels = tuple(sorted({**base_labels, "le": f"{bound:g}"}.items()))
                    lines.append(f"{name}_bucket{_fmt_labels(blabels)} {cnt}")
                inf_labels = tuple(sorted({**base_labels, "le": "+Inf"}.items()))
                lines.append(f"{name}_bucket{_fmt_labels(inf_labels)} {entry['count']}")
                lines.append(f"{name}_sum{_fmt_labels(lkey)} {entry['sum']:.6f}")
                lines.append(f"{name}_count{_fmt_labels(lkey)} {entry['count']}")

        return "\n".join(lines) + "\n"

    def reset(self) -> None:
        with self._lock:
            self._counters.clear()
            self._histograms.clear()


metrics = MetricsRegistry()


def record_http_request(method: str, route: str, status: int, duration_seconds: float) -> None:
    metrics.inc_counter(
        "wrennon_http_requests_total",
        labels={"method": method.upper(), "route": route, "status": str(status)},
        help_text="Total HTTP requests partitioned by method, route template, and status code.",
    )
    metrics.observe_histogram(
        "wrennon_http_request_duration_seconds",
        duration_seconds,
        labels={"method": method.upper(), "route": route},
        help_text="HTTP request latency in seconds.",
    )


def record_ai_turn(outcome: str, duration_seconds: float) -> None:
    metrics.inc_counter(
        "wrennon_ai_turns_total",
        labels={"outcome": outcome},
        help_text="Total WebSocket customer AI turns by terminal outcome.",
    )
    metrics.observe_histogram(
        "wrennon_ai_turn_duration_seconds",
        duration_seconds,
        labels={"outcome": outcome},
        buckets=(0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 20.0),
        help_text="End-to-end AI turn execution latency in seconds.",
    )


def record_llm_call(provider: str, status: str) -> None:
    metrics.inc_counter(
        "wrennon_llm_requests_total",
        labels={"provider": provider, "status": status},
        help_text="Total LLM provider completion attempts by provider and outcome.",
    )


def record_llm_tokens(tokens_in: int, tokens_out: int) -> None:
    if tokens_in > 0:
        metrics.inc_counter(
            "wrennon_llm_tokens_total",
            value=tokens_in,
            labels={"direction": "in"},
            help_text="Cumulative LLM tokens processed by direction.",
        )
    if tokens_out > 0:
        metrics.inc_counter(
            "wrennon_llm_tokens_total",
            value=tokens_out,
            labels={"direction": "out"},
            help_text="Cumulative LLM tokens processed by direction.",
        )


def record_rag_query(mode: str) -> None:
    metrics.inc_counter(
        "wrennon_rag_queries_total",
        labels={"mode": mode},
        help_text="Total KB vector retrieval queries partitioned by execution mode.",
    )


def record_kb_ingestion(status: str) -> None:
    metrics.inc_counter(
        "wrennon_kb_ingestions_total",
        labels={"status": status},
        help_text="Total KB background ingestion worker outcomes.",
    )
