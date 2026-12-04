import json
import logging
import os
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from uuid import uuid4

from flask import Flask, g, request
from opentelemetry import context, trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from psycopg import Error
from psycopg_pool import PoolTimeout

from .wallet import WalletError


def configure_observability(app: Flask):
    provider = TracerProvider(resource=Resource.create({"service.name": "wallet-api"}))
    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT") or os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    app.extensions["wallet_tracer_provider"] = provider
    tracer = provider.get_tracer("wallet-api")

    access_log = logging.Logger("wallet.access", logging.INFO)
    access_log.addHandler(logging.StreamHandler(sys.stdout))
    path = os.environ.get("WALLET_LOG_FILE")
    if path:
        access_log.addHandler(RotatingFileHandler(path, maxBytes=10_000_000, backupCount=3, encoding="utf-8"))
    app.extensions["wallet_access_logger"] = access_log

    @app.before_request
    def start_request():
        g.request_id = uuid4().hex
        g.request_started = time.perf_counter()
        g.route_name = request.url_rule.rule if request.url_rule else "unmatched"
        g.wallet_span = tracer.start_span(
            f"{request.method} {g.route_name}", kind=trace.SpanKind.SERVER,
            attributes={"http.request.method": request.method, "http.route": g.route_name},
        )
        g.wallet_context = context.attach(trace.set_span_in_context(g.wallet_span))

    @app.after_request
    def finish_request(response):
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        g.response_status = response.status_code
        if hasattr(g, "request_id"):
            response.headers["X-Request-ID"] = g.request_id
            response.headers["X-Trace-ID"] = format(g.wallet_span.get_span_context().trace_id, "032x")
        return response

    @app.teardown_request
    def record_request(error):
        span = g.pop("wallet_span", None)
        if span is None:
            return
        status = getattr(g, "response_status", 500)
        event = {
            "@timestamp": datetime.now(timezone.utc).isoformat(),
            "event": "wallet_request", "request_id": g.request_id,
            "trace_id": format(span.get_span_context().trace_id, "032x"),
            "method": request.method, "route": g.route_name, "status": status,
            "duration_ms": round((time.perf_counter() - g.request_started) * 1000, 2),
        }
        transaction_id = getattr(g, "wallet_transaction_id", None)
        if transaction_id is not None:
            event["transaction_id"] = transaction_id
            span.set_attribute("wallet.transaction.id", transaction_id)
        error_code = getattr(g, "wallet_error_code", None)
        if error_code is not None:
            event["error_code"] = error_code
        span.set_attribute("wallet.request.id", g.request_id)
        span.set_attribute("http.response.status_code", status)
        if error is not None or status >= 500:
            span.set_status(trace.StatusCode.ERROR)
        try:
            access_log.info(json.dumps(event, separators=(",", ":")))
        finally:
            context.detach(g.wallet_context)
            span.end()

    return tracer


@contextmanager
def operation_span(tracer, name, *, kind=trace.SpanKind.INTERNAL, attributes=None):
    with tracer.start_as_current_span(
        name, kind=kind, attributes=attributes,
        record_exception=False, set_status_on_exception=False,
    ) as span:
        try:
            yield span
        except (Error, PoolTimeout, WalletError) as error:
            if not isinstance(error, WalletError) or error.status >= 500:
                span.set_attribute("error.type", error.code if isinstance(error, WalletError) else type(error).__name__)
                span.set_status(trace.StatusCode.ERROR)
            raise


def database_span(tracer, name):
    return operation_span(tracer, name, kind=trace.SpanKind.CLIENT, attributes={"db.system.name": "postgresql"})
