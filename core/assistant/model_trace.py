"""Optional in-process correlation for model sends and business decisions.

The acceptance observer supplies opaque correlation IDs at the HTTP boundary.
No request or response contents belong in this interface.
"""

from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Literal

DecisionSource = Literal["model", "rules", "fallback", "discarded"]
_observer = ContextVar("assistant_model_observer", default=None)
_outbound = ContextVar("assistant_model_outbound", default=None)
_process_observer = None


def register_observer(callback):
    """Set the process observer used by HTTP request boundaries; None disables it."""
    global _process_observer
    _process_observer = callback


def registered_observer():
    return _process_observer


@dataclass
class Outbound:
    parent_trace: str | None
    touchpoint: str
    model_call_id: str | None = None

    def record_call(self, call_id: str) -> None:
        """Called by the HTTP guard for each physical attempt, including retries."""
        self.model_call_id = call_id

    def decision(self, source: DecisionSource, **metadata) -> None:
        decision(source, touchpoint=self.touchpoint, scope=self, **metadata)


@contextmanager
def observe(callback, *, parent_trace=None):
    """Register a synchronous observer for this context (and its child tasks)."""
    token = _observer.set((callback, parent_trace))
    try:
        yield
    finally:
        _observer.reset(token)


@contextmanager
def outbound(touchpoint):
    observer = _observer.get()
    if observer is None:
        yield None
        return
    scope = Outbound(observer[1], touchpoint)
    token = _outbound.set(scope)
    try:
        yield scope
    finally:
        _outbound.reset(token)


def current_outbound() -> Outbound | None:
    return _outbound.get()


def decision(
    source: DecisionSource,
    *,
    touchpoint: str,
    scope: Outbound | None = None,
    schema: str | None = None,
    protocol: str | None = None,
    selected_branch: str | None = None,
    fallback_reason: str | None = None,
) -> None:
    observer = _observer.get()
    if observer is None:
        return
    callback, parent_trace = observer
    event = {
        "event": "decision",
        "parent_trace": parent_trace,
        "touchpoint": touchpoint,
        "decision_source": source,
        "model_call_id": scope.model_call_id if scope else None,
        "schema": schema,
        "protocol": protocol,
        "selected_branch": selected_branch,
        "fallback_reason": fallback_reason,
    }
    # Instrumentation must never alter the business outcome.
    with suppress(Exception):
        callback(event)
