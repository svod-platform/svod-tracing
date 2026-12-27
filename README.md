# SVOD Tracing

Shared W3C trace context and request correlation for [SVOD](https://github.com/svod-platform) services and plugin processes. Integrates distributed correlation with Rust's `tracing` instrumentation without introducing a telemetry transport or subscriber.

## Features

- Parse and validate incoming `traceparent` and `x-request-id` values.
- Create root or child spans with a common trace ID and immediate parent correlation.
- Scope the current trace and request ID to an asynchronous operation.
- Emit structured operation timing and outcomes through an existing `tracing` subscriber.

The crate is a library, not a standalone observability service or exporter.

## Getting started

```sh
git clone https://github.com/svod-platform/svod-tracing.git
cd svod-tracing
cargo test
```

Use a current stable Rust toolchain supporting edition 2024. This crate has no sibling Cargo dependencies, external daemon or database requirements. SVOD consumers such as [svod-kernel](https://github.com/svod-platform/svod-kernel) expect the checkout as a sibling directory.

```toml
[dependencies]
svod-tracing = { version = "0.1", path = "../svod-tracing" }
```

Pin the source revision alongside the kernel and any SDKs using this crate.

## Documentation

- [Integration guide](docs/guide.md): async tracing, header propagation, validation and privacy.
- [API source and tests](src/lib.rs); generate Rustdoc with `cargo doc --no-deps --open`.

See the [SVOD workspace setup and dependency map](https://github.com/svod-platform/.github/blob/main/docs/workspace.md) for the full source checkout.

## License

Licensed under the [Apache License 2.0](LICENSE). See [NOTICE](NOTICE) for attribution.

Applications built on SVOD may optionally include the attribution **Powered by SVOD**.
