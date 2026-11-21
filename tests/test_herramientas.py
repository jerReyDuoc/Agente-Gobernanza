"""Pruebas de las herramientas SIN LLM ni API keys (no gastan tokens).

Trabajan sobre una base temporal recién creada con el seed, así no tocan la base real.

    python -m tests.test_herramientas
"""

import os
import sys
import tempfile

# La ruta de la BD se fija ANTES de importar el agente (config la lee al importarse).
TMP_DIR = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.path.join(TMP_DIR, "test.db")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from data.seed import crear_base_datos  # noqa: E402
from agent_app import tools as t  # noqa: E402
from agent_app.agent import recortar_historial  # noqa: E402
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage  # noqa: E402

RESULTADOS = []


def caso(nombre):
    """Decorador mínimo: ejecuta la prueba y registra si pasó o falló."""
    def wrap(fn):
        try:
            fn()
            RESULTADOS.append((nombre, True, ""))
        except AssertionError as e:
            RESULTADOS.append((nombre, False, str(e)))
        return fn
    return wrap


crear_base_datos()


# ---------------------------------------------------------------- consulta
@caso("consultar_solicitudes_arcop devuelve las solicitudes y marca la vencida")
def _():
    r = t.consultar_solicitudes_arcop.invoke({"titular_id": 2})
    assert "Supresión" in r and "VENCIDA" in r, r


@caso("consultar_solicitudes_arcop con titular inexistente lo informa")
def _():
    r = t.consultar_solicitudes_arcop.invoke({"titular_id": 99})
    assert "No existe" in r, r


@caso("estado_entorno detecta 1 vencida y 1 por vencer")
def _():
    e = t.estado_entorno()
    assert [v["id"] for v in e["vencidas"]] == [2], e
    assert [v["id"] for v in e["por_vencer"]] == [4], e
    assert len(e["tratamientos_alto_riesgo_sin_aprobar"]) == 2, e


@caso("listar_tratamientos y consultar_registros_ropa devuelven datos")
def _():
    assert "Videovigilancia" in t.listar_tratamientos.invoke({})
    assert "Marketing por email" in t.consultar_registros_ropa.invoke({})


# ---------------------------------------------------------------- escritura
@caso("registrar_solicitud_arcop rechaza titular inexistente")
def _():
    r = t.registrar_solicitud_arcop.invoke({"titular_id": 99, "tipo_derecho": "Acceso"})
    assert r.startswith("Rechazado") and "99" in r, r


@caso("registrar_solicitud_arcop rechaza un derecho inválido")
def _():
    r = t.registrar_solicitud_arcop.invoke({"titular_id": 1, "tipo_derecho": "Venganza"})
    assert r.startswith("Rechazado"), r


@caso("registrar_solicitud_arcop normaliza 'cancelacion' a Supresión e informa el plazo")
def _():
    r = t.registrar_solicitud_arcop.invoke({"titular_id": 3, "tipo_derecho": "cancelacion"})
    assert r.startswith("Éxito") and "Supresión" in r and "30 días corridos" in r, r


@caso("registrar_solicitud_arcop de Bloqueo informa plazo de 2 días hábiles")
def _():
    r = t.registrar_solicitud_arcop.invoke({"titular_id": 3, "tipo_derecho": "Bloqueo"})
    assert "2 días hábiles" in r, r


@caso("actualizar_estado_arcop valida estado y cierra la solicitud vencida")
def _():
    r = t.actualizar_estado_arcop.invoke({"solicitud_id": 2, "nuevo_estado": "Aprobada", "observaciones": "x"})
    assert r.startswith("Rechazado"), r
    r = t.actualizar_estado_arcop.invoke({"solicitud_id": 2, "nuevo_estado": "resuelta",
                                          "observaciones": "Datos suprimidos"})
    assert r.startswith("Éxito") and "Resuelta" in r, r
    r = t.actualizar_estado_arcop.invoke({"solicitud_id": 2, "nuevo_estado": "En proceso",
                                          "observaciones": "x"})
    assert "ya está cerrada" in r, r


@caso("el entorno cambia: tras resolver la #2 ya no hay vencidas")
def _():
    assert t.estado_entorno()["vencidas"] == []


@caso("generar_documento_consentimiento rechaza 'cualquier finalidad'")
def _():
    r = t.generar_documento_consentimiento.invoke({"nombre_titular": "Ana", "finalidad": "cualquier finalidad"})
    assert r.startswith("Rechazado"), r


@caso("generar_documento_consentimiento genera HTML con revocación y derechos")
def _():
    r = t.generar_documento_consentimiento.invoke({"nombre_titular": "Ana Gómez", "finalidad": "newsletter mensual"})
    assert "```html" in r and "Ana Gómez" in r and "revocar" in r and "Supresión" in r, r[:300]


@caso("generar_acta_ropa valida tabla y estado, y persiste el registro")
def _():
    base = {"nombre_tratamiento": "Reenganche", "categoria_datos": "contacto",
            "finalidad": "campaña", "tabla_origen": "clientes", "estado_solicitud": "Aprobado"}
    assert t.generar_acta_ropa.invoke(base).startswith("Rechazado")
    assert t.generar_acta_ropa.invoke({**base, "tabla_origen": "titulares", "estado_solicitud": "Listo"}).startswith("Rechazado")
    r = t.generar_acta_ropa.invoke({**base, "tabla_origen": "titulares", "estado_solicitud": "en revision"})
    assert "Acta RoPA registrada con ID 3" in r and "En revisión" in r, r[:200]


@caso("guardar_memoria rechaza datos personales (minimización)")
def _():
    for contenido in ["El RUT del usuario es [RUT]", "Su correo es ana@correo.cl"]:
        r = t.guardar_memoria.invoke({"contenido": contenido})
        assert r.startswith("Rechazado"), r


# ---------------------------------------------------------------- memoria de corto plazo
@caso("recortar_historial corta en un mensaje humano y no deja ToolMessages huérfanos")
def _():
    msgs = []
    for i in range(10):
        msgs += [HumanMessage(content=f"p{i}"),
                 AIMessage(content="", tool_calls=[{"name": "x", "args": {}, "id": f"c{i}"}]),
                 ToolMessage(content="ok", tool_call_id=f"c{i}"),
                 AIMessage(content=f"r{i}")]
    recorte = recortar_historial(msgs, maximo=10)
    assert isinstance(recorte[0], HumanMessage), recorte[0]
    assert len(recorte) <= 10, len(recorte)


# ---------------------------------------------------------------- RAG (ingesta)
@caso("la ingesta divide la normativa y las skills en chunks con metadata")
def _():
    from agent_app.ingest import load_documents
    docs = load_documents()
    fuentes = {d.metadata["fuente"] for d in docs}
    assert {"Ley 21.719", "ISO/IEC 42001"} <= fuentes, fuentes
    assert any("Plazos de respuesta" in d.metadata["seccion"] for d in docs)


if __name__ == "__main__":
    for nombre, ok, detalle in RESULTADOS:
        print(f"{'✔' if ok else '✘'} {nombre}" + (f"\n    {detalle}" if detalle else ""))
    fallidos = sum(not ok for _, ok, _ in RESULTADOS)
    print(f"\n{len(RESULTADOS) - fallidos}/{len(RESULTADOS)} pruebas OK")
    sys.exit(1 if fallidos else 0)
