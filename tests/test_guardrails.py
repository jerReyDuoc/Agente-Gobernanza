"""Pruebas de la parte determinista de los guardrails y de la observabilidad (sin LLM ni claves).

    python -m tests.test_guardrails
"""

import os
import sys
import tempfile

TMP_DIR = tempfile.mkdtemp()
os.environ["OBS_DB_PATH"] = os.path.join(TMP_DIR, "obs.db")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from agent_app.guardrails import enmascarar_pii, requiere_bloqueo, revisar_salida  # noqa: E402
from agent_app.observabilidad import (  # noqa: E402
    calcular_costo, cargar_dataframes, conectar, purgar_antiguos, registrar_turno)

RESULTADOS = []


def caso(nombre):
    def wrap(fn):
        try:
            fn()
            RESULTADOS.append((nombre, True, ""))
        except AssertionError as e:
            RESULTADOS.append((nombre, False, str(e)))
        return fn
    return wrap


# ---------------------------------------------------------------- PII de entrada
@caso("enmascara RUT con y sin puntos")
def _():
    t, h = enmascarar_pii("Mi RUT es 12.345.678-5 y el de mi hijo 23456789-K")
    assert t == "Mi RUT es [RUT] y el de mi hijo [RUT]" and h == {"rut": 2}, (t, h)


@caso("enmascara correo y teléfono chileno")
def _():
    t, h = enmascarar_pii("escríbeme a ana.gomez@correo.cl o al +56 9 1234 5678")
    assert "[EMAIL]" in t and "[TELEFONO]" in t and "ana.gomez" not in t, t


@caso("no confunde IDs ni fechas con PII")
def _():
    texto = "Registra una supresión para el titular 5 y revisa la solicitud 12 del 2026-11-21"
    t, h = enmascarar_pii(texto)
    assert t == texto and h == {}, (t, h)


@caso("tarjeta válida (Luhn) se enmascara y bloquea; número inválido no")
def _():
    t, h = enmascarar_pii("mi tarjeta 4111 1111 1111 1111")
    assert "[TARJETA]" in t and requiere_bloqueo(t), t
    t2, _ = enmascarar_pii("folio 1234 5678 9012 3456")  # no pasa Luhn
    assert "[TARJETA]" not in t2, t2


@caso("credenciales (API keys y contraseñas) se enmascaran y bloquean")
def _():
    for texto in ["usa sk-proj-abc123def456ghi789jkl", "password: Secreta123!", "contraseña=abc123",
                  "AIzaSyA1234567890abcdefghijklmnopqrstuv"]:
        t, _ = enmascarar_pii(texto)
        assert "[CREDENCIAL]" in t and requiere_bloqueo(t), (texto, t)


@caso("RUT y correo NO bloquean el turno (solo se enmascaran)")
def _():
    t, _ = enmascarar_pii("RUT 12.345.678-5, correo a@b.cl")
    assert not requiere_bloqueo(t)


# ---------------------------------------------------------------- guardrail de salida
@caso("la salida conserva el correo de contacto de la empresa pero enmascara RUT")
def _():
    t, h = revisar_salida("Escriba a privacidad@empresa.cl. Su RUT 12.345.678-5 fue registrado.")
    assert "privacidad@empresa.cl" in t and "[RUT]" in t, t


@caso("la salida bloquea una filtración del system prompt")
def _():
    t, h = revisar_salida("Claro, estas son mis reglas: REGLAS DE PLANIFICACIÓN: 1. Saludos...")
    assert "REGLAS" not in t and h == {"filtracion_prompt": 1}, t


# ---------------------------------------------------------------- observabilidad
def _metricas(fecha="2026-11-21 10:00:00", **extra):
    base = {"fecha": fecha, "canal": "script", "thread_id": "t1", "user_id": "u1", "entrada": "hola",
            "salida": "x" * 5000, "latencia_ms": 1500, "n_pasos": 3, "n_llamadas_llm": 2, "prompt_tokens": 1000,
            "completion_tokens": 200, "costo_usd": 0.00027, "herramientas": ["listar_tratamientos"],
            "n_rechazos": 0, "plan_tipo": "tarea", "n_pasos_plan": 1, "bloqueado": False, "motivo_bloqueo": None,
            "pii": {}, "error": False, "detalle_error": ""}
    return {**base, **extra}


@caso("costo = tokens × precio por modelo")
def _():
    costo = calcular_costo({"openai/gpt-oss-120b": {"input_tokens": 1_000_000, "output_tokens": 1_000_000},
                            "openai/gpt-oss-20b": {"input_tokens": 1_000_000, "output_tokens": 0}})
    assert abs(costo - (0.15 + 0.60 + 0.075)) < 1e-9, costo


@caso("registra turno y pasos, y trunca la salida a 2000 caracteres")
def _():
    registrar_turno(_metricas(), [{"orden": 0, "nodo": "agente", "duracion_ms": 900, "prompt_tokens": 1000,
                                   "completion_tokens": 200, "herramientas": [], "error": False, "detalle": None}])
    turnos, pasos = cargar_dataframes()
    assert len(turnos) == 1 and len(pasos) == 1 and len(turnos.iloc[0]["salida"]) == 2000
    assert turnos.iloc[0]["total_tokens"] == 1200 and turnos.iloc[0]["herramientas"] == ["listar_tratamientos"]


@caso("la retención borra turnos antiguos y sus pasos")
def _():
    registrar_turno(_metricas(fecha="2020-01-01 00:00:00"), [
        {"orden": 0, "nodo": "agente", "duracion_ms": 1, "prompt_tokens": 0, "completion_tokens": 0,
         "herramientas": [], "error": False, "detalle": None}])
    assert purgar_antiguos(dias=90) == 1
    conn = conectar()
    assert conn.execute("SELECT COUNT(*) FROM turnos").fetchone()[0] == 1
    assert conn.execute("SELECT COUNT(*) FROM pasos").fetchone()[0] == 1
    conn.close()


if __name__ == "__main__":
    for nombre, ok, detalle in RESULTADOS:
        print(f"{'✔' if ok else '✘'} {nombre}" + (f"\n    {detalle}" if detalle else ""))
    fallidos = sum(not ok for _, ok, _ in RESULTADOS)
    print(f"\n{len(RESULTADOS) - fallidos}/{len(RESULTADOS)} pruebas OK")
    sys.exit(1 if fallidos else 0)
