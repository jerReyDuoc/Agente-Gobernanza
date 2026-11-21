"""Registro local de la ejecución del agente (logs + trazas + métricas) en SQLite.

Tablas (en `observabilidad.db`, separada de la base de negocio):
- turnos : una fila por mensaje del usuario, con latencia total, tokens, costo, herramientas,
           rechazos, bloqueo de guardrails y errores.
- pasos  : una fila por nodo del grafo ejecutado en el turno (orden, duración, tokens, herramientas,
           error). Es la traza del turno: permite encontrar cuellos de botella por componente.

Privacidad (Ley 21.719, proporcionalidad y conservación):
- Las entradas se guardan ya enmascaradas por el guardrail de PII.
- Las salidas se truncan a 2.000 caracteres (no se guardan documentos completos).
- `purgar_antiguos()` elimina los registros más antiguos que OBS_RETENCION_DIAS (90 por defecto).
"""

import json
import sqlite3
import uuid
from datetime import datetime, timedelta

from agent_app import config

ESQUEMA = """
CREATE TABLE IF NOT EXISTS turnos (
    id TEXT PRIMARY KEY,
    fecha TEXT NOT NULL,
    canal TEXT NOT NULL,              -- streamlit | evaluacion | script
    thread_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    entrada TEXT,                     -- enmascarada
    salida TEXT,                      -- truncada
    latencia_ms INTEGER,
    n_pasos INTEGER,                  -- nodos ejecutados
    n_llamadas_llm INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    costo_usd REAL,
    herramientas TEXT,                -- JSON: lista de herramientas llamadas
    n_rechazos INTEGER,               -- validaciones "Rechazado:" de las herramientas
    plan_tipo TEXT,
    n_pasos_plan INTEGER,
    bloqueado INTEGER,
    motivo_bloqueo TEXT,
    pii TEXT,                         -- JSON: tipos de PII enmascarada
    error INTEGER,
    detalle_error TEXT,
    modelo TEXT
);
CREATE TABLE IF NOT EXISTS pasos (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    turno_id TEXT NOT NULL REFERENCES turnos(id) ON DELETE CASCADE,
    orden INTEGER NOT NULL,
    nodo TEXT NOT NULL,
    duracion_ms INTEGER,
    prompt_tokens INTEGER,
    completion_tokens INTEGER,
    herramientas TEXT,                -- JSON
    error INTEGER,
    detalle TEXT
);
CREATE INDEX IF NOT EXISTS idx_turnos_fecha ON turnos(fecha);
CREATE INDEX IF NOT EXISTS idx_pasos_turno ON pasos(turno_id);
"""


def conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(config.OBS_DB_PATH)
    conn.executescript(ESQUEMA)
    return conn


def calcular_costo(uso_por_modelo: dict) -> float:
    """Costo en USD = tokens de entrada × precio + tokens de salida × precio, por modelo."""
    total = 0.0
    for modelo, uso in uso_por_modelo.items():
        precio_in, precio_out = config.PRECIOS_MODELOS.get(modelo, (0.0, 0.0))
        total += (uso.get("input_tokens", 0) * precio_in + uso.get("output_tokens", 0) * precio_out) / 1_000_000
    return total


def registrar_turno(metricas: dict, pasos: list[dict]) -> str:
    """Guarda el turno y sus pasos. Devuelve el id del turno."""
    turno_id = metricas.get("id") or uuid.uuid4().hex
    conn = conectar()
    conn.execute(
        """INSERT INTO turnos (id, fecha, canal, thread_id, user_id, entrada, salida, latencia_ms, n_pasos,
               n_llamadas_llm, prompt_tokens, completion_tokens, costo_usd, herramientas, n_rechazos,
               plan_tipo, n_pasos_plan, bloqueado, motivo_bloqueo, pii, error, detalle_error, modelo)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        (turno_id, metricas["fecha"], metricas["canal"], metricas["thread_id"], metricas["user_id"],
         metricas["entrada"], metricas["salida"][:2000], metricas["latencia_ms"], metricas["n_pasos"],
         metricas["n_llamadas_llm"], metricas["prompt_tokens"], metricas["completion_tokens"],
         metricas["costo_usd"], json.dumps(metricas["herramientas"], ensure_ascii=False), metricas["n_rechazos"],
         metricas["plan_tipo"], metricas["n_pasos_plan"], int(metricas["bloqueado"]), metricas["motivo_bloqueo"],
         json.dumps(metricas["pii"], ensure_ascii=False), int(metricas["error"]), metricas["detalle_error"],
         config.LLM_MODEL),
    )
    conn.executemany(
        """INSERT INTO pasos (turno_id, orden, nodo, duracion_ms, prompt_tokens, completion_tokens,
               herramientas, error, detalle) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
        [(turno_id, p["orden"], p["nodo"], p["duracion_ms"], p["prompt_tokens"], p["completion_tokens"],
          json.dumps(p["herramientas"], ensure_ascii=False), int(p["error"]), p["detalle"]) for p in pasos],
    )
    conn.commit()
    conn.close()
    return turno_id


def purgar_antiguos(dias: int = config.OBS_RETENCION_DIAS) -> int:
    """Elimina los turnos (y sus pasos) más antiguos que `dias`. Devuelve cuántos turnos borró."""
    limite = (datetime.now() - timedelta(days=dias)).strftime("%Y-%m-%d %H:%M:%S")
    conn = conectar()
    ids = [r[0] for r in conn.execute("SELECT id FROM turnos WHERE fecha < ?", (limite,))]
    conn.executemany("DELETE FROM pasos WHERE turno_id = ?", [(i,) for i in ids])
    conn.executemany("DELETE FROM turnos WHERE id = ?", [(i,) for i in ids])
    conn.commit()
    conn.close()
    return len(ids)


def cargar_dataframes():
    """Turnos y pasos como DataFrames de pandas (para el dashboard y el análisis)."""
    import pandas as pd

    conn = conectar()
    turnos = pd.read_sql_query("SELECT * FROM turnos ORDER BY fecha", conn)
    pasos = pd.read_sql_query("SELECT * FROM pasos", conn)
    conn.close()
    if not turnos.empty:
        turnos["fecha"] = pd.to_datetime(turnos["fecha"])
        turnos["herramientas"] = turnos["herramientas"].apply(lambda s: json.loads(s or "[]"))
        turnos["pii"] = turnos["pii"].apply(lambda s: json.loads(s or "{}"))
        turnos["total_tokens"] = turnos["prompt_tokens"] + turnos["completion_tokens"]
    if not pasos.empty:
        pasos["herramientas"] = pasos["herramientas"].apply(lambda s: json.loads(s or "[]"))
    return turnos, pasos
