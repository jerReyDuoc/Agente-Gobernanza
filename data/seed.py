"""Crea y puebla la base SQLite con datos simulados de la organización.

    python data/seed.py

Las fechas de las solicitudes son RELATIVAS a hoy, para que la demo siempre tenga solicitudes
vencidas, por vencer y dentro de plazo (condiciones que el planificador del agente considera).
OJO: recrear la base también borra la memoria de largo plazo (tabla `memorias`).
"""

import os
import sqlite3
import sys

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))
from agent_app.config import DB_PATH  # noqa: E402


def crear_base_datos(db_path: str = None):
    db_path = db_path or DB_PATH
    if os.path.exists(db_path):
        os.remove(db_path)

    conn = sqlite3.connect(db_path)
    cursor = conn.cursor()

    cursor.executescript('''
    -- Personas cuyos datos trata la organización
    CREATE TABLE titulares (
        id INTEGER PRIMARY KEY,
        nombre TEXT,
        email TEXT,
        ciudad TEXT,
        consentimiento_otorgado BOOLEAN,
        fecha_alta DATE DEFAULT CURRENT_DATE
    );

    -- Inventario de actividades de tratamiento (ISO 42001: riesgo y evaluación)
    CREATE TABLE tratamientos (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre TEXT,
        finalidad TEXT,
        base_legal TEXT,
        categoria_datos TEXT,
        nivel_riesgo TEXT,
        estado_evaluacion TEXT
    );

    -- Solicitudes de derechos del titular (Ley 21.719)
    CREATE TABLE solicitudes_arcop (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        titular_id INTEGER,
        tipo_derecho TEXT,
        estado TEXT,
        fecha_solicitud DATE DEFAULT (date('now', 'localtime')),
        fecha_resolucion DATE,
        observaciones TEXT,
        FOREIGN KEY(titular_id) REFERENCES titulares(id)
    );

    -- Actas formales de Registro de Actividades de Tratamiento (RoPA)
    CREATE TABLE ropa_registros (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        nombre_tratamiento TEXT NOT NULL,
        categoria_datos TEXT NOT NULL,
        finalidad TEXT NOT NULL,
        tabla_origen TEXT NOT NULL,
        estado_solicitud TEXT NOT NULL,
        fecha_registro DATE DEFAULT (date('now', 'localtime')),
        observaciones TEXT
    );

    -- Memoria de largo plazo del agente (persistencia del InMemoryStore)
    CREATE TABLE memorias (
        id TEXT PRIMARY KEY,
        user_id TEXT NOT NULL,
        tipo TEXT NOT NULL,
        contenido TEXT NOT NULL,
        fecha TEXT NOT NULL
    );
    ''')

    titulares = [
        ("Juan Pérez",      "juan.perez@email.com",     "Santiago",    True),
        ("María López",     "maria.lopez@email.com",    "Valparaíso",  False),
        ("Ana Gómez",       "ana.gomez@email.com",      "Concepción",  True),
        ("Carlos Rojas",    "carlos.rojas@email.com",   "Santiago",    True),
        ("Sofía Martínez",  "sofia.martinez@email.com", "La Serena",   False),
        ("Diego Silva",     "diego.silva@email.com",    "Antofagasta", True),
        ("Valentina Torres","valen.torres@email.com",   "Santiago",    True),
    ]
    cursor.executemany(
        "INSERT INTO titulares (nombre, email, ciudad, consentimiento_otorgado) VALUES (?, ?, ?, ?)",
        titulares,
    )

    tratamientos = [
        ("Marketing por email", "Envío de newsletters y promociones comerciales",
         "Consentimiento", "Identificación, contacto", "Medio", "Aprobado"),
        ("Análisis de comportamiento de clientes", "Segmentación para personalización de ofertas",
         "Interés legítimo", "Datos de uso, preferencias", "Alto", "Pendiente"),
        ("Gestión de Recursos Humanos", "Administración de contratos y nóminas de empleados",
         "Obligación legal", "Datos laborales, financieros", "Alto", "Aprobado"),
        ("Videovigilancia de instalaciones", "Seguridad de oficinas y control de acceso",
         "Interés legítimo", "Imagen, datos biométricos", "Alto", "En revisión"),
        ("Atención al cliente (call center)", "Gestión de consultas y reclamos",
         "Consentimiento", "Identificación, grabaciones de voz", "Medio", "Aprobado"),
    ]
    cursor.executemany(
        "INSERT INTO tratamientos (nombre, finalidad, base_legal, categoria_datos, nivel_riesgo, estado_evaluacion) "
        "VALUES (?, ?, ?, ?, ?, ?)",
        tratamientos,
    )

    # (titular, derecho, estado, días atrás de la solicitud, días atrás de la resolución, observaciones)
    solicitudes = [
        (1, "Acceso",        "Resuelta",        60, 55,   "Se entregó reporte completo al titular."),
        (2, "Supresión",     "Pendiente",       42, None, "En proceso de verificación de identidad."),   # vencida
        (3, "Rectificación", "Resuelta",        20, 17,   "Se corrigió el email del titular."),
        (1, "Oposición",     "En verificación", 27, None, "Revisando base legal del tratamiento."),       # por vencer
        (4, "Portabilidad",  "Resuelta",        90, 82,   "Datos exportados en formato JSON."),
        (6, "Acceso",        "Pendiente",        5, None, "Solicitud recibida, en cola."),                # en plazo
    ]
    for titular, derecho, estado, dias, dias_res, obs in solicitudes:
        cursor.execute(
            """INSERT INTO solicitudes_arcop
                   (titular_id, tipo_derecho, estado, fecha_solicitud, fecha_resolucion, observaciones)
               VALUES (?, ?, ?, date('now', 'localtime', ?),
                       CASE WHEN ? IS NULL THEN NULL ELSE date('now', 'localtime', ?) END, ?)""",
            (titular, derecho, estado, f"-{dias} days", dias_res, f"-{dias_res} days", obs),
        )

    ropa = [
        ("Marketing por email", "Identificación, contacto", "Envío de newsletters y promociones comerciales",
         "titulares", "Aprobado", "Registro formal conforme al principio de responsabilidad (Ley 21.719)."),
        ("Análisis de comportamiento", "Datos de uso, preferencias", "Segmentación para personalización de ofertas",
         "titulares", "En revisión", "Pendiente evaluación de impacto (EIPD) por uso de IA."),
    ]
    cursor.executemany(
        "INSERT INTO ropa_registros (nombre_tratamiento, categoria_datos, finalidad, tabla_origen, "
        "estado_solicitud, observaciones) VALUES (?, ?, ?, ?, ?, ?)",
        ropa,
    )
    conn.commit()
    conn.close()

    print("✅ Base de datos creada y poblada con éxito.")
    print(f"   - {len(titulares)} titulares")
    print(f"   - {len(tratamientos)} actividades de tratamiento")
    print(f"   - {len(solicitudes)} solicitudes de derechos (1 vencida, 1 por vencer, 1 en plazo)")
    print(f"   - {len(ropa)} registros RoPA")


if __name__ == "__main__":
    crear_base_datos()
