# Tracing integration guide

## Context across service boundaries

A trace ID identifies an operation distributed across boundaries; a span ID identifies one execution within the trace. A received wire span ID becomes the parent of the locally started span.

```mermaid
sequenceDiagram
    participant Client
    participant Host
    participant Plugin
    Client->>Host: traceparent (upstream span)
    Note over Host: Parse header and start child context
    Host->>Plugin: traceparent (host span)
    Note over Plugin: Parse header and start child context
    Plugin-->>Host: result
    Host-->>Client: correlated response
```

[TraceContext](../src/lib.rs) represents the common trace, local span, optional immediate parent and sampling flag. `TraceContext::from_headers` accepts an iterator of raw header values, allowing it to reject duplicates. `TraceContext::start` creates a new local span; pass a parsed upstream context or `None` for a new trace. `Display` produces the normalized version-00 W3C header value.

Example async function for a service boundary:

```rust
use svod_tracing::{TraceContext, current, parse_request_id, result_outcome, with_request_id};

async fn handle(
    trace_headers: &[&[u8]],
    request_headers: &[&[u8]],
) -> Result<String, &'static str> {
    let upstream = TraceContext::from_headers(trace_headers.iter().copied());
    let context = TraceContext::start(upstream);
    let request = parse_request_id(request_headers.iter().copied());

    with_request_id(request, context.run("example.handle", async {
        // Attach this string as the outgoing traceparent for a downstream call.
        let outgoing = current().ok_or("missing trace context")?.to_string();
        Ok(outgoing)
    }, result_outcome)).await
}
```

This function illustrates parsing, scoping and outgoing propagation. A production HTTP or gRPC adapter obtains all header values from the actual request and attaches the downstream context to the appropriate transport metadata. `svod-tracing` itself does not send requests or configure transport.

## API summary

| API | Use |
| --- | --- |
| `TRACEPARENT`, `REQUEST_ID` | Standard header names used by SVOD |
| `TraceContext::from_headers` | Parse one incoming trace context, returning `None` for absent or invalid input |
| `TraceContext::start` | Create root or child context |
| `TraceContext::run` | Scope context and instrument an async operation |
| `current()` | Retrieve the context in the executing async scope, or `None` |
| `parse_request_id` | Parse a single non-nil UUID from 32- or 36-character input |
| `with_request_id`, `request_id()` | Scope and retrieve optional request ID |
| `result_outcome` | Map a `Result` to the fixed outcome labels `ok` or `error` |

Task-local state belongs to the scoped future. Explicitly propagate identifiers into independently spawned tasks, jobs or other processes; do not expect an ordinary `tokio::spawn` to inherit them. Preserve the request ID where appropriate and create a child trace when crossing execution boundaries.

## Validation and logging

- Trace parsing rejects duplicates, invalid or zero trace/span IDs, uppercase hex in the W3C core fields and unsupported version FF. Version 00 must have an exact core length; future-version extensions are only accepted according to the parser's checks.
- New traces start with flags zero. A child preserves its parent's sampled bit; other incoming flag bits are masked. The formatted header is version 00.
- Request IDs are independently validated. Missing, invalid, nil or duplicate request-ID values yield `None`; callers decide whether to assign a fresh UUID.
- `run` makes the context available even if the tracing span is disabled. When enabled it records a structured `svod.trace` span with operation, trace/span IDs, immediate parent (if present) and scoped request ID (if present), plus timing and outcome. Dropping active instrumented work before completion records a cancelled outcome.
- The embedding application must install and configure a `tracing` subscriber to consume logs. This crate does not export OpenTelemetry data, implement distributed sampling or store spans.

Always use constant, low-cardinality labels for operations and outcomes. Never include request bodies, secrets, arbitrary error text, personal data or raw tokens in trace fields. Treat external identifiers as untrusted correlation metadata, not proof of identity or authorization.

## SVOD integrations and tests

The [SVOD host](https://github.com/svod-platform/svod-host) uses this vocabulary for HTTP boundaries through kernel telemetry; dynamic plugin transports use the shared context independently of the HTTP layer. Choose propagation adapters appropriate to your own transport.

```sh
cargo fmt --all -- --check
cargo clippy --all-targets --all-features -- -D warnings
cargo test
cargo doc --no-deps
```

The [tests](../src/lib.rs) verify invalid and duplicate header handling, child/parent correlation and serialization round trips. For integration tests in a service, also check incoming and outgoing IDs across a real boundary, cancellation logging and that no trace state leaks between independent requests.
