"""Error types. Every grag error carries an optional `hint`: a concrete
correction path, designed to be read by an LLM in a tool-call loop."""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import ValidationError


def _bounded_text(value: str, maximum: int = 4096) -> str:
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= maximum:
        return value
    return encoded[:maximum].decode("utf-8", errors="ignore") + " [truncated]"


class GragError(Exception):
    code = "grag_error"

    def __init__(self, message: str, *, hint: str | None = None):
        super().__init__(message)
        self.message = message
        self.hint = hint

    def __str__(self) -> str:
        if self.hint:
            return f"{self.message}\nHINT: {self.hint}"
        return self.message

    def to_dict(self) -> dict:
        return {"error": _bounded_text(self.message),
                "hint": _bounded_text(self.hint) if self.hint else self.hint, "code": self.code}


class CypherError(GragError):
    """Query parse/execution failure from the engine."""
    code = "cypher_error"


class IndexConsistencyError(GragError):
    """A persisted derived full-text index disagrees with its source rows."""
    code = "index_inconsistent"

    def __init__(self, message: str):
        super().__init__(
            message,
            hint="Stop this database's clients and preserve a verified recovery copy. "
            "Export that readable copy and import into a new database to rebuild derived indexes; "
            "verify the failed write, search and restart before adopting it. "
            "Keep the original database and WAL. grag reindex rebuilds embeddings, not FTS. "
            "See https://krokz.github.io/grag/operations/recovery/#inconsistent-full-text-index.",
        )


class StaleIndexError(GragError):
    """An index LadybugDB 0.20.x built places non-ASCII strings under the old hash."""
    code = "index_stale"

    def __init__(self, message: str):
        super().__init__(
            message,
            hint="This database's indexes were built by LadybugDB 0.20.x (LadybugDB#1092). Open it once "
            "for writes with this grag (stop read-only clients first) to rebuild its full-text indexes. "
            "A table whose STRING primary keys contain non-ASCII characters cannot be rebuilt in place: "
            "grag export, then grag import into a new --db file. Keep the original database.",
        )


class QueryInterruptedError(GragError):
    """Native execution was interrupted (including a cooperative deadline)."""
    code = "query_interrupted"

    def __init__(self):
        super().__init__(
            "Native query execution was interrupted.",
            hint="Narrow the query or batch, or configure GRAG_STATEMENT_TIMEOUT_MS on the owning server and restart it. "
            "For a mutation retry, keep the same operation_id and exact payload; an interrupt alone does not prove that nothing was saved.",
        )


class TransactionOutcomeUnknown(GragError):
    """A completion failed; the writer must be reopened before another write."""
    code = "transaction_outcome_unknown"

    def __init__(self):
        super().__init__(
            "Transaction completion could not be confirmed; further writes are refused until the database is reopened.",
            hint="Restart the owning grag server, preserving the database and sidecars. Replay the same operation_id with the exact payload to recover its receipt. "
            "Without a receipt, read the stored state before retrying; the write may already have committed.",
        )


class ResourceLimitError(GragError):
    """Admission or application work exceeded a documented finite bound."""
    code = "resource_limit"

    def __init__(self, resource: str, limit: int, *, hint: str | None = None):
        super().__init__(f"Resource limit reached: {resource} (maximum {limit}).",
                         hint=hint or "Narrow the labels, node IDs or query projection, reduce the batch, or page the requested text.")
        self.resource, self.limit = resource, limit

    def to_dict(self) -> dict:
        return {**super().to_dict(), "resource": self.resource, "limit": self.limit}


class SchemaError(GragError):
    """Unknown label/property, type mismatch, or invalid schema definition."""
    code = "schema_error"


class NotFoundError(GragError):
    """Referenced node/edge/table does not exist."""
    code = "not_found"


class ReadOnlyViolation(GragError):
    """A write keyword was used on the read-only query path."""
    code = "read_only_violation"


class ConfigurationError(GragError):
    """Missing or invalid configuration (e.g. embedder not installed)."""
    code = "configuration_error"


class ShutdownError(GragError):
    """New work was refused after shutdown began."""
    code = "shutting_down"

    def __init__(self):
        super().__init__(
            "The server is shutting down; new work is not accepted.",
            hint="Wait for shutdown to finish, then reconnect to the restarted server.",
        )


class ConflictError(GragError):
    """A mutation precondition or operation-ID payload disagrees with stored state."""

    def __init__(self, message: str, *, code: str, hint: str):
        super().__init__(message, hint=hint)
        self.code = code


class FreshnessError(GragError):
    """A require-fresh read could not verify the code index before its deadline."""
    code = "freshness_unavailable"

    def __init__(self, message: str, *, freshness: dict, hint: str):
        super().__init__(message, hint=hint)
        self.freshness = freshness

    def to_dict(self) -> dict:
        return {**super().to_dict(), "freshness": self.freshness}


def validation_error_body(exc: ValidationError | Sequence[dict]) -> dict:
    """Same bounded, value-free validation details in REST and MCP errors."""
    errors = exc.errors(include_input=False, include_url=False) if isinstance(exc, ValidationError) else exc
    details = [{"loc": [part if isinstance(part, int) else _bounded_text(str(part), 128)
                        for part in e["loc"][:16]],
                "type": e["type"], "message": _bounded_text(e["msg"], 512)} for e in errors[:5]]
    summary = "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['message']}" for e in details)
    omitted = max(0, len(errors) - len(details))
    if omitted:
        summary += f"; … ({omitted} more)"
    return {
        "code": "validation_error", "error": _bounded_text(f"Invalid arguments — {summary}"),
        "hint": "Check the tool input schema for the expected shape and field names.",
        "details": details, "omitted_errors": omitted,
    }
