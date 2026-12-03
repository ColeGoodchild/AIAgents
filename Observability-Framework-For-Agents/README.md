# GenAI Observability Template

A copy-paste starter for adding **metrics, traces, and logs** to any LLM or AI-agent application in Python using **OpenTelemetry**, and visualizing everything in **Grafana** backed by **Prometheus** (metrics), **Tempo** (traces), and **Loki** (logs).

It answers the questions you actually have in production:

| Question | Signal |
|---|---|
| How many tokens are we using, per model, split by input vs. output? | Metric |
| How much are we spending (per hour, per model, per agent run)? | Metric |
| How long until the user sees the first token (TTFT)? | Metric + span attribute |
| What is our end-to-end agent latency (p50/p95/p99)? | Metric |
| What is our LLM error rate, and which error types? | Metric |
| Why was *this* run slow or wrong? Which LLM call or tool was responsible? | Trace |
| What did the app log during that run? | Logs linked to the trace |

---

## Table of contents

1. [Architecture](#1-architecture)
2. [What gets emitted (telemetry reference)](#2-what-gets-emitted-telemetry-reference)
3. [Repository layout](#3-repository-layout)
4. [Quick start (5 minutes, no API keys)](#4-quick-start-5-minutes-no-api-keys)
5. [Step-by-step implementation guide](#5-step-by-step-implementation-guide)
   - [Step 1: Install dependencies](#step-1-install-dependencies)
   - [Step 2: Bootstrap OpenTelemetry (traces, metrics, logs)](#step-2-bootstrap-opentelemetry-traces-metrics-logs)
   - [Step 3: Define the metric instruments](#step-3-define-the-metric-instruments)
   - [Step 4: Add a pricing table for cost tracking](#step-4-add-a-pricing-table-for-cost-tracking)
   - [Step 5: Wrap LLM calls (tokens, cost, TTFT, errors, latency)](#step-5-wrap-llm-calls-tokens-cost-ttft-errors-latency)
   - [Step 6: Provider adapters](#step-6-provider-adapters)
   - [Step 7: Instrument the agent loop and tools](#step-7-instrument-the-agent-loop-and-tools)
   - [Step 8: Correlate logs with traces](#step-8-correlate-logs-with-traces)
   - [Step 9: Configure the OpenTelemetry Collector](#step-9-configure-the-opentelemetry-collector)
   - [Step 10: Configure Prometheus (and alert rules)](#step-10-configure-prometheus-and-alert-rules)
   - [Step 11: Configure Tempo and Loki](#step-11-configure-tempo-and-loki)
   - [Step 12: Provision Grafana data sources](#step-12-provision-grafana-data-sources)
   - [Step 13: Build dashboards (PromQL reference)](#step-13-build-dashboards-promql-reference)
   - [Step 14: Run the demo to verify the pipeline](#step-14-run-the-demo-to-verify-the-pipeline)
6. [Integrating into your existing application](#6-integrating-into-your-existing-application)
7. [Configuration reference](#7-configuration-reference)
8. [Production hardening](#8-production-hardening)
9. [Troubleshooting](#9-troubleshooting)
10. [Spec status and compatibility](#10-spec-status-and-compatibility)

---

## 1. Architecture

```mermaid
flowchart LR
    app["Your LLM / agent app<br/>(OpenTelemetry SDK)"] -->|"OTLP (gRPC :4317)<br/>metrics + traces + logs"| col["OpenTelemetry Collector"]
    prom["Prometheus"] -.->|"scrapes :8889/metrics"| col
    col -->|"OTLP traces"| tempo["Tempo"]
    col -->|"OTLP/HTTP logs"| loki["Loki"]
    prom --> graf["Grafana"]
    tempo --> graf
    loki --> graf
```

**Why a Collector in the middle?**

- Your app speaks one protocol (OTLP) to one endpoint. Swapping or adding a backend (Grafana Cloud, Mimir, Datadog) is a Collector config change, not an app change.
- The Collector batches, retries, and buffers, so a slow backend never blocks your request path.
- You can later add sampling, PII scrubbing, and enrichment centrally.

**Design choice: metrics are never sampled.** Traces can be sampled to control cost, but token, cost, latency, and error metrics are computed from every call, so your dashboards and alerts stay accurate regardless of trace sampling.

---

## 2. What gets emitted (telemetry reference)

### Metrics

Names follow the [OpenTelemetry GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) wherever one exists. Cost has no standard metric, so it is a custom one.

| OTel instrument | Type | Unit | Key attributes | Prometheus series | Answers |
|---|---|---|---|---|---|
| `gen_ai.client.token.usage` | Histogram | `{token}` | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.token.type` (`input`/`output`) | `gen_ai_client_token_usage_{bucket,sum,count}` | Token usage |
| `gen_ai.client.operation.duration` | Histogram | `s` | same as above, plus `error.type` on failures | `gen_ai_client_operation_duration_seconds_*` | LLM latency **and** error rate |
| `gen_ai.client.operation.time_to_first_chunk` | Histogram | `s` | provider, model, operation | `gen_ai_client_operation_time_to_first_chunk_seconds_*` | Time to first token (streaming only) |
| `gen_ai.workflow.duration` | Histogram | `s` | `gen_ai.agent.name`, `error.type` on failures | `gen_ai_workflow_duration_seconds_*` | End-to-end agent latency |
| `gen_ai.execute_tool.duration` | Histogram | `s` | `gen_ai.tool.name`, `error.type` on failures | `gen_ai_execute_tool_duration_seconds_*` | Tool latency and failures |
| `llm.cost.usd` *(custom)* | Counter | `1` | provider, model | `llm_cost_usd_total` | Estimated spend |

> **Exact Prometheus names depend on your exporter and translation settings.** Dots become underscores, a unit of `s` becomes a `_seconds` suffix, and counters get `_total`. Always confirm the real names in Grafana's *Metrics browser* before copying queries.

**How error rate works:** there is no separate error counter. Failed calls record `error.type` on the duration histogram, so `_count{error_type!=""} / _count` is your error rate.

### Traces

```
invoke_agent support-agent                 (INTERNAL, whole agent run)
├── chat <model>                           (CLIENT, one LLM call)
├── execute_tool search_orders             (INTERNAL, one tool call)
└── chat <model>                           (CLIENT, follow-up LLM call)
```

| Span | Key attributes |
|---|---|
| `invoke_agent {agent}` | `gen_ai.operation.name=invoke_agent`, `gen_ai.agent.name`, `error.type` |
| `chat {model}` | `gen_ai.operation.name`, `gen_ai.provider.name`, `gen_ai.request.model`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `gen_ai.usage.cache_read.input_tokens`, `gen_ai.usage.cache_creation.input_tokens`, `gen_ai.response.time_to_first_chunk`, `llm.cost.usd`, `error.type` |
| `execute_tool {tool}` | `gen_ai.operation.name=execute_tool`, `gen_ai.tool.name`, `error.type` |

### Logs

Standard Python `logging` records are exported over OTLP. Any record emitted while a span is active automatically carries that span's `trace_id` and `span_id`, which is what enables trace-to-logs navigation in Grafana.

---

## 3. Repository layout

```
.
├── README.md
├── requirements.txt
├── docker-compose.yml                         # local Collector + Prometheus + Tempo + Loki + Grafana
├── collector/
│   └── otel-collector.yaml
├── prometheus/
│   ├── prometheus.yml
│   └── alerts.yml
├── tempo/
│   └── tempo.yaml
├── grafana/
│   └── provisioning/
│       └── datasources/
│           └── datasources.yml
├── genai_obs/                                 # <- the part you copy into your app
│   ├── __init__.py
│   ├── telemetry.py                           # Step 2
│   ├── instruments.py                         # Step 3
│   ├── pricing.py                             # Step 4
│   ├── core.py                                # Steps 5 and 7
│   └── adapters.py                            # Step 6
└── examples/
    └── demo.py                                # Step 14, fake LLM, no API keys needed
```

Everything under `genai_obs/` is application code you vendor into your project. Everything else is infrastructure you can replace with your own stack.

---

## 4. Quick start (5 minutes, no API keys)

```bash
# 1. Python environment
python -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 2. Start the observability stack
docker compose up -d

# 3. Generate realistic fake traffic (latency, tokens, errors)
PYTHONPATH=. OTEL_SERVICE_NAME=demo-agent python examples/demo.py

# 4. Explore
#    Grafana     http://localhost:3000   (anonymous admin, local dev only)
#    Prometheus  http://localhost:9090
```

In Grafana:
- **Explore → Prometheus**: try `sum(rate(gen_ai_client_token_usage_sum[1m]))`
- **Explore → Tempo**: *Search* by service name `demo-agent`, open a trace, and use *Logs for this span*
- **Explore → Loki**: `{service_name="demo-agent"}`

---

## 5. Step-by-step implementation guide

### Step 1: Install dependencies

`requirements.txt`:

```text
opentelemetry-api
opentelemetry-sdk
opentelemetry-exporter-otlp-proto-grpc
```

Add your LLM SDK (`openai`, `anthropic`, etc.) separately. **Pin exact versions** in your real project: the GenAI conventions are still evolving (see [Spec status](#10-spec-status-and-compatibility)).

---

### Step 2: Bootstrap OpenTelemetry (traces, metrics, logs)

`genai_obs/telemetry.py` creates the three providers, attaches OTLP exporters, and shares one `Resource` (the identity of your service) across all signals.

Things worth understanding in this file:

- **Histogram buckets (`View`s).** The SDK's default buckets are tuned for millisecond web latencies, not 30-second LLM calls or 100k-token prompts. Without custom buckets your p95 will be meaningless.
- **Export interval (15 s)** matches the Prometheus scrape interval, so there's no staleness mismatch.
- **Cumulative temporality** (the Python SDK default) is what the Collector's Prometheus exporter requires.
- **`shutdown_telemetry()`** flushes buffered data. Call it on exit for short-lived scripts and jobs; otherwise the last few seconds of telemetry are lost.

```python
# genai_obs/telemetry.py
from __future__ import annotations

import logging
import os

from opentelemetry import metrics, trace
from opentelemetry.exporter.otlp.proto.grpc._log_exporter import OTLPLogExporter
from opentelemetry.exporter.otlp.proto.grpc.metric_exporter import OTLPMetricExporter
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import PeriodicExportingMetricReader
from opentelemetry.sdk.metrics.view import ExplicitBucketHistogramAggregation, View
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor

from .instruments import VIEW_BUCKETS

_tracer_provider: TracerProvider | None = None
_meter_provider: MeterProvider | None = None
_logger_provider: LoggerProvider | None = None


def setup_telemetry(
    service_name: str | None = None,
    service_version: str | None = None,
    environment: str | None = None,
    endpoint: str | None = None,
    metric_export_interval_ms: int = 15_000,
) -> None:
    """Initialise OpenTelemetry once, at process start, before any LLM calls."""
    global _tracer_provider, _meter_provider, _logger_provider
    if _tracer_provider is not None:  # idempotent
        return

    endpoint = endpoint or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4317")
    insecure = endpoint.startswith("http://")

    # OTEL_SERVICE_NAME / OTEL_RESOURCE_ATTRIBUTES env vars are picked up automatically
    # by Resource.create(); only pass explicit values when the caller provided them.
    attrs: dict[str, str] = {}
    if service_name:
        attrs["service.name"] = service_name
    if service_version:
        attrs["service.version"] = service_version
    if environment:
        attrs["deployment.environment.name"] = environment
    resource = Resource.create(attrs)

    # ---- Traces ----
    _tracer_provider = TracerProvider(resource=resource)
    _tracer_provider.add_span_processor(
        BatchSpanProcessor(OTLPSpanExporter(endpoint=endpoint, insecure=insecure))
    )
    trace.set_tracer_provider(_tracer_provider)

    # ---- Metrics (with LLM-appropriate histogram buckets) ----
    views = [
        View(instrument_name=name, aggregation=ExplicitBucketHistogramAggregation(buckets))
        for name, buckets in VIEW_BUCKETS.items()
    ]
    reader = PeriodicExportingMetricReader(
        OTLPMetricExporter(endpoint=endpoint, insecure=insecure),
        export_interval_millis=metric_export_interval_ms,
    )
    _meter_provider = MeterProvider(resource=resource, metric_readers=[reader], views=views)
    metrics.set_meter_provider(_meter_provider)

    # ---- Logs (bridge stdlib logging -> OTLP) ----
    _logger_provider = LoggerProvider(resource=resource)
    _logger_provider.add_log_record_processor(
        BatchLogRecordProcessor(OTLPLogExporter(endpoint=endpoint, insecure=insecure))
    )
    root = logging.getLogger()
    root.addHandler(LoggingHandler(level=logging.INFO, logger_provider=_logger_provider))
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)


def shutdown_telemetry() -> None:
    """Flush and stop all exporters. Call on process exit."""
    for provider in (_tracer_provider, _meter_provider, _logger_provider):
        if provider is not None:
            provider.shutdown()
```

> The logs SDK lives under the `_logs` module path, which signals it has historically been treated as experimental. If an import fails after an upgrade, check your installed SDK version's docs for the current path.

---

### Step 3: Define the metric instruments

`genai_obs/instruments.py` is the **single source of truth for metric names and buckets**. Because the GenAI spec is still evolving, keeping names in one file means a rename is a one-line change.

```python
# genai_obs/instruments.py
from opentelemetry import metrics

# ---- Metric names (OTel GenAI semantic conventions, except cost) ----
TOKEN_USAGE = "gen_ai.client.token.usage"
OP_DURATION = "gen_ai.client.operation.duration"
TIME_TO_FIRST_CHUNK = "gen_ai.client.operation.time_to_first_chunk"
WORKFLOW_DURATION = "gen_ai.workflow.duration"
TOOL_DURATION = "gen_ai.execute_tool.duration"
COST_USD = "llm.cost.usd"  # custom: no semconv equivalent

# ---- Histogram buckets, tuned for LLM workloads ----
VIEW_BUCKETS: dict[str, list[float]] = {
    OP_DURATION: [0.25, 0.5, 1, 2, 4, 8, 16, 32, 64, 128],
    TIME_TO_FIRST_CHUNK: [0.05, 0.1, 0.25, 0.5, 1, 2, 4, 8],
    TOKEN_USAGE: [1, 4, 16, 64, 256, 1024, 4096, 16384, 65536, 262144],
    WORKFLOW_DURATION: [0.5, 1, 2, 5, 10, 20, 40, 80, 160, 320],
    TOOL_DURATION: [0.01, 0.05, 0.1, 0.25, 0.5, 1, 2, 5, 10, 30],
}

_meter = metrics.get_meter("genai_obs")

token_usage = _meter.create_histogram(
    TOKEN_USAGE, unit="{token}", description="Input and output tokens used per LLM call"
)
op_duration = _meter.create_histogram(
    OP_DURATION, unit="s", description="LLM call duration (error.type set on failure)"
)
time_to_first_chunk = _meter.create_histogram(
    TIME_TO_FIRST_CHUNK, unit="s", description="Time to first streamed chunk"
)
workflow_duration = _meter.create_histogram(
    WORKFLOW_DURATION, unit="s", description="End-to-end agent run duration"
)
tool_duration = _meter.create_histogram(
    TOOL_DURATION, unit="s", description="Tool execution duration"
)
llm_cost = _meter.create_counter(
    COST_USD, unit="1", description="Estimated LLM spend in USD"
)
```

---

### Step 4: Add a pricing table for cost tracking

OpenTelemetry has no standard cost metric, and providers don't return cost in API responses, so you **compute it** from token counts and a price table you maintain.

Three conventions make this reliable:

1. **`input_tokens` always means *total* input tokens, including cached ones.** Adapters normalize provider differences (see Step 6).
2. **Cache reads and writes are priced separately** (`cache_read` / `cache_write`), since they usually cost a different rate than regular input.
3. **Lookups use the longest matching model prefix**, so dated model IDs like `my-model-2026-01-01` still resolve to `my-model`.

```python
# genai_obs/pricing.py
from __future__ import annotations

import logging
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Price:
    input: float                       # USD per 1M regular input tokens
    output: float                      # USD per 1M output tokens
    cache_read: float | None = None    # USD per 1M cache-read tokens (defaults to `input`)
    cache_write: float | None = None   # USD per 1M cache-write tokens (defaults to `input`)


# !! ILLUSTRATIVE VALUES ONLY. Replace with current numbers from your provider's pricing page,
# and review them whenever prices or models change.
PRICES: dict[str, Price] = {
    "demo-model-large": Price(input=3.00, output=15.00, cache_read=0.30, cache_write=3.75),
    "demo-model-small": Price(input=0.25, output=1.25),
}

_warned: set[str] = set()


def _lookup(model: str) -> Price | None:
    matches = [k for k in PRICES if model.startswith(k)]
    return PRICES[max(matches, key=len)] if matches else None


def estimate_cost_usd(
    model: str,
    input_tokens: int,
    output_tokens: int,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
) -> float:
    price = _lookup(model)
    if price is None:
        if model not in _warned:  # warn once per model, not once per call
            _warned.add(model)
            log.warning("No price configured for model %r; cost reported as 0", model)
        return 0.0

    uncached = max(input_tokens - cache_read_tokens - cache_write_tokens, 0)
    total = (
        uncached * price.input
        + cache_read_tokens * (price.cache_read if price.cache_read is not None else price.input)
        + cache_write_tokens * (price.cache_write if price.cache_write is not None else price.input)
        + output_tokens * price.output
    )
    return total / 1_000_000
```

> Cost is an **estimate**. Reconcile it against your provider's invoice periodically, and version-control the price table so changes are reviewable.

---

### Step 5: Wrap LLM calls (tokens, cost, TTFT, errors, latency)

`LLMObservation` is a context manager that owns the lifecycle of one LLM call. It starts a `CLIENT` span and a timer on entry, and on exit it records duration, tokens, cost, and errors.

Design decisions worth knowing:

- **The LLM span is *not* made the "current" span.** It's created with `start_span` and ended manually. Attaching context inside a generator that yields across calls can cause context-detach errors (especially with async). The LLM span has no children, so nothing is lost. It still parents correctly under the active agent span.
- **Time-to-first-token is measured on the first chunk containing text**, not on the first event (which may be an empty "message start" frame).
- **Token metrics are recorded only if usage was actually reported.** Failed calls don't pollute your token histograms with zeros.
- **Client cancellations (`GeneratorExit`, `asyncio.CancelledError`) are not counted as errors**, so users closing a tab won't spike your error rate. The span is tagged `app.llm.cancelled=true` instead.
- `observed_stream` / `observed_astream` give you drop-in wrappers for streaming; use `LLMObservation` directly for non-streaming calls.

```python
# genai_obs/core.py
from __future__ import annotations

import asyncio
import time
from contextlib import contextmanager
from dataclasses import dataclass
from typing import AsyncIterable, AsyncIterator, Iterable, Iterator

from opentelemetry import trace
from opentelemetry.trace import SpanKind, Status, StatusCode

from . import instruments as m
from .pricing import estimate_cost_usd

tracer = trace.get_tracer("genai_obs")


@dataclass
class Chunk:
    """Provider-neutral streaming event. Adapters convert SDK events into this."""
    text: str = ""
    input_tokens: int | None = None        # TOTAL input tokens, including cached
    output_tokens: int | None = None
    cache_read_tokens: int | None = None   # subset of input_tokens
    cache_write_tokens: int | None = None  # subset of input_tokens


class LLMObservation:
    """Context manager that instruments exactly one LLM call."""

    def __init__(self, provider: str, model: str, operation: str = "chat"):
        self.provider, self.model, self.operation = provider, model, operation
        self._attrs = {
            "gen_ai.operation.name": operation,
            "gen_ai.provider.name": provider,
            "gen_ai.request.model": model,
        }
        self._start = 0.0
        self._first: float | None = None
        self._usage_seen = False
        self.input_tokens = self.output_tokens = 0
        self.cache_read_tokens = self.cache_write_tokens = 0
        self.span: trace.Span | None = None

    # ---- lifecycle ----
    def __enter__(self) -> "LLMObservation":
        self._start = time.perf_counter()
        self.span = tracer.start_span(
            f"{self.operation} {self.model}", kind=SpanKind.CLIENT, attributes=self._attrs
        )
        return self

    def __exit__(self, exc_type, exc, tb) -> bool:
        assert self.span is not None
        duration = time.perf_counter() - self._start
        attrs = dict(self._attrs)

        cancelled = exc_type is not None and issubclass(
            exc_type, (GeneratorExit, asyncio.CancelledError)
        )
        if cancelled:
            self.span.set_attribute("app.llm.cancelled", True)
        elif exc_type is not None:
            error_type = exc_type.__qualname__
            attrs["error.type"] = error_type
            self.span.set_attribute("error.type", error_type)
            self.span.record_exception(exc)
            self.span.set_status(Status(StatusCode.ERROR, str(exc)))

        m.op_duration.record(duration, attrs)

        if self._usage_seen:
            m.token_usage.record(self.input_tokens, {**self._attrs, "gen_ai.token.type": "input"})
            m.token_usage.record(self.output_tokens, {**self._attrs, "gen_ai.token.type": "output"})
            self.span.set_attribute("gen_ai.usage.input_tokens", self.input_tokens)
            self.span.set_attribute("gen_ai.usage.output_tokens", self.output_tokens)
            if self.cache_read_tokens:
                self.span.set_attribute("gen_ai.usage.cache_read.input_tokens", self.cache_read_tokens)
            if self.cache_write_tokens:
                self.span.set_attribute("gen_ai.usage.cache_creation.input_tokens", self.cache_write_tokens)

            cost = estimate_cost_usd(
                self.model, self.input_tokens, self.output_tokens,
                self.cache_read_tokens, self.cache_write_tokens,
            )
            m.llm_cost.add(cost, self._attrs)
            self.span.set_attribute("llm.cost.usd", cost)

        self.span.end()
        return False  # never swallow exceptions

    # ---- recording helpers ----
    def mark_first_chunk(self) -> None:
        if self._first is None:
            self._first = time.perf_counter() - self._start
            m.time_to_first_chunk.record(self._first, self._attrs)
            self.span.set_attribute("gen_ai.response.time_to_first_chunk", self._first)

    def add_usage(
        self,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        cache_read_tokens: int | None = None,
        cache_write_tokens: int | None = None,
    ) -> None:
        if input_tokens is not None:
            self.input_tokens = input_tokens
            self._usage_seen = True
        if output_tokens is not None:
            self.output_tokens = output_tokens
            self._usage_seen = True
        if cache_read_tokens is not None:
            self.cache_read_tokens = cache_read_tokens
        if cache_write_tokens is not None:
            self.cache_write_tokens = cache_write_tokens

    def add_chunk(self, chunk: Chunk) -> None:
        if chunk.text:
            self.mark_first_chunk()
        self.add_usage(
            chunk.input_tokens, chunk.output_tokens,
            chunk.cache_read_tokens, chunk.cache_write_tokens,
        )


# ---------------------------------------------------------------------------
# Streaming wrappers: yield plain text while recording telemetry
# ---------------------------------------------------------------------------
def observed_stream(
    provider: str, model: str, source: Iterable[Chunk], operation: str = "chat"
) -> Iterator[str]:
    """Wrap a sync stream of Chunks. Consume promptly: the timer starts on first iteration."""
    with LLMObservation(provider, model, operation) as obs:
        for chunk in source:
            obs.add_chunk(chunk)
            if chunk.text:
                yield chunk.text


async def observed_astream(
    provider: str, model: str, source: AsyncIterable[Chunk], operation: str = "chat"
) -> AsyncIterator[str]:
    with LLMObservation(provider, model, operation) as obs:
        async for chunk in source:
            obs.add_chunk(chunk)
            if chunk.text:
                yield chunk.text
```

**Non-streaming usage:**

```python
from genai_obs import LLMObservation

with LLMObservation("anthropic", "my-model") as obs:
    resp = client.messages.create(model="my-model", max_tokens=1024, messages=[...])
    obs.add_usage(
        input_tokens=resp.usage.input_tokens
        + (resp.usage.cache_read_input_tokens or 0)
        + (resp.usage.cache_creation_input_tokens or 0),
        output_tokens=resp.usage.output_tokens,
        cache_read_tokens=resp.usage.cache_read_input_tokens or 0,
        cache_write_tokens=resp.usage.cache_creation_input_tokens or 0,
    )
```

(Time-to-first-token is intentionally not recorded for non-streaming calls: it would just equal total latency.)

---

### Step 6: Provider adapters

Adapters convert each SDK's streaming events into `Chunk`s and, critically, **normalize token accounting** so `input_tokens` always includes cached tokens. They must be **generators** so the SDK request is issued lazily, inside the observation's timer.

```python
# genai_obs/adapters.py
from __future__ import annotations

from typing import Iterator

from .core import Chunk


def anthropic_chunks(client, **kwargs) -> Iterator[Chunk]:
    """Anthropic reports cached tokens *separately* from input_tokens, so we add them back."""
    with client.messages.stream(**kwargs) as stream:
        for text in stream.text_stream:
            yield Chunk(text=text)
        usage = stream.get_final_message().usage
        cache_read = getattr(usage, "cache_read_input_tokens", 0) or 0
        cache_write = getattr(usage, "cache_creation_input_tokens", 0) or 0
        yield Chunk(
            input_tokens=usage.input_tokens + cache_read + cache_write,
            output_tokens=usage.output_tokens,
            cache_read_tokens=cache_read,
            cache_write_tokens=cache_write,
        )


def openai_chunks(client, **kwargs) -> Iterator[Chunk]:
    """OpenAI's prompt_tokens already INCLUDES cached tokens. stream_options requests usage."""
    stream = client.chat.completions.create(
        stream=True, stream_options={"include_usage": True}, **kwargs
    )
    for event in stream:
        if event.choices and event.choices[0].delta.content:
            yield Chunk(text=event.choices[0].delta.content)
        if getattr(event, "usage", None):
            details = getattr(event.usage, "prompt_tokens_details", None)
            cached = (getattr(details, "cached_tokens", 0) or 0) if details else 0
            yield Chunk(
                input_tokens=event.usage.prompt_tokens,
                output_tokens=event.usage.completion_tokens,
                cache_read_tokens=cached,
            )
```

Usage:

```python
from genai_obs import observed_stream
from genai_obs.adapters import anthropic_chunks

for text in observed_stream(
    "anthropic", "my-model",
    anthropic_chunks(client, model="my-model", max_tokens=1024, messages=msgs),
):
    print(text, end="")
```

To support another provider (Bedrock, Vertex, Ollama, vLLM, ...), write a ~15-line adapter that yields `Chunk`s. Nothing else changes.

---

### Step 7: Instrument the agent loop and tools

Agent runs and tool calls use `start_as_current_span` so that LLM calls made inside them nest underneath as children, giving you the full tree in Tempo. They also record end-to-end and per-tool latency metrics, including error attribution.

Append to `genai_obs/core.py`:

```python
@contextmanager
def observe_agent(name: str):
    """Wrap one full agent run (all LLM calls + tools). Records end-to-end latency."""
    start = time.perf_counter()
    attrs = {"gen_ai.agent.name": name}
    error_type: str | None = None
    with tracer.start_as_current_span(
        f"invoke_agent {name}",
        attributes={"gen_ai.operation.name": "invoke_agent", **attrs},
    ) as span:
        try:
            yield span
        except Exception as e:
            error_type = type(e).__qualname__
            span.set_attribute("error.type", error_type)
            raise  # start_as_current_span records the exception and sets ERROR status
        finally:
            metric_attrs = dict(attrs)
            if error_type:
                metric_attrs["error.type"] = error_type
            m.workflow_duration.record(time.perf_counter() - start, metric_attrs)


@contextmanager
def observe_tool(name: str):
    """Wrap one tool/function execution."""
    start = time.perf_counter()
    attrs = {"gen_ai.tool.name": name}
    error_type: str | None = None
    with tracer.start_as_current_span(
        f"execute_tool {name}",
        attributes={"gen_ai.operation.name": "execute_tool", **attrs},
    ) as span:
        try:
            yield span
        except Exception as e:
            error_type = type(e).__qualname__
            span.set_attribute("error.type", error_type)
            raise
        finally:
            metric_attrs = dict(attrs)
            if error_type:
                metric_attrs["error.type"] = error_type
            m.tool_duration.record(time.perf_counter() - start, metric_attrs)
```

`genai_obs/__init__.py`:

```python
from .core import (
    Chunk,
    LLMObservation,
    observe_agent,
    observe_tool,
    observed_astream,
    observed_stream,
)
from .telemetry import setup_telemetry, shutdown_telemetry

__all__ = [
    "Chunk", "LLMObservation", "observe_agent", "observe_tool",
    "observed_astream", "observed_stream", "setup_telemetry", "shutdown_telemetry",
]
```

Usage in an agent:

```python
def handle_request(question: str) -> str:
    with observe_agent("support-agent"):
        draft = "".join(observed_stream("anthropic", MODEL, anthropic_chunks(client, ...)))
        with observe_tool("search_orders"):
            rows = search_orders(draft)
        return "".join(observed_stream("anthropic", MODEL, anthropic_chunks(client, ...)))
```

> The `gen_ai.workflow.duration` and `gen_ai.execute_tool.duration` metrics are part of the spec's *development* set. Their exact attribute names may shift, so verify against the current spec when upgrading.

---

### Step 8: Correlate logs with traces

Nothing extra to write: Step 2 already attached the OTel `LoggingHandler`. Just use normal logging **inside** an observed block:

```python
import logging
log = logging.getLogger(__name__)

with observe_agent("support-agent"):
    log.info("retrieved documents", extra={"doc_count": len(docs)})
```

That record is exported with the active `trace_id` and `span_id`, and Grafana can then jump trace → logs and logs → trace (configured in Step 12).

**Privacy default:** do **not** log or attach prompt/completion text to spans or logs by default. It is sensitive, potentially huge, and expensive to store. If you need it for debugging, add an opt-in flag (e.g. `OBS_CAPTURE_CONTENT=true`) with redaction and truncation, and keep it off in production.

---

### Step 9: Configure the OpenTelemetry Collector

`collector/otel-collector.yaml` receives OTLP from your app and fans out to each backend.

```yaml
receivers:
  otlp:
    protocols:
      grpc:
        endpoint: 0.0.0.0:4317
      http:
        endpoint: 0.0.0.0:4318

processors:
  memory_limiter:        # protect the Collector from OOM under load; keep first
    check_interval: 1s
    limit_mib: 512
  batch: {}              # batch before export; keep last

exporters:
  # Metrics: exposed on :8889 for Prometheus to scrape
  prometheus:
    endpoint: 0.0.0.0:8889
    resource_to_telemetry_conversion:
      enabled: true      # copies resource attrs (service.name, ...) onto series as labels

  # Traces -> Tempo
  otlp/tempo:
    endpoint: tempo:4317
    tls:
      insecure: true

  # Logs -> Loki's native OTLP endpoint (the exporter appends /v1/logs)
  otlphttp/loki:
    endpoint: http://loki:3100/otlp

service:
  pipelines:
    metrics:
      receivers: [otlp]
      processors: [memory_limiter, batch]
      exporters: [prometheus]
    traces:
      receivers: [otlp]
      processors: [memory_limiter, batch]
      exporters: [otlp/tempo]
    logs:
      receivers: [otlp]
      processors: [memory_limiter, batch]
      exporters: [otlphttp/loki]
```

Notes:
- `resource_to_telemetry_conversion` is convenient, but it puts **every** resource attribute on every series. In large environments, disable it and join against the `target_info` metric instead.
- To push to Prometheus (or Mimir / Grafana Cloud) instead of being scraped, swap the `prometheus` exporter for `prometheusremotewrite`. Prometheus also supports a native OTLP receiver (`--web.enable-otlp-receiver`) if you prefer to skip the Collector for metrics.

---

### Step 10: Configure Prometheus (and alert rules)

`prometheus/prometheus.yml`:

```yaml
global:
  scrape_interval: 15s
  evaluation_interval: 15s

rule_files:
  - /etc/prometheus/alerts.yml

scrape_configs:
  - job_name: otel-collector
    static_configs:
      - targets: ["otel-collector:8889"]
```

`prometheus/alerts.yml`: starter alerts for the three things that page people:

```yaml
groups:
  - name: genai
    rules:
      - alert: LLMHighErrorRate
        expr: |
          sum by (gen_ai_request_model) (rate(gen_ai_client_operation_duration_seconds_count{error_type!=""}[5m]))
          /
          sum by (gen_ai_request_model) (rate(gen_ai_client_operation_duration_seconds_count[5m]))
          > 0.05
        for: 5m
        labels: { severity: page }
        annotations:
          summary: "LLM error rate above 5% for {{ $labels.gen_ai_request_model }}"

      - alert: LLMHighTimeToFirstToken
        expr: |
          histogram_quantile(0.95,
            sum by (le, gen_ai_request_model)
              (rate(gen_ai_client_operation_time_to_first_chunk_seconds_bucket[5m])))
          > 3
        for: 10m
        labels: { severity: warn }
        annotations:
          summary: "p95 time-to-first-token above 3s for {{ $labels.gen_ai_request_model }}"

      - alert: LLMSpendSpike
        expr: sum(increase(llm_cost_usd_total[1h])) > 50
        for: 0m
        labels: { severity: warn }
        annotations:
          summary: "LLM spend over $50 in the last hour"
```

Tune thresholds to your baseline. Add Alertmanager (or Grafana alerting) to route them.

---

### Step 11: Configure Tempo and Loki

**Tempo**, `tempo/tempo.yaml` (single-binary, local storage, development only):

```yaml
server:
  http_listen_port: 3200

distributor:
  receivers:
    otlp:
      protocols:
        grpc:
          endpoint: 0.0.0.0:4317

storage:
  trace:
    backend: local
    wal:
      path: /var/tempo/wal
    local:
      path: /var/tempo/blocks
```

**Loki** needs no config file for local use: the image's default config works, and Loki 3.x accepts OTLP at `/otlp`. OTLP ingestion promotes `service.name` to the `service_name` label and stores `trace_id` / `span_id` as structured metadata.

**`docker-compose.yml`:** the whole local stack:

```yaml
# Image tags are pinned for reproducibility; bump to current stable releases.
services:
  otel-collector:
    image: otel/opentelemetry-collector-contrib:0.120.0
    command: ["--config=/etc/otelcol/config.yaml"]
    volumes:
      - ./collector/otel-collector.yaml:/etc/otelcol/config.yaml:ro
    ports:
      - "4317:4317"   # OTLP gRPC (your app sends here)
      - "4318:4318"   # OTLP HTTP
      - "8889:8889"   # Prometheus scrape endpoint
    depends_on: [tempo, loki]

  prometheus:
    image: prom/prometheus:v3.2.1
    command: ["--config.file=/etc/prometheus/prometheus.yml"]
    volumes:
      - ./prometheus/prometheus.yml:/etc/prometheus/prometheus.yml:ro
      - ./prometheus/alerts.yml:/etc/prometheus/alerts.yml:ro
    ports: ["9090:9090"]

  tempo:
    image: grafana/tempo:2.7.1
    command: ["-config.file=/etc/tempo.yaml"]
    user: "0:0"        # dev only: avoids volume permission issues
    volumes:
      - ./tempo/tempo.yaml:/etc/tempo.yaml:ro
      - tempo-data:/var/tempo
    ports: ["3200:3200"]

  loki:
    image: grafana/loki:3.4.2
    ports: ["3100:3100"]

  grafana:
    image: grafana/grafana:11.5.2
    environment:
      GF_AUTH_ANONYMOUS_ENABLED: "true"      # local dev only
      GF_AUTH_ANONYMOUS_ORG_ROLE: Admin      # local dev only
    volumes:
      - ./grafana/provisioning:/etc/grafana/provisioning:ro
    ports: ["3000:3000"]
    depends_on: [prometheus, tempo, loki]

volumes:
  tempo-data: {}
```

---

### Step 12: Provision Grafana data sources

`grafana/provisioning/datasources/datasources.yml` registers all three data sources **and wires up the cross-links** that make the setup feel integrated: trace → logs, trace → metrics, and log → trace.

```yaml
apiVersion: 1

datasources:
  - name: Prometheus
    uid: prometheus
    type: prometheus
    access: proxy
    url: http://prometheus:9090
    isDefault: true

  - name: Tempo
    uid: tempo
    type: tempo
    access: proxy
    url: http://tempo:3200
    jsonData:
      tracesToLogsV2:                      # span -> "Logs for this span"
        datasourceUid: loki
        spanStartTimeShift: "-1m"
        spanEndTimeShift: "1m"
        customQuery: true
        query: '{service_name=~".+"} | trace_id="${__span.traceId}"'
      tracesToMetrics:                     # span -> related metrics
        datasourceUid: prometheus

  - name: Loki
    uid: loki
    type: loki
    access: proxy
    url: http://loki:3100
    jsonData:
      derivedFields:                       # log line -> "Open trace"
        - name: trace_id
          matcherType: label               # trace_id is structured metadata, not in the line
          matcherRegex: trace_id
          url: '$${__value.raw}'
          datasourceUid: tempo
```

---

### Step 13: Build dashboards (PromQL reference)

Create a dashboard with a `model` variable: `label_values(gen_ai_client_operation_duration_seconds_count, gen_ai_request_model)`.

| Panel | Visualization | PromQL |
|---|---|---|
| **Token throughput** (input vs. output) | Time series (stacked) | `sum by (gen_ai_token_type) (rate(gen_ai_client_token_usage_sum{gen_ai_request_model=~"$model"}[5m]))` |
| **Avg tokens per call** | Time series | `sum by (gen_ai_token_type) (rate(gen_ai_client_token_usage_sum[5m])) / sum by (gen_ai_token_type) (rate(gen_ai_client_token_usage_count[5m]))` |
| **Spend, last 24 h** | Stat | `sum(increase(llm_cost_usd_total[24h]))` |
| **Spend per hour by model** | Bar / time series | `sum by (gen_ai_request_model) (increase(llm_cost_usd_total[1h]))` |
| **Cost per agent run** | Stat | `sum(increase(llm_cost_usd_total[1h])) / sum(increase(gen_ai_workflow_duration_seconds_count[1h]))` |
| **Time to first token p50/p95/p99** | Time series | `histogram_quantile(0.95, sum by (le, gen_ai_request_model) (rate(gen_ai_client_operation_time_to_first_chunk_seconds_bucket[5m])))` *(repeat for 0.50, 0.99)* |
| **LLM call latency p95** | Time series | `histogram_quantile(0.95, sum by (le, gen_ai_request_model) (rate(gen_ai_client_operation_duration_seconds_bucket[5m])))` |
| **End-to-end agent latency p95** | Time series | `histogram_quantile(0.95, sum by (le, gen_ai_agent_name) (rate(gen_ai_workflow_duration_seconds_bucket[5m])))` |
| **LLM error rate** | Time series / gauge | `sum(rate(gen_ai_client_operation_duration_seconds_count{error_type!=""}[5m])) / sum(rate(gen_ai_client_operation_duration_seconds_count[5m]))` |
| **Errors by type** | Time series | `sum by (error_type) (rate(gen_ai_client_operation_duration_seconds_count{error_type!=""}[5m]))` |
| **Tool latency p95** | Time series | `histogram_quantile(0.95, sum by (le, gen_ai_tool_name) (rate(gen_ai_execute_tool_duration_seconds_bucket[5m])))` |
| **Requests per second** | Time series | `sum by (gen_ai_request_model) (rate(gen_ai_client_operation_duration_seconds_count[1m]))` |

Add a **Logs panel** (Loki: `{service_name="$service"} |= ""`) and a **Traces panel** (Tempo) at the bottom for drill-down from any spike.

Once the dashboard looks right, export it as JSON, commit it under `grafana/dashboards/`, and provision it with a dashboard provider so it's version-controlled.

---

### Step 14: Run the demo to verify the pipeline

`examples/demo.py` simulates an agent with realistic latency, token counts, tool calls, and ~8% failures, so you can see every panel populate without spending a cent.

```python
# examples/demo.py
import logging
import random
import time

from genai_obs import (
    Chunk, observe_agent, observe_tool, observed_stream, setup_telemetry, shutdown_telemetry,
)

MODEL = "demo-model-large"
log = logging.getLogger("demo")


def fake_provider_stream():
    """Stand-in for a real SDK stream. Must be a generator, like the real adapters."""
    if random.random() < 0.08:
        raise TimeoutError("simulated upstream timeout")
    time.sleep(random.uniform(0.2, 1.2))                      # queueing + prefill -> TTFT
    for word in "Here is a simulated streamed answer from the model.".split():
        time.sleep(random.uniform(0.01, 0.05))                # per-token decode time
        yield Chunk(text=word + " ")
    yield Chunk(
        input_tokens=random.randint(200, 3000),
        output_tokens=random.randint(50, 600),
        cache_read_tokens=random.choice([0, 0, 150]),
    )


def handle_request(i: int) -> None:
    with observe_agent("demo-agent"):
        log.info("agent run started", extra={"request_id": i})
        plan = "".join(observed_stream("demo", MODEL, fake_provider_stream()))
        with observe_tool("search"):
            time.sleep(random.uniform(0.05, 0.4))
            if random.random() < 0.03:
                raise RuntimeError("simulated tool failure")
        answer = "".join(observed_stream("demo", MODEL, fake_provider_stream()))
        log.info("agent run finished", extra={"chars": len(plan + answer)})


if __name__ == "__main__":
    setup_telemetry(service_name="demo-agent", environment="local")
    try:
        for i in range(300):
            try:
                handle_request(i)
            except Exception:
                log.exception("agent run failed")
            time.sleep(random.uniform(0.1, 0.5))
    finally:
        shutdown_telemetry()
```

**Verification checklist**

- [ ] `docker compose ps`: all five containers are up
- [ ] `http://localhost:8889/metrics` lists `gen_ai_client_*` series (Collector is receiving metrics)
- [ ] `http://localhost:9090/targets`: `otel-collector` is **UP**
- [ ] Grafana → Explore → Tempo shows `demo-agent` traces with `invoke_agent → chat → execute_tool → chat` structure
- [ ] Clicking a span shows **Logs for this span**
- [ ] Error-rate panel is non-zero (the demo injects failures)

---

## 6. Integrating into your existing application

**Checklist**

1. Copy `genai_obs/` into your codebase (or publish it as an internal package).
2. Call `setup_telemetry()` **once** at process start (e.g., FastAPI lifespan startup, worker boot, `main()`), and `shutdown_telemetry()` on exit.
3. Replace each raw LLM call with `observed_stream(...)` (streaming) or `with LLMObservation(...)` (non-streaming).
4. Wrap each agent entry point (request handler, queue consumer, scheduled job) in `observe_agent("<name>")`.
5. Wrap each tool/function call in `observe_tool("<name>")`.
6. Fill in `pricing.py` for every model you use.
7. Point `OTEL_EXPORTER_OTLP_ENDPOINT` at your Collector.
8. Import dashboards and alert rules.

**FastAPI example (streaming endpoint)**

```python
from contextlib import asynccontextmanager
from fastapi import FastAPI
from fastapi.responses import StreamingResponse
from genai_obs import observe_agent, observed_astream, setup_telemetry, shutdown_telemetry

@asynccontextmanager
async def lifespan(app: FastAPI):
    setup_telemetry(service_name="my-agent-api", environment="prod")
    yield
    shutdown_telemetry()

app = FastAPI(lifespan=lifespan)

@app.post("/chat")
async def chat(req: ChatRequest):
    async def gen():
        with observe_agent("chat-agent"):
            async for text in observed_astream("my-provider", MODEL, my_async_adapter(req)):
                yield text
    return StreamingResponse(gen(), media_type="text/plain")
```

**Already using an instrumentation library?** OpenAI-specific OpenTelemetry instrumentation packages and third-party libraries (e.g., OpenLLMetry, OpenInference) can emit some GenAI spans and metrics automatically, which is a good alternative for framework-heavy apps (LangChain, LlamaIndex, etc.). If you combine them with this template, **don't record the same call twice**: either let the auto-instrumentor own LLM-call telemetry and keep this template only for agent/tool spans and cost, or disable the auto-instrumentor for that client.

**Adding more dimensions safely.** Want per-customer cost? Put `customer_id` on **spans and logs**, not metrics (see [cardinality](#8-production-hardening)). If you truly need per-tenant metrics, limit it to a small, bounded set such as plan tier.

---

## 7. Configuration reference

The SDK honors standard OpenTelemetry environment variables, so you can configure deployments without code changes.

| Variable | Purpose | Example |
|---|---|---|
| `OTEL_SERVICE_NAME` | Service identity on all signals | `support-agent` |
| `OTEL_RESOURCE_ATTRIBUTES` | Extra resource attributes | `service.version=1.4.2,deployment.environment.name=prod` |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | Where the Collector listens | `http://otel-collector:4317` |
| `OTEL_TRACES_SAMPLER` | Trace sampling strategy | `parentbased_traceidratio` |
| `OTEL_TRACES_SAMPLER_ARG` | Sampling ratio | `0.1` |

Template-specific settings live in `pricing.py` (prices) and `instruments.py` (bucket boundaries).

---

## 8. Production hardening

- **Cardinality.** Every unique label combination is a new time series. Keep metric labels bounded: provider, model, agent, tool, error type, token type. **Never** put user IDs, session IDs, request IDs, or prompt text on metrics. Put them on spans/logs.
- **Model label hygiene.** The template labels with the *requested* model. Provider-returned model IDs often carry date suffixes that fragment series across deployments.
- **Sampling traces, not metrics.** Set `OTEL_TRACES_SAMPLER=parentbased_traceidratio` with a ratio (e.g. `0.1`), and consider tail-based sampling in the Collector to always keep error and slow traces. Because metrics are computed in-process from every call, dashboards stay accurate under sampling.
- **Content capture.** Prompts and completions can contain PII and secrets. Keep capture off by default, redact and truncate when on, and restrict who can query it. Consider scrubbing in the Collector as defense in depth.
- **Security.** Don't expose Collector ports publicly. Use TLS and auth on OTLP endpoints (for managed backends, add headers via the exporter's `headers:` setting). Disable Grafana anonymous admin.
- **Retention and storage.** Replace Tempo's local storage with object storage (S3/GCS), set trace and log retention deliberately, and run Prometheus with remote storage (Mimir, Thanos, Grafana Cloud) if you need long-term history.
- **Collector reliability.** Run more than one Collector replica behind a load balancer; keep `memory_limiter` first and `batch` last in every pipeline.
- **Cost accuracy.** Version-control price changes, alert on `No price configured` warnings, and reconcile against invoices monthly.
- **Overhead.** Instrumentation cost is small relative to LLM latency, and exporters are batched and asynchronous. Don't create new metric instruments per request. Define them once at import time, as in `instruments.py`.

---

## 9. Troubleshooting

| Symptom | Likely cause | Fix |
|---|---|---|
| No metrics in Prometheus | Collector not receiving, or Prometheus not scraping | Check `localhost:8889/metrics` first, then Prometheus → *Status → Targets* |
| Metrics appear but traces/logs don't | Wrong Tempo/Loki exporter endpoint | `docker compose logs otel-collector` shows export errors |
| Series names don't match the queries here | Unit/suffix translation differs | Use Grafana's *Metrics browser* and adjust the names |
| Last few seconds of data missing in scripts | No flush on exit | Call `shutdown_telemetry()` in a `finally` block |
| TTFT metric is empty | Calls aren't streaming, or the stream yields no text chunks | TTFT is recorded only for streaming calls, on the first non-empty text chunk |
| Token/cost metrics are all zero | Provider didn't report usage | OpenAI streaming needs `stream_options={"include_usage": True}` (included in the adapter) |
| `No price configured` warning | Model missing from `PRICES` | Add it; prefix matching covers dated variants |
| Duplicate token counts | Auto-instrumentor plus manual wrapper both active | Use only one for LLM-call telemetry |
| Percentiles look clumped or wrong | Default histogram buckets in use | Confirm the `View`s are registered (Step 2) and the instrument names match |
| Logs lack `trace_id` | Log emitted outside an active span | Log inside `observe_agent` / `observe_tool` blocks |
| `Failed to detach context` errors | Span made current inside a generator/async boundary | Use the template's pattern (`start_span` for LLM calls; current spans only around agent/tool blocks) |
| Grafana "Logs for this span" returns nothing | Loki label or time-range mismatch | Check the `query` in the Tempo data source and widen `spanStartTimeShift` / `spanEndTimeShift` |
| Alert never fires | No traffic yields `NaN` in a ratio | Expected when there is no traffic; test with the demo |

---

## 10. Spec status and compatibility

- The OpenTelemetry **GenAI semantic conventions are in "Development" status**, so metric and attribute names can change between releases (for example, the client-side TTFT metric is `gen_ai.client.operation.time_to_first_chunk`, distinct from the server-side `gen_ai.server.time_to_first_token`).
- Mitigations built into this template: names are centralized in `instruments.py`, the package has one small surface area, and dashboards/alerts are provisioned from files, so a rename is a single, reviewable change.
- Pin OpenTelemetry package versions, read release notes before upgrading, and check [the GenAI semantic conventions](https://opentelemetry.io/docs/specs/semconv/gen-ai/) when you do.
- Custom metrics (`llm.cost.usd`) are intentionally **outside** the `gen_ai.*` namespace so they can never collide with a future standard name.

---

## License

MIT, or whatever your organization prefers. Replace this section before publishing.
