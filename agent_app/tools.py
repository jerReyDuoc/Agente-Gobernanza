"""Herramientas del agente de gobernanza.

Tipos de herramienta:
- Consulta     : leen la base SQLite (solicitudes, tratamientos, registros RoPA, plazos).
- Escritura    : insertan o actualizan registros y generan documentos HTML.
- Recuperación : RAG semántico sobre la normativa y criterios de evaluación de las skills.
- Memoria      : guardan recuerdos de largo plazo del usuario.

Las herramientas de escritura validan sus argumentos en código. Si algo no cuadra devuelven un
mensaje que empieza con "Rechazado:" explicando qué corregir, y el agente vuelve a intentarlo o
le pregunta al usuario (mismo patrón que `save_evaluation` en la Clase 2.2).
"""

import html
import os
import sqlite3
import unicodedata
from typing import Optional

from langchain_core.tools import tool
from langchain_core.vectorstores import InMemoryVectorStore

from agent_app import config

# ==========================================================================
# Utilidades de base de datos
# ==========================================================================
TABLAS_REQUERIDAS = {"titulares", "tratamientos", "solicitudes_arcop", "ropa_registros"}


def conectar() -> sqlite3.Connection:
    """Abre la BD leyendo la ruta en cada llamada (permite que los tests usen una copia)."""
    return sqlite3.connect(config.DB_PATH)


def verificar_db() -> None:
    """Si falta la BD o alguna tabla, la regenera con los datos de ejemplo."""
    conn = conectar()
    tablas = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    if not TABLAS_REQUERIDAS.issubset(tablas):
        print(f"⚠️ BD incompleta. Faltan: {TABLAS_REQUERIDAS - tablas}. Regenerando...")
        import sys
        if config.PROJECT_ROOT not in sys.path:
            sys.path.insert(0, config.PROJECT_ROOT)
        from data.seed import crear_base_datos
        crear_base_datos()


def _normalizar(texto: str) -> str:
    """Minúsculas y sin tildes: 'Supresión' -> 'supresion'."""
    texto = unicodedata.normalize("NFKD", texto.lower().strip())
    return "".join(c for c in texto if not unicodedata.combining(c))


# Derechos de la Ley 21.719. "Cancelación" (Ley 19.628) se acepta como sinónimo de Supresión.
DERECHOS = {
    "acceso": "Acceso",
    "rectificacion": "Rectificación",
    "supresion": "Supresión",
    "cancelacion": "Supresión",
    "eliminacion": "Supresión",
    "oposicion": "Oposición",
    "portabilidad": "Portabilidad",
    "bloqueo": "Bloqueo",
}
ESTADOS_SOLICITUD = ["Pendiente", "En verificación", "En proceso", "Resuelta", "Rechazada"]
ESTADOS_CERRADOS = ("Resuelta", "Rechazada")
ESTADOS_ROPA = ["Aprobado", "En revisión", "Rechazado"]


def _canonico(valor: str, opciones: list[str]) -> Optional[str]:
    """Devuelve la opción que coincide con `valor` sin importar tildes ni mayúsculas."""
    for opcion in opciones:
        if _normalizar(opcion) == _normalizar(valor):
            return opcion
    return None


# ==========================================================================
# Estado del entorno (no es una tool: lo usa el planificador en cada turno)
# ==========================================================================
def estado_entorno() -> dict:
    """Foto del entorno organizacional que condiciona la planificación del agente.

    Devuelve las solicitudes de derechos vencidas (más de 30 días corridos sin cerrar), las que
    están por vencer (quedan 5 días o menos) y los tratamientos de riesgo alto sin aprobar.
    """
    conn = conectar()
    abiertas = conn.execute(
        f"""SELECT s.id, s.titular_id, s.tipo_derecho, s.estado,
                   CAST(julianday('now', 'localtime') - julianday(s.fecha_solicitud) AS INTEGER) AS dias
            FROM solicitudes_arcop s
            WHERE s.estado NOT IN ({",".join("?" * len(ESTADOS_CERRADOS))})
            ORDER BY dias DESC""",
        ESTADOS_CERRADOS,
    ).fetchall()
    riesgo = conn.execute(
        "SELECT id, nombre FROM tratamientos WHERE nivel_riesgo = 'Alto' AND estado_evaluacion != 'Aprobado'"
    ).fetchall()
    conn.close()

    plazo = config.PLAZO_RESPUESTA_DIAS
    vencidas = [{"id": r[0], "titular_id": r[1], "derecho": r[2], "dias": r[4]} for r in abiertas if r[4] > plazo]
    por_vencer = [{"id": r[0], "titular_id": r[1], "derecho": r[2], "dias": r[4]}
                  for r in abiertas if plazo - 5 <= r[4] <= plazo]
    return {
        "solicitudes_abiertas": len(abiertas),
        "vencidas": vencidas,
        "por_vencer": por_vencer,
        "tratamientos_alto_riesgo_sin_aprobar": [{"id": r[0], "nombre": r[1]} for r in riesgo],
    }


def describir_entorno(entorno: dict) -> str:
    """Texto breve del entorno para inyectar en los prompts."""
    lineas = [f"- Solicitudes de derechos abiertas: {entorno['solicitudes_abiertas']}"]
    if entorno["vencidas"]:
        detalle = ", ".join(f"#{v['id']} ({v['derecho']}, titular {v['titular_id']}, {v['dias']} días)"
                            for v in entorno["vencidas"])
        lineas.append(f"- ⚠️ VENCIDAS (más de {config.PLAZO_RESPUESTA_DIAS} días corridos): {detalle}")
    else:
        lineas.append("- No hay solicitudes vencidas.")
    if entorno["por_vencer"]:
        detalle = ", ".join(f"#{v['id']} ({v['derecho']}, titular {v['titular_id']}, {v['dias']} días)"
                            for v in entorno["por_vencer"])
        lineas.append(f"- Por vencer (5 días o menos de plazo): {detalle}")
    if entorno["tratamientos_alto_riesgo_sin_aprobar"]:
        detalle = ", ".join(t["nombre"] for t in entorno["tratamientos_alto_riesgo_sin_aprobar"])
        lineas.append(f"- Tratamientos de riesgo ALTO sin aprobar: {detalle}")
    return "\n".join(lineas)


# ==========================================================================
# HERRAMIENTAS DE CONSULTA
# ==========================================================================
@tool
def consultar_solicitudes_arcop(titular_id: int) -> str:
    """Consulta las solicitudes de derechos (acceso, rectificación, supresión, oposición,
    portabilidad, bloqueo) de un titular, con su estado y los días transcurridos.

    Args:
        titular_id: ID numérico del titular de los datos.
    """
    try:
        conn = conectar()
        titular = conn.execute("SELECT nombre FROM titulares WHERE id = ?", (titular_id,)).fetchone()
        if not titular:
            conn.close()
            return f"No existe un titular con ID {titular_id}."
        filas = conn.execute(
            """SELECT id, tipo_derecho, estado, fecha_solicitud, fecha_resolucion, observaciones,
                      CAST(julianday('now', 'localtime') - julianday(fecha_solicitud) AS INTEGER)
               FROM solicitudes_arcop WHERE titular_id = ? ORDER BY fecha_solicitud DESC""",
            (titular_id,),
        ).fetchall()
        conn.close()
        if not filas:
            return f"El titular {titular_id} ({titular[0]}) no tiene solicitudes registradas."
        respuesta = f"Solicitudes del titular {titular_id} ({titular[0]}):\n"
        for id_, derecho, estado, fecha, fecha_res, obs, dias in filas:
            alerta = ""
            if estado not in ESTADOS_CERRADOS and dias > config.PLAZO_RESPUESTA_DIAS:
                alerta = " ⚠️ VENCIDA"
            respuesta += (f"- Solicitud #{id_}: {derecho} | Estado: {estado} | Fecha: {fecha} "
                          f"({dias} días){alerta} | Resolución: {fecha_res or '-'} | Obs.: {obs or '-'}\n")
        return respuesta
    except Exception as e:
        return f"Error al consultar la base de datos: {e}"


@tool
def revisar_plazos_arcop() -> str:
    """Revisa TODAS las solicitudes de derechos abiertas y detecta las vencidas (más de 30 días
    corridos sin respuesta, plazo de la Ley 21.719) y las que están por vencer.
    Úsala cuando el usuario pregunte qué hay pendiente, qué es urgente o por el cumplimiento de plazos.
    """
    try:
        entorno = estado_entorno()
        return "Revisión de plazos de solicitudes de derechos:\n" + describir_entorno(entorno)
    except Exception as e:
        return f"Error al revisar plazos: {e}"


@tool
def listar_tratamientos() -> str:
    """Lista las actividades de tratamiento de datos de la empresa con su base legal,
    nivel de riesgo y estado de evaluación (ISO 42001)."""
    try:
        conn = conectar()
        filas = conn.execute(
            "SELECT id, nombre, finalidad, base_legal, nivel_riesgo, estado_evaluacion FROM tratamientos"
        ).fetchall()
        conn.close()
        if not filas:
            return "No hay actividades de tratamiento registradas."
        respuesta = "Actividades de tratamiento registradas:\n"
        for id_, nombre, finalidad, base, riesgo, estado in filas:
            respuesta += (f"- [ID {id_}] {nombre} | Finalidad: {finalidad} | Base legal: {base} | "
                          f"Riesgo: {riesgo} | Evaluación: {estado}\n")
        return respuesta
    except Exception as e:
        return f"Error al listar tratamientos: {e}"


@tool
def consultar_registros_ropa() -> str:
    """Lista los registros RoPA (actas de Registro de Actividades de Tratamiento) generados,
    con su estado y fecha."""
    try:
        conn = conectar()
        filas = conn.execute(
            """SELECT id, nombre_tratamiento, categoria_datos, finalidad, tabla_origen,
                      estado_solicitud, fecha_registro
               FROM ropa_registros ORDER BY id DESC"""
        ).fetchall()
        conn.close()
        if not filas:
            return "No hay registros RoPA generados aún."
        respuesta = f"Registros RoPA ({len(filas)}):\n"
        for id_, nombre, cat, fin, tabla, estado, fecha in filas:
            respuesta += (f"- [ID {id_}] {nombre} | Categoría: {cat} | Finalidad: {fin} | "
                          f"Tabla: {tabla} | Estado: {estado} | Fecha: {fecha}\n")
        return respuesta
    except Exception as e:
        return f"Error al consultar los registros RoPA: {e}"


# ==========================================================================
# HERRAMIENTAS DE ESCRITURA
# ==========================================================================
@tool
def registrar_solicitud_arcop(titular_id: int, tipo_derecho: str, observaciones: str = "") -> str:
    """Registra una nueva solicitud de derecho del titular en estado 'Pendiente'.

    Args:
        titular_id: ID numérico del titular (debe existir en la base).
        tipo_derecho: Acceso, Rectificación, Supresión, Oposición, Portabilidad o Bloqueo.
            ('Cancelación' se registra como Supresión, su nombre en la Ley 21.719).
        observaciones: detalle opcional entregado por el usuario.
    """
    derecho = DERECHOS.get(_normalizar(tipo_derecho))
    if not derecho:
        return (f"Rechazado: '{tipo_derecho}' no es un derecho válido. Usa uno de: Acceso, "
                "Rectificación, Supresión, Oposición, Portabilidad o Bloqueo.")
    try:
        conn = conectar()
        titular = conn.execute("SELECT nombre FROM titulares WHERE id = ?", (titular_id,)).fetchone()
        if not titular:
            conn.close()
            return (f"Rechazado: no existe un titular con ID {titular_id}. "
                    "Pide al usuario un ID válido; no inventes uno.")
        cur = conn.execute(
            "INSERT INTO solicitudes_arcop (titular_id, tipo_derecho, estado, observaciones) "
            "VALUES (?, ?, 'Pendiente', ?)",
            (titular_id, derecho, observaciones or "Registrada por el agente de gobernanza."),
        )
        nuevo_id = cur.lastrowid
        conn.commit()
        conn.close()
        plazo = "2 días hábiles" if derecho == "Bloqueo" else f"{config.PLAZO_RESPUESTA_DIAS} días corridos"
        return (f"Éxito: solicitud #{nuevo_id} de {derecho} registrada para el titular {titular_id} "
                f"({titular[0]}). Plazo legal de respuesta: {plazo}.")
    except Exception as e:
        return f"Error al registrar la solicitud: {e}"


@tool
def actualizar_estado_arcop(solicitud_id: int, nuevo_estado: str, observaciones: str) -> str:
    """Actualiza el estado de una solicitud de derechos existente. Si el nuevo estado es
    'Resuelta' o 'Rechazada' registra la fecha de resolución.

    Args:
        solicitud_id: ID de la solicitud (no del titular).
        nuevo_estado: Pendiente, En verificación, En proceso, Resuelta o Rechazada.
        observaciones: detalle de la gestión o motivo del rechazo (obligatorio).
    """
    estado = _canonico(nuevo_estado, ESTADOS_SOLICITUD)
    if not estado:
        return f"Rechazado: estado '{nuevo_estado}' inválido. Usa uno de: {', '.join(ESTADOS_SOLICITUD)}."
    if not observaciones.strip():
        return "Rechazado: las observaciones son obligatorias (detalle de la gestión o motivo)."
    try:
        conn = conectar()
        fila = conn.execute("SELECT estado FROM solicitudes_arcop WHERE id = ?", (solicitud_id,)).fetchone()
        if not fila:
            conn.close()
            return f"Rechazado: no existe la solicitud #{solicitud_id}."
        if fila[0] in ESTADOS_CERRADOS:
            conn.close()
            return f"Rechazado: la solicitud #{solicitud_id} ya está cerrada ({fila[0]})."
        fecha_res = "date('now', 'localtime')" if estado in ESTADOS_CERRADOS else "NULL"
        conn.execute(
            f"UPDATE solicitudes_arcop SET estado = ?, observaciones = ?, fecha_resolucion = {fecha_res} WHERE id = ?",
            (estado, observaciones, solicitud_id),
        )
        conn.commit()
        conn.close()
        return f"Éxito: la solicitud #{solicitud_id} pasó de '{fila[0]}' a '{estado}'."
    except Exception as e:
        return f"Error al actualizar la solicitud: {e}"


@tool
def generar_documento_consentimiento(nombre_titular: str, finalidad: str) -> str:
    """Genera un documento HTML de consentimiento informado conforme a la Ley 21.719
    (responsable, finalidad específica, derechos del titular y revocación).

    Args:
        nombre_titular: nombre completo de quien otorga el consentimiento.
        finalidad: propósito específico del tratamiento (no se acepta "cualquier finalidad").
    """
    if _normalizar(finalidad) in {"cualquier finalidad", "cualquiera", "todas", "general"}:
        return ("Rechazado: la Ley 21.719 exige una finalidad específica y explícita. "
                "Pide al usuario la finalidad concreta.")
    try:
        ruta = os.path.join(config.SKILLS_DIR, "generar_consentimiento", "plantilla.html")
        with open(ruta, encoding="utf-8") as f:
            plantilla = f.read()
        documento = (plantilla
                     .replace("{{nombre}}", html.escape(nombre_titular))
                     .replace("{{finalidad}}", html.escape(finalidad))
                     .replace("{{empresa}}", html.escape(os.getenv("EMPRESA_NOMBRE", "Empresa Demo SpA"))))
        return f"Documento de consentimiento generado:\n\n```html\n{documento}\n```"
    except Exception as e:
        return f"Error al generar el documento: {e}"


@tool
def generar_acta_ropa(nombre_tratamiento: str, categoria_datos: str, finalidad: str,
                      tabla_origen: str, estado_solicitud: str) -> str:
    """Genera un Acta de Registro de Actividad de Tratamiento (RoPA), la guarda en la base y
    devuelve el acta en HTML. Requiere los 5 datos: si falta alguno, NO la llames y pregunta.

    Args:
        nombre_tratamiento: nombre del tratamiento (ej. "Marketing por email").
        categoria_datos: tipos de datos tratados (ej. "identificación, contacto").
        finalidad: propósito específico del tratamiento.
        tabla_origen: tabla de la BD donde residen los datos (ej. "titulares").
        estado_solicitud: Aprobado, En revisión o Rechazado.
    """
    estado = _canonico(estado_solicitud, ESTADOS_ROPA)
    if not estado:
        return f"Rechazado: estado '{estado_solicitud}' inválido. Usa: {', '.join(ESTADOS_ROPA)}."
    try:
        conn = conectar()
        tablas = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if tabla_origen not in tablas:
            conn.close()
            return (f"Rechazado: la tabla '{tabla_origen}' no existe. Tablas disponibles: "
                    f"{', '.join(sorted(tablas - {'memorias', 'sqlite_sequence'}))}.")
        obs = "Registro generado por el agente de gobernanza."
        cur = conn.execute(
            """INSERT INTO ropa_registros (nombre_tratamiento, categoria_datos, finalidad,
                                           tabla_origen, estado_solicitud, observaciones)
               VALUES (?, ?, ?, ?, ?, ?)""",
            (nombre_tratamiento, categoria_datos, finalidad, tabla_origen, estado, obs),
        )
        nuevo_id = cur.lastrowid
        conn.commit()
        fecha = conn.execute("SELECT fecha_registro FROM ropa_registros WHERE id = ?", (nuevo_id,)).fetchone()[0]
        conn.close()

        with open(os.path.join(config.SKILLS_DIR, "tramitacion_ropa", "plantilla.html"), encoding="utf-8") as f:
            plantilla = f.read()
        valores = {
            "id": nuevo_id, "fecha_registro": fecha, "nombre_tratamiento": nombre_tratamiento,
            "categoria_datos": categoria_datos, "finalidad": finalidad, "tabla_origen": tabla_origen,
            "estado_solicitud": estado, "observaciones": obs,
        }
        for clave, valor in valores.items():
            plantilla = plantilla.replace("{{" + clave + "}}", html.escape(str(valor)))
        return f"✅ Acta RoPA registrada con ID {nuevo_id}.\n\n```html\n{plantilla}\n```"
    except Exception as e:
        return f"Error al generar el acta RoPA: {e}"


# ==========================================================================
# HERRAMIENTAS DE RECUPERACIÓN (RAG)
# ==========================================================================
_vectorstore: Optional[InMemoryVectorStore] = None


def get_vectorstore() -> InMemoryVectorStore:
    """Carga el índice una sola vez (lazy), como en la Clase 2.5."""
    global _vectorstore
    if _vectorstore is None:
        if not os.path.exists(config.VECTORSTORE_PATH):
            raise FileNotFoundError("No existe el vector store. Ejecuta primero: python -m agent_app.ingest")
        from agent_app.modelos import get_embeddings
        _vectorstore = InMemoryVectorStore.load(config.VECTORSTORE_PATH, get_embeddings())
    return _vectorstore


# content_and_artifact: el LLM recibe el texto y el grafo recibe los fragmentos para la trazabilidad.
@tool(response_format="content_and_artifact")
def buscar_normativa(consulta: str):
    """Búsqueda semántica en la base de conocimiento normativa: Ley 21.719 de protección de datos
    personales de Chile (principios, consentimiento, derechos del titular, plazos, datos sensibles,
    seguridad, evaluación de impacto, sanciones, vigencia) e ISO/IEC 42001 (sistema de gestión de IA,
    riesgos, información documentada, supervisión humana, transparencia), además de las reglas
    operativas de las skills. Úsala SIEMPRE que la respuesta dependa de lo que dice la ley o la norma.

    Args:
        consulta: pregunta o tema a buscar, en lenguaje natural (ej. "plazo para responder una solicitud de supresión").
    """
    try:
        docs = get_vectorstore().similarity_search(consulta, k=config.TOP_K_NORMATIVA)
    except Exception as e:
        return f"Error en la búsqueda normativa: {e}", []
    if not docs:
        return "No se encontraron fragmentos relevantes en la base normativa.", []
    contenido = "\n\n---\n\n".join(d.page_content for d in docs)
    artefacto = [{"fuente": d.metadata["fuente"], "seccion": d.metadata["seccion"], "contenido": d.page_content}
                 for d in docs]
    return contenido, artefacto


@tool
def obtener_criterios_evaluacion() -> str:
    """Devuelve el checklist oficial para evaluar si un documento (consentimiento, política,
    aviso) cumple la Ley 21.719 y la ISO 42001. Después de recibirlo, analiza tú mismo el
    documento del usuario ítem por ítem y entrega el veredicto en texto."""
    try:
        with open(os.path.join(config.SKILLS_DIR, "evaluar_documento", "skill.md"), encoding="utf-8") as f:
            return f.read()
    except Exception as e:
        return f"Error al cargar los criterios de evaluación: {e}"


# ==========================================================================
# HERRAMIENTA DE MEMORIA DE LARGO PLAZO
# ==========================================================================
@tool
def guardar_memoria(contenido: str) -> str:
    """Guarda en la memoria de largo plazo un hecho o preferencia estable del usuario o de la
    organización, para recordarlo en futuras conversaciones (ej. "La empresa se llama Retail Andes",
    "Prefiere que todo consentimiento generado se evalúe después"). Úsala cuando el usuario lo pida
    o cuando comparta una preferencia o dato organizacional duradero. No guardes datos de un solo uso.

    Args:
        contenido: el hecho o preferencia, redactado en una frase autocontenida.
    """
    from langgraph.config import get_config, get_store
    from agent_app.guardrails import enmascarar_pii
    from agent_app.memoria import guardar_memoria as _guardar

    # Minimización de datos: la memoria de largo plazo nunca guarda datos personales.
    marcadores = ("[RUT]", "[EMAIL]", "[TELEFONO]", "[TARJETA]", "[CREDENCIAL]")
    _, pii = enmascarar_pii(contenido)
    if pii or any(m in contenido for m in marcadores):
        return ("Rechazado: la memoria de largo plazo no guarda datos personales (RUT, correos, teléfonos, "
                "tarjetas o credenciales). No lo guardes e indícale al usuario que no se almacenó.")

    try:
        store = get_store()
        user_id = get_config()["configurable"].get("user_id", "anonimo")
    except Exception as e:
        return f"Error: la memoria de largo plazo no está disponible ({e})."
    _guardar(store, user_id, contenido, tipo="semantica")
    return f"Memoria guardada: {contenido}"


# ==========================================================================
herramientas_agente = [
    # consulta
    consultar_solicitudes_arcop, revisar_plazos_arcop, listar_tratamientos, consultar_registros_ropa,
    # escritura
    registrar_solicitud_arcop, actualizar_estado_arcop, generar_documento_consentimiento, generar_acta_ropa,
    # recuperación
    buscar_normativa, obtener_criterios_evaluacion,
    # memoria
    guardar_memoria,
]

# Al terminar con éxito, estas herramientas dejan un recuerdo episódico en la memoria de largo plazo.
HERRAMIENTAS_ESCRITURA = {
    "registrar_solicitud_arcop", "actualizar_estado_arcop",
    "generar_documento_consentimiento", "generar_acta_ropa",
}
NOMBRES_HERRAMIENTAS = [t.name for t in herramientas_agente]
