"""Configuración central: rutas absolutas, modelos y parámetros del agente.

Todas las rutas se calculan desde la raíz del proyecto, así el agente funciona sin importar
desde qué carpeta se ejecute (antes `empresa_gobernanza.db` era una ruta relativa).
"""

import os
from dotenv import load_dotenv

PROJECT_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
load_dotenv(os.path.join(PROJECT_ROOT, ".env"))

# --- Rutas ---
# DB_PATH se puede sobrescribir por variable de entorno (lo usan los tests y la evaluación
# para trabajar sobre una copia y no ensuciar la base real).
DB_PATH = os.getenv("DB_PATH", os.path.join(PROJECT_ROOT, "empresa_gobernanza.db"))
SKILLS_DIR = os.path.join(PROJECT_ROOT, "skills")
CONOCIMIENTO_DIR = os.path.join(PROJECT_ROOT, "conocimiento")
VECTORSTORE_PATH = os.path.join(PROJECT_ROOT, "vectorstore", "normativa.json")

# --- LLM ---
# Proveedor de los modelos de chat: "groq" (por defecto) o "gemini" (respaldo si se agota el cupo de Groq).
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "groq").strip().lower()
_DEFAULTS = {
    "groq": ("openai/gpt-oss-120b", "openai/gpt-oss-20b"),
    "gemini": ("gemini-3.5-flash-lite", "gemini-3.5-flash-lite"),
}
_MODELO_AGENTE, _MODELO_PEQUENO = _DEFAULTS.get(LLM_PROVIDER, _DEFAULTS["groq"])
LLM_MODEL = os.getenv("LLM_MODEL", _MODELO_AGENTE)
# Modelo pequeño y rápido para los guardrails: clasificar true/false no necesita el modelo grande,
# y al ser otro modelo no consume el límite de tokens por minuto del principal.
GUARDRAIL_MODEL = os.getenv("GUARDRAIL_MODEL", _MODELO_PEQUENO)
# Juez de la evaluación (LLM-as-judge): otro modelo para no gastar el cupo diario del agente.
JUDGE_MODEL = os.getenv("JUDGE_MODEL", _MODELO_PEQUENO)

# --- Observabilidad ---
# Base separada de la de negocio: recrear los datos de ejemplo no borra el historial de métricas.
OBS_DB_PATH = os.getenv("OBS_DB_PATH", os.path.join(PROJECT_ROOT, "observabilidad.db"))
OBS_RETENCION_DIAS = int(os.getenv("OBS_RETENCION_DIAS", "90"))  # privacidad: plazo de conservación de logs
SERVICE_NAME = os.getenv("OTEL_SERVICE_NAME", "agente-gobernanza")

# Precios en USD por 1 millón de tokens (Groq, nov. 2026). Se pueden sobrescribir desde .env.
PRECIOS_MODELOS = {
    "openai/gpt-oss-120b": (float(os.getenv("PRICE_120B_INPUT", "0.15")), float(os.getenv("PRICE_120B_OUTPUT", "0.60"))),
    "openai/gpt-oss-20b": (float(os.getenv("PRICE_20B_INPUT", "0.075")), float(os.getenv("PRICE_20B_OUTPUT", "0.30"))),
    # Tier gratuito de Gemini: costo 0. Si se usa el tier pagado, definir los precios en .env.
    "gemini-3.5-flash-lite": (float(os.getenv("PRICE_GEMINI_INPUT", "0")), float(os.getenv("PRICE_GEMINI_OUTPUT", "0"))),
}

# --- Embeddings (Google Gemini API, tier gratuito) ---
EMBEDDING_MODEL = os.getenv("EMBEDDING_MODEL", "gemini-embedding-001")
EMBEDDING_DIMS = 768   # gemini-embedding-001 permite reducir de 3072 a 768 / 1536

# --- Memoria y planificación ---
MAX_MENSAJES_CONTEXTO = 20   # ventana de memoria de corto plazo que se envía al LLM
TOP_K_MEMORIAS = 5           # recuerdos de largo plazo inyectados por turno
TOP_K_NORMATIVA = 4          # fragmentos recuperados por el RAG
RECURSION_LIMIT = 30         # tope de pasos del grafo por turno

# --- Reglas de negocio (Ley 21.719) ---
PLAZO_RESPUESTA_DIAS = 30    # días corridos para responder una solicitud de derechos
