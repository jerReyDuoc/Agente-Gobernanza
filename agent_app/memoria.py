"""Memoria de largo plazo del agente (Clase 2.2: Checkpointer vs Store).

- Corto plazo  -> `MemorySaver` (checkpointer) en agent.py: historial dentro de un `thread_id`.
- Largo plazo  -> `InMemoryStore` con índice vectorial (este módulo): recuerdos que sobreviven
                  entre conversaciones (`thread_id` distintos) y se buscan por similitud semántica.

Tipos de recuerdo (clasificación de la Clase 2.2):
- "semantica": hechos y preferencias del usuario u organización
               (ej. "La empresa se llama Retail Andes SpA").
- "episodica": acciones pasadas del agente, registradas automáticamente cuando una herramienta
               de escritura termina con éxito (ej. "Registró una solicitud de Supresión...").

El `InMemoryStore` se pierde al reiniciar el proceso (así lo advierte el notebook de memoria
procedimental). Para que la memoria sea realmente de largo plazo, cada recuerdo también se guarda
en la tabla `memorias` de SQLite y se recarga en el store al iniciar la aplicación.
Los recuerdos se aíslan por usuario con el namespace ("memorias", user_id).
"""

import sqlite3
import uuid
from datetime import datetime

from langgraph.store.base import BaseStore
from langgraph.store.memory import InMemoryStore

from agent_app import config

NAMESPACE = "memorias"
TIPOS_VALIDOS = ("semantica", "episodica")


def _conectar() -> sqlite3.Connection:
    conn = sqlite3.connect(config.DB_PATH)
    conn.execute(
        """CREATE TABLE IF NOT EXISTS memorias (
               id TEXT PRIMARY KEY,
               user_id TEXT NOT NULL,
               tipo TEXT NOT NULL,
               contenido TEXT NOT NULL,
               fecha TEXT NOT NULL
           )"""
    )
    return conn


def crear_store(embeddings=None) -> InMemoryStore:
    """Crea el store con índice semántico y carga los recuerdos persistidos en SQLite.

    Args:
        embeddings: modelo de embeddings. Si es None se usa el configurado (Gemini).
            Los tests pasan uno falso para no llamar a la API.
    """
    if embeddings is None:
        from agent_app.modelos import get_embeddings
        embeddings = get_embeddings()

    store = InMemoryStore(
        index={
            "dims": config.EMBEDDING_DIMS,
            "embed": embeddings,
            "fields": ["contenido"],  # solo se vectoriza el texto del recuerdo
        }
    )
    conn = _conectar()
    filas = conn.execute("SELECT id, user_id, tipo, contenido, fecha FROM memorias").fetchall()
    conn.close()
    for id_, user_id, tipo, contenido, fecha in filas:
        store.put((NAMESPACE, user_id), id_, {"contenido": contenido, "tipo": tipo, "fecha": fecha})
    return store


def guardar_memoria(store: BaseStore, user_id: str, contenido: str, tipo: str = "semantica") -> str:
    """Guarda un recuerdo en el store (búsqueda semántica) y en SQLite (persistencia)."""
    if tipo not in TIPOS_VALIDOS:
        tipo = "semantica"
    id_ = uuid.uuid4().hex
    fecha = datetime.now().strftime("%Y-%m-%d %H:%M")
    store.put((NAMESPACE, user_id), id_, {"contenido": contenido, "tipo": tipo, "fecha": fecha})
    conn = _conectar()
    conn.execute(
        "INSERT INTO memorias (id, user_id, tipo, contenido, fecha) VALUES (?, ?, ?, ?, ?)",
        (id_, user_id, tipo, contenido, fecha),
    )
    conn.commit()
    conn.close()
    return id_


def buscar_memorias(store: BaseStore, user_id: str, consulta: str, k: int = config.TOP_K_MEMORIAS) -> list[dict]:
    """Devuelve los k recuerdos del usuario más parecidos a la consulta."""
    items = store.search((NAMESPACE, user_id), query=consulta, limit=k)
    return [
        {
            "contenido": it.value["contenido"],
            "tipo": it.value.get("tipo", "semantica"),
            "fecha": it.value.get("fecha", ""),
            "score": round(it.score, 3) if it.score is not None else None,
        }
        for it in items
    ]


def listar_memorias(user_id: str) -> list[dict]:
    """Todos los recuerdos persistidos de un usuario (para mostrarlos en la interfaz)."""
    conn = _conectar()
    filas = conn.execute(
        "SELECT tipo, contenido, fecha FROM memorias WHERE user_id = ? ORDER BY fecha DESC",
        (user_id,),
    ).fetchall()
    conn.close()
    return [{"tipo": t, "contenido": c, "fecha": f} for t, c, f in filas]
