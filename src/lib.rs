//! W3C context and correlation for the existing `tracing` instrumentation.
use std::{fmt, future::Future, num::NonZeroU64, time::Instant};

use tracing::Instrument;
use uuid::Uuid;

pub const TRACEPARENT: &str = "traceparent";
pub const REQUEST_ID: &str = "x-request-id";

tokio::task_local! {
    static CONTEXT: TraceContext;
    static REQUEST: Option<Uuid>;
}

/// The wire span ID is the parent ID at the receiving boundary.
#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub struct TraceContext {
    trace_id: Uuid,
    span_id: NonZeroU64,
    parent_id: Option<NonZeroU64>,
    flags: u8,
}

impl TraceContext {
    /// A duplicate header is invalid even when both values are identical.
    pub fn from_headers<'a>(mut values: impl Iterator<Item = &'a [u8]>) -> Option<Self> {
        let first = values.next()?;
        if values.next().is_some() {
            return None;
        }
        let prefix = first.get(..55)?;
        let version = hex(&prefix[..2])?;
        if prefix[2] != b'-'
            || prefix[35] != b'-'
            || prefix[52] != b'-'
            || version == 255
            || (first.len() != 55
                && (version == 0
                    || first[55] != b'-'
                    || !first[56..]
                        .iter()
                        .all(|b| b.is_ascii_graphic() && *b != b',')))
            || !prefix[3..35].iter().copied().all(is_lower_hex)
        {
            return None;
        }
        let trace_id = Uuid::try_parse_ascii(&prefix[3..35]).ok()?;
        if trace_id.is_nil() {
            return None;
        }
        Some(Self {
            trace_id,
            span_id: NonZeroU64::new(hex(&prefix[36..52])?)?,
            parent_id: None,
            flags: hex(&prefix[53..55])? as u8 & 1,
        })
    }

    pub fn start(parent: Option<Self>) -> Self {
        let trace_id = parent.map_or_else(Uuid::new_v4, |context| context.trace_id);
        let parent_id = parent.map(|context| context.span_id);
        let span_id = loop {
            let (high, low) = Uuid::new_v4().as_u64_pair();
            // Replace UUID's fixed variant bits with random bits from the other half.
            if let Some(id) = NonZeroU64::new((low & (u64::MAX >> 2)) | (high << 62))
                && Some(id) != parent_id
            {
                break id;
            }
        };
        Self {
            trace_id,
            span_id,
            parent_id,
            flags: parent.map_or(0, |context| context.flags),
        }
    }

    /// Run one operation in the task-local context and existing structured tracing subscriber.
    /// `operation` and `outcome` must be fixed labels, never request data or error messages.
    pub async fn run<T>(
        self,
        operation: &'static str,
        work: impl Future<Output = T>,
        outcome: impl FnOnce(&T) -> &'static str,
    ) -> T {
        let span = tracing::info_span!(
            "svod.trace",
            operation,
            trace_id = %self.trace_id.simple(),
            span_id = %format_args!("{:016x}", self.span_id),
            parent_span_id = tracing::field::Empty,
            request_id = tracing::field::Empty,
        );
        if span.is_disabled() {
            return CONTEXT.scope(self, work).await;
        }
        if let Some(parent) = self.parent_id {
            span.record(
                "parent_span_id",
                tracing::field::display(format_args!("{parent:016x}")),
            );
        }
        if let Some(id) = request_id() {
            span.record("request_id", tracing::field::display(id.simple()));
        }
        CONTEXT
            .scope(
                self,
                async move {
                    let mut timing = Timing {
                        started: Instant::now(),
                        outcome: "cancelled",
                    };
                    let result = work.await;
                    timing.outcome = outcome(&result);
                    result
                }
                .instrument(span),
            )
            .await
    }
}

struct Timing {
    started: Instant,
    outcome: &'static str,
}

impl Drop for Timing {
    fn drop(&mut self) {
        tracing::info!(
            outcome = self.outcome,
            duration_ms = self.started.elapsed().as_secs_f64() * 1_000.0,
        );
    }
}

impl fmt::Display for TraceContext {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        write!(
            f,
            "00-{}-{:016x}-{:02x}",
            self.trace_id.simple(),
            self.span_id,
            self.flags
        )
    }
}

pub fn current() -> Option<TraceContext> {
    CONTEXT.try_with(|context| *context).ok()
}

pub fn request_id() -> Option<Uuid> {
    REQUEST.try_with(|id| *id).ok().flatten()
}

pub async fn with_request_id<T>(id: Option<Uuid>, work: impl Future<Output = T>) -> T {
    REQUEST.scope(id, work).await
}

pub fn parse_request_id<'a>(mut values: impl Iterator<Item = &'a [u8]>) -> Option<Uuid> {
    let first = values.next()?;
    if values.next().is_some() || !matches!(first.len(), 32 | 36) {
        return None;
    }
    Uuid::try_parse_ascii(first).ok().filter(|id| !id.is_nil())
}

pub fn result_outcome<T, E>(result: &Result<T, E>) -> &'static str {
    if result.is_ok() { "ok" } else { "error" }
}

fn is_lower_hex(byte: u8) -> bool {
    byte.is_ascii_digit() || matches!(byte, b'a'..=b'f')
}

fn hex(bytes: &[u8]) -> Option<u64> {
    bytes.iter().try_fold(0, |value, &byte| {
        Some(
            (value << 4)
                | u64::from(match byte {
                    b'0'..=b'9' => byte - b'0',
                    b'a'..=b'f' => byte - b'a' + 10,
                    _ => return None,
                }),
        )
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    const PARENT: &str = "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01";

    #[test]
    fn wire_context_rejects_bad_ids_and_duplicates() {
        for invalid in [
            "00-00000000000000000000000000000000-00f067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-0000000000000000-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00F067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-0g",
            "ff-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01-extra",
            "00-4bf92f3577b34da6a3ce929d0e0e4736-00f067aa0ba902b7-01,other",
            "short",
        ] {
            assert!(TraceContext::from_headers([invalid.as_bytes()].into_iter()).is_none());
        }
        assert!(TraceContext::from_headers([PARENT.as_bytes(); 2].into_iter()).is_none());
        assert!(
            parse_request_id([b"00000000000000000000000000000000".as_slice()].into_iter())
                .is_none()
        );
    }

    #[test]
    fn child_preserves_trace_and_records_immediate_parent() -> Result<(), &'static str> {
        let upstream =
            TraceContext::from_headers([PARENT.as_bytes()].into_iter()).ok_or("parent")?;
        let host = TraceContext::start(Some(upstream));
        let rpc = TraceContext::start(Some(host));
        assert_eq!(rpc.trace_id, upstream.trace_id);
        assert_eq!(rpc.parent_id, Some(host.span_id));
        assert_eq!(host.parent_id, Some(upstream.span_id));
        assert_ne!(rpc.span_id, host.span_id);
        assert_eq!(rpc.flags, 1);
        let wire = rpc.to_string();
        let received = TraceContext::from_headers([wire.as_bytes()].into_iter()).ok_or("wire")?;
        assert_eq!(received.span_id, rpc.span_id);
        assert!(received.parent_id.is_none());
        Ok(())
    }
}
