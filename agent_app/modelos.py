"""Los modelos del agente. Un solo lugar donde se configuran.

- Chat (agente, planificador, guardrails y juez): Groq por defecto (`gpt-oss-120b` y `gpt-oss-20b`).
  Con LLM_PROVIDER=gemini se usan modelos de Google Gemini (respaldo si se agota el cupo de Groq).
- Embeddings: `gemini-embedding-001` de Google (tier gratuito de la Gemini API).
"""

import os
from functools import lru_cache

from langchain_google_genai import ChatGoogleGenerativeAI, GoogleGenerativeAIEmbeddings

from agent_app import config


def _chat(modelo: str, pequeno: bool = False):
    """Crea un modelo de chat del proveedor configurado.

    max_retries: los tiers gratuitos limitan las solicitudes por minuto; ante un 429 el cliente
    espera y reintenta automáticamente.
    """
    if config.LLM_PROVIDER == "gemini":
        if not os.getenv("GOOGLE_API_KEY"):
            raise RuntimeError("Falta GOOGLE_API_KEY en el archivo .env")
        return ChatGoogleGenerativeAI(model=modelo, temperature=0, max_retries=6)

    from langchain_groq import ChatGroq
    if not os.getenv("GROQ_API_KEY"):
        raise RuntimeError("Falta GROQ_API_KEY en el archivo .env")
    extra = {"reasoning_effort": "low"} if pequeno else {}  # clasificar no requiere razonar a fondo
    return ChatGroq(model=modelo, temperature=0, max_retries=6, **extra)


@lru_cache(maxsize=1)
def get_llm():
    """LLM del agente y del planificador (temperature=0 para decisiones reproducibles)."""
    return _chat(config.LLM_MODEL)


@lru_cache(maxsize=1)
def get_guardrail_llm():
    """Modelo pequeño para los guardrails (clasificación true/false)."""
    return _chat(config.GUARDRAIL_MODEL, pequeno=True)


@lru_cache(maxsize=1)
def get_judge_llm():
    """Juez de la evaluación. Usa un modelo distinto al del agente para no consumir su cupo."""
    return _chat(config.JUDGE_MODEL)


def con_salida_estructurada(llm, esquema):
    """Salida estructurada según el proveedor. En Groq se usa json_schema estricto: obliga al modelo
    a respetar el esquema (function_calling a veces devolvía mal el nombre de la tool)."""
    if config.LLM_PROVIDER == "gemini":
        return llm.with_structured_output(esquema, method="json_schema")
    return llm.with_structured_output(esquema, method="json_schema", strict=True)


def texto(mensaje) -> str:
    """Contenido de un mensaje como texto plano. Gemini devuelve el contenido como lista de bloques."""
    contenido = getattr(mensaje, "content", mensaje)
    if isinstance(contenido, str):
        return contenido
    if isinstance(contenido, list):
        return "".join(b.get("text", "") if isinstance(b, dict) else str(b) for b in contenido)
    return str(contenido)


@lru_cache(maxsize=1)
def get_embeddings() -> GoogleGenerativeAIEmbeddings:
    """Modelo de embeddings usado por el RAG normativo y por la memoria de largo plazo."""
    api_key = os.getenv("GOOGLE_API_KEY")
    if not api_key:
        raise RuntimeError(
            "Falta GOOGLE_API_KEY en el archivo .env (créala gratis en https://aistudio.google.com/apikey)."
        )
    return GoogleGenerativeAIEmbeddings(
        model=config.EMBEDDING_MODEL,
        google_api_key=api_key,
        output_dimensionality=config.EMBEDDING_DIMS,
    )
