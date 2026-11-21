"""Trazas del agente con OpenTelemetry hacia Grafana (Tempo).

`setup_telemetry()` activa `LangChainInstrumentor`, que se engancha a los callbacks de
LangChain/LangGraph: cada nodo, llamada al LLM y herramienta genera un span con su entrada,
salida, duración y tokens, sin modificar los nodos.

Además se emite un span `turno_agente` por mensaje del usuario con las métricas agregadas
(latencia, tokens, costo, error, bloqueo), que es lo que consulta el dashboard de Grafana.

Si `OTEL_EXPORTER_OTLP_ENDPOINT` no está definido, no se envía nada y el agente funciona igual
(la observabilidad local en SQLite sigue activa).

Privacidad: los mensajes llegan a la traza ya enmascarados por el guardrail de PII, y el
user_id se seudonimiza con un hash antes de exportarse.
"""

import hashlib
import os

from opentelemetry import trace
from opentelemetry.trace import Status, StatusCode

from agent_app import config

_configured = False


def setup_telemetry() -> bool:
    """Configura el exportador OTLP. Devuelve True si la telemetría quedó activa."""
    global _configured
    if _configured:
        return True
    if not os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return False

    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor
    from openinference.instrumentation.langchain import LangChainInstrumentor

    provider = TracerProvider(resource=Resource.create({"service.name": config.SERVICE_NAME}))
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    LangChainInstrumentor().instrument(tracer_provider=provider)
    _configured = True
    return True


def seudonimizar(valor: str) -> str:
    """Hash corto e irreversible para no exportar identificadores de usuario en claro."""
    return hashlib.sha256(valor.encode("utf-8")).hexdigest()[:12]


def record_turno(metricas: dict) -> None:
    """Span con las métricas agregadas de un turno (uno por mensaje del usuario)."""
    if not _configured:
        return
    tracer = trace.get_tracer(f"{config.SERVICE_NAME}.turnos")
    with tracer.start_as_current_span("turno_agente") as span:
        span.set_attribute("session.id", metricas["thread_id"])
        span.set_attribute("user.id", seudonimizar(metricas["user_id"]))
        span.set_attribute("input.value", metricas["entrada"])
        span.set_attribute("output.value", metricas["salida"][:2000])
        span.set_attribute("llm.model", config.LLM_MODEL)
        span.set_attribute("canal", metricas["canal"])
        span.set_attribute("latency_ms", metricas["latencia_ms"])
        span.set_attribute("cost.prompt_tokens", metricas["prompt_tokens"])
        span.set_attribute("cost.completion_tokens", metricas["completion_tokens"])
        span.set_attribute("cost.total_tokens", metricas["prompt_tokens"] + metricas["completion_tokens"])
        span.set_attribute("cost.usd", metricas["costo_usd"])
        span.set_attribute("agent.llm_calls", metricas["n_llamadas_llm"])
        span.set_attribute("agent.steps", metricas["n_pasos"])
        span.set_attribute("agent.tools", ",".join(metricas["herramientas"]))
        span.set_attribute("request.failed", 1 if metricas["error"] else 0)
        span.set_attribute("request.blocked", 1 if metricas["bloqueado"] else 0)
        span.set_attribute("guardrail.motivo", metricas["motivo_bloqueo"] or "")
        if metricas["error"]:
            span.set_status(Status(StatusCode.ERROR, metricas["detalle_error"][:300]))


def record_error(session_id: str, node: str, error: Exception) -> None:
    """Span de error con la sesión y el nodo donde falló, para rastrearlo en Grafana."""
    if not _configured:
        return
    tracer = trace.get_tracer(f"{config.SERVICE_NAME}.errores")
    with tracer.start_as_current_span(f"error_{node}") as span:
        span.set_attribute("session.id", session_id)
        span.set_attribute("error.node", node)
        span.set_attribute("error.type", type(error).__name__)
        span.record_exception(error)
        span.set_status(Status(StatusCode.ERROR, f"{type(error).__name__}: {error}"[:300]))
