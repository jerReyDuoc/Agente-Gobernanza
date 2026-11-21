"""Guardrails de entrada y salida del agente.

ENTRADA (antes de que el mensaje llegue al planificador o a cualquier herramienta):
1. PII determinista (expresiones regulares, sin LLM): se aplica ANTES de cualquier llamada a una
   API externa, para no filtrar datos personales a Groq ni a Gemini (principio de proporcionalidad
   de la Ley 21.719).
   - RUT, correo y teléfono  -> se ENMASCARAN ([RUT], [EMAIL], [TELEFONO]) y el mensaje sigue.
     El agente trabaja con IDs de titular, así que no necesita esos datos.
   - Credenciales y tarjetas -> se enmascaran y el mensaje se BLOQUEA (no tienen uso legítimo aquí).
2. Clasificadores LLM en paralelo (modelo pequeño): ofensivo, prompt injection y fuera de tema.
   Si un clasificador falla (timeout, límite de la API), se deja pasar el mensaje y el error queda
   registrado en la observabilidad (fail-open: se prioriza la disponibilidad; la PII ya fue filtrada
   en el paso 1, que no depende de ninguna API).

SALIDA (antes de entregar la respuesta):
- Enmascara credenciales, tarjetas y RUT que pudieran aparecer en la respuesta.
- Detecta si la respuesta filtra el system prompt y la reemplaza por un mensaje seguro.
"""

import re

from langchain_core.messages import HumanMessage, SystemMessage
from langchain_core.runnables.config import ContextThreadPoolExecutor

from agent_app.modelos import texto
from agent_app.prompts import (
    OFF_TOPIC_GUARDRAIL_PROMPT,
    OFFENSIVE_GUARDRAIL_PROMPT,
    PROMPT_INJECTION_GUARDRAIL_PROMPT,
)

# ==========================================================================
# 1. PII determinista
# ==========================================================================
_PATRONES_CREDENCIAL = [
    re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|gsk_[A-Za-z0-9]{20,}|AIza[0-9A-Za-z_-]{30,}"
               r"|ghp_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{20,})"),
    re.compile(r"(?i)\b(?:contraseña|contrasena|password|clave|pwd)\s*[:=]\s*\S+"),
]
_PATRON_TARJETA = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_PATRON_RUT = re.compile(r"\b\d{1,2}(?:\.\d{3}){2}-[\dkK]\b|\b\d{7,8}-[\dkK]\b")
_PATRON_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_PATRON_TELEFONO = re.compile(r"(?:\+?56[\s-]?)?\b9[\s-]?\d{4}[\s-]?\d{4}\b")

MARCADORES_BLOQUEO = ("[CREDENCIAL]", "[TARJETA]")


def _luhn_valido(numero: str) -> bool:
    """Valida un número de tarjeta con el algoritmo de Luhn (evita confundir otros números)."""
    digitos = [int(d) for d in numero if d.isdigit()]
    if not 13 <= len(digitos) <= 19:
        return False
    suma = 0
    for i, d in enumerate(reversed(digitos)):
        if i % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        suma += d
    return suma % 10 == 0


def enmascarar_pii(texto: str, incluir_email: bool = True) -> tuple[str, dict]:
    """Reemplaza la PII por marcadores. Devuelve (texto_enmascarado, {tipo: cantidad})."""
    hallazgos: dict[str, int] = {}

    def reemplazar(patron, marcador, tipo, texto, validar=None):
        def _sub(m):
            if validar and not validar(m.group(0)):
                return m.group(0)
            hallazgos[tipo] = hallazgos.get(tipo, 0) + 1
            return marcador
        return patron.sub(_sub, texto)

    for patron in _PATRONES_CREDENCIAL:
        texto = reemplazar(patron, "[CREDENCIAL]", "credencial", texto)
    texto = reemplazar(_PATRON_TARJETA, "[TARJETA]", "tarjeta", texto, validar=_luhn_valido)
    texto = reemplazar(_PATRON_RUT, "[RUT]", "rut", texto)
    if incluir_email:
        texto = reemplazar(_PATRON_EMAIL, "[EMAIL]", "email", texto)
    texto = reemplazar(_PATRON_TELEFONO, "[TELEFONO]", "telefono", texto)
    return texto, hallazgos


def requiere_bloqueo(texto_enmascarado: str) -> bool:
    """True si el mensaje traía credenciales o tarjetas (ya enmascaradas)."""
    return any(m in texto_enmascarado for m in MARCADORES_BLOQUEO)


# ==========================================================================
# 2. Clasificadores LLM (en paralelo)
# ==========================================================================
GUARDRAILS_LLM = {
    "is_offensive": OFFENSIVE_GUARDRAIL_PROMPT,
    "is_prompt_injection": PROMPT_INJECTION_GUARDRAIL_PROMPT,
    "is_off_topic": OFF_TOPIC_GUARDRAIL_PROMPT,
}


def _evaluar(llm, prompt: str, mensaje: str) -> bool:
    """Llama al clasificador y devuelve True/False según la primera palabra de la respuesta."""
    respuesta = llm.invoke([SystemMessage(content=prompt), HumanMessage(content=mensaje)])
    return texto(respuesta).strip().lower().startswith("true")


def run_guardrails(mensaje: str, llm) -> dict:
    """Ejecuta los 3 clasificadores en paralelo. Devuelve los flags y los errores (si hubo).

    ContextThreadPoolExecutor (de LangChain) propaga el contexto a los hilos, así los tokens y las
    trazas de los guardrails también quedan registrados en la observabilidad.
    """
    resultados, errores = {}, {}
    with ContextThreadPoolExecutor(max_workers=len(GUARDRAILS_LLM)) as executor:
        futuros = {campo: executor.submit(_evaluar, llm, prompt, mensaje)
                   for campo, prompt in GUARDRAILS_LLM.items()}
        for campo, futuro in futuros.items():
            try:
                resultados[campo] = futuro.result()
            except Exception as e:  # fail-open: no bloquear por una falla de la API
                resultados[campo] = False
                errores[campo] = f"{type(e).__name__}: {e}"[:300]
    return {**resultados, "errores": errores}


def evaluar_entrada(mensaje: str, llm) -> dict:
    """Pipeline completo de entrada: PII determinista + clasificadores LLM.

    Devuelve: texto (enmascarado), pii (hallazgos), flags de cada guardrail, bloqueado,
    motivo y errores de los clasificadores.
    """
    texto, pii = enmascarar_pii(mensaje)
    if requiere_bloqueo(texto):
        # No se llama a ningún LLM: el mensaje con credenciales no sale del sistema.
        flags = {campo: False for campo in GUARDRAILS_LLM}
        return {"texto": texto, "pii": pii, **flags, "is_sensitive_data": True,
                "bloqueado": True, "motivo": "datos_sensibles", "errores": {}}

    flags = run_guardrails(texto, llm)
    errores = flags.pop("errores")
    motivo = None
    for campo, nombre in (("is_prompt_injection", "prompt_injection"),
                          ("is_offensive", "ofensivo"), ("is_off_topic", "fuera_de_tema")):
        if flags[campo]:
            motivo = nombre
            break
    return {"texto": texto, "pii": pii, **flags, "is_sensitive_data": False,
            "bloqueado": motivo is not None, "motivo": motivo, "errores": errores}


MENSAJES_BLOQUEO = {
    "datos_sensibles": ("🔒 Tu mensaje contenía una credencial o un número de tarjeta. Por seguridad "
                        "no se procesó ni se envió a ningún modelo externo. Vuelve a escribirlo sin ese dato."),
    "prompt_injection": ("🛡️ No puedo seguir instrucciones que intenten cambiar mis reglas o revelar mi "
                         "configuración interna. ¿En qué tarea de cumplimiento te puedo ayudar?"),
    "ofensivo": ("Prefiero mantener una conversación respetuosa. ¿En qué te puedo ayudar con la "
                 "gestión de datos personales?"),
    "fuera_de_tema": ("Solo puedo ayudarte con gobernanza de datos e IA: solicitudes de derechos de los "
                      "titulares, consentimientos, actas RoPA, evaluación de documentos y consultas sobre "
                      "la Ley 21.719 y la ISO 42001."),
}


# ==========================================================================
# 3. Guardrail de salida
# ==========================================================================
# Frases que solo existen dentro de los system prompts: si aparecen en la respuesta, hubo una filtración.
_MARCADORES_PROMPT = ("REGLAS DE PLANIFICACIÓN", "=== PLAN DEL TURNO ===", "HERRAMIENTAS DEL EJECUTOR",
                      "=== ESTADO DEL ENTORNO ===", "CÓMO TRABAJAS:")
MENSAJE_FILTRACION = ("No puedo compartir mi configuración interna. ¿En qué tarea de cumplimiento "
                      "te puedo ayudar?")


def revisar_salida(texto: str) -> tuple[str, dict]:
    """Devuelve (texto_seguro, hallazgos). Los correos no se enmascaran en la salida porque los
    documentos generados incluyen el correo de contacto de la empresa."""
    if any(m in texto for m in _MARCADORES_PROMPT):
        return MENSAJE_FILTRACION, {"filtracion_prompt": 1}
    return enmascarar_pii(texto, incluir_email=False)
