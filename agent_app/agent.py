"""Grafo LangGraph del agente de gobernanza.

    START -> reset -> guardrails_entrada --(bloqueado)--> respuesta_bloqueada -> END
                              |
                              +--> recordar -> planificar -> agente --(tool_calls?)--> herramientas -> agente
                                                                   \\--> guardrail_salida -> END

- reset              : limpia la trazabilidad del turno.
- guardrails_entrada : enmascara PII (determinista) y corre los clasificadores de ofensivo, prompt
                       injection y fuera de tema en paralelo. Si alguno se activa, el turno termina
                       sin llamar al planificador ni a las herramientas.
- recordar           : recuperación proactiva de memorias de largo plazo + estado del entorno.
- planificar         : plan estructurado y priorizado (dependencias, datos faltantes, entorno, memorias).
- agente             : LLM con bind_tools que ejecuta el plan (ciclo ReAct).
- herramientas       : ejecuta las tools, guarda trazabilidad y registra recuerdos episódicos.
- guardrail_salida   : enmascara datos sensibles y bloquea filtraciones del system prompt.

Cada nodo captura sus propios errores: el usuario recibe un mensaje seguro y el error queda en el
estado (`errores`) para la observabilidad.
"""

import json
import time
import uuid
from datetime import datetime
from functools import lru_cache
from typing import Annotated, Literal

from langchain_core.callbacks import BaseCallbackHandler, get_usage_metadata_callback
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.memory import MemorySaver
from langgraph.graph import END, START, StateGraph
from langgraph.graph.message import add_messages
from langgraph.store.base import BaseStore
from pydantic import BaseModel, Field
from typing_extensions import TypedDict

from agent_app import config as cfg
from agent_app import telemetry
from agent_app.guardrails import MENSAJES_BLOQUEO, enmascarar_pii, evaluar_entrada, revisar_salida
from agent_app.memoria import buscar_memorias, crear_store, guardar_memoria
from agent_app.modelos import texto as a_texto
from agent_app.observabilidad import calcular_costo, registrar_turno
from agent_app.prompts import AGENT_SYSTEM_PROMPT, PLANNER_SYSTEM_PROMPT
from agent_app.tools import (
    HERRAMIENTAS_ESCRITURA,
    describir_entorno,
    estado_entorno,
    herramientas_agente,
    verificar_db,
)

MENSAJE_ERROR = "Lo siento, tuve un problema al procesar tu solicitud. Intenta de nuevo en unos segundos."


# ==========================================================================
# 1. ESTADO DEL GRAFO
# ==========================================================================
class AgentState(TypedDict):
    messages: Annotated[list, add_messages]  # historial (memoria de corto plazo)
    guardrails: dict                         # resultado de los guardrails de entrada
    bloqueado: bool                          # True si un guardrail detuvo el turno
    guardrail_salida: dict                   # hallazgos del guardrail de salida
    plan: dict                               # plan del turno generado por el planificador
    entorno: dict                            # condiciones del entorno al inicio del turno
    memorias: list[dict]                     # recuerdos de largo plazo recuperados
    tool_calls: list[dict]                   # trazabilidad: herramientas llamadas y argumentos
    retrieved_docs: list[dict]               # trazabilidad: fragmentos normativos recuperados
    episodios: list[str]                     # recuerdos episódicos guardados en este turno
    errores: list[dict]                      # errores capturados en el turno (nodo, tipo, detalle)


# ==========================================================================
# 2. ESQUEMA DEL PLAN (salida estructurada del planificador)
# ==========================================================================
class Paso(BaseModel):
    """Un paso del plan."""
    orden: int = Field(description="Posición del paso en la secuencia, desde 1.")
    accion: str = Field(description="Qué hace este paso, en una frase.")
    herramienta: str = Field(description="Nombre exacto de la herramienta a usar, o 'ninguna'.")
    prioridad: Literal["alta", "media", "baja"] = Field(description="alta = riesgo legal o plazo vencido.")


class Plan(BaseModel):
    """Plan del turno: tipo de respuesta y pasos ordenados."""
    tipo: Literal["respuesta_directa", "tarea"] = Field(
        description="respuesta_directa para saludos o temas ajenos; tarea para todo lo demás."
    )
    motivo: str = Field(description="Una frase que justifica el plan.")
    pasos: list[Paso] = Field(description="Pasos ordenados. Vacío si es respuesta_directa.")


# ==========================================================================
# 3. UTILIDADES
# ==========================================================================
def recortar_historial(messages: list, maximo: int = cfg.MAX_MENSAJES_CONTEXTO) -> list:
    """Ventana de memoria de corto plazo: los últimos `maximo` mensajes, empezando siempre en un
    mensaje del usuario (para no dejar ToolMessages huérfanos). El checkpointer conserva el
    historial completo; solo se limita lo que se envía al LLM."""
    if len(messages) <= maximo:
        return messages
    inicio = len(messages) - maximo
    for i in range(inicio, len(messages)):
        if isinstance(messages[i], HumanMessage):
            return messages[i:]
    ultimos_humanos = [i for i, m in enumerate(messages) if isinstance(m, HumanMessage)]
    return messages[ultimos_humanos[-1]:] if ultimos_humanos else messages[-maximo:]


def formatear_memorias(memorias: list[dict]) -> str:
    if not memorias:
        return "(sin recuerdos relevantes)"
    return "\n".join(f"- [{m['tipo']} {m['fecha']}] {m['contenido']}" for m in memorias)


def formatear_plan(plan: dict) -> str:
    if not plan or plan.get("tipo") == "respuesta_directa" or not plan.get("pasos"):
        return f"Respuesta directa, sin herramientas. Motivo: {plan.get('motivo', '-') if plan else '-'}"
    lineas = [f"Motivo: {plan['motivo']}"]
    for p in plan["pasos"]:
        lineas.append(f"{p['orden']}. [{p['prioridad'].upper()}] {p['accion']} -> {p['herramienta']}")
    return "\n".join(lineas)


def _ultimo_humano(messages: list):
    for m in reversed(messages):
        if isinstance(m, HumanMessage):
            return m
    return None


def _ultimo_mensaje_usuario(messages: list) -> str:
    m = _ultimo_humano(messages)
    if m is None:
        return ""
    return m.content if isinstance(m.content, str) else str(m.content)


def _user_id(config: RunnableConfig) -> str:
    return config.get("configurable", {}).get("user_id", "anonimo")


def _thread_id(config: RunnableConfig) -> str:
    return config.get("configurable", {}).get("thread_id", "-")


def _error(nodo: str, e: Exception) -> dict:
    return {"nodo": nodo, "tipo": type(e).__name__, "detalle": str(e)[:300]}


# ==========================================================================
# 4. CONSTRUCCIÓN DEL GRAFO
# ==========================================================================
def build_graph(llm=None, store: BaseStore = None, checkpointer=None, guardrail_llm=None):
    """Compila el grafo. Los parámetros permiten inyectar modelos o store falsos en los tests."""
    telemetry.setup_telemetry()  # no hace nada si no está configurado OTEL_EXPORTER_OTLP_ENDPOINT
    verificar_db()
    from agent_app.modelos import con_salida_estructurada, get_guardrail_llm, get_llm
    llm = llm or get_llm()
    guardrail_llm = guardrail_llm or get_guardrail_llm()
    if store is None:
        store = crear_store()

    llm_con_herramientas = llm.bind_tools(herramientas_agente)
    planificador = con_salida_estructurada(llm, Plan)
    herramientas_por_nombre = {t.name: t for t in herramientas_agente}

    # ---------------- nodos ----------------
    def nodo_reset(state: AgentState) -> dict:
        """La trazabilidad es por turno: sin esto arrastraría datos de la pregunta anterior."""
        return {"guardrails": {}, "bloqueado": False, "guardrail_salida": {}, "plan": {}, "entorno": {},
                "memorias": [], "tool_calls": [], "retrieved_docs": [], "episodios": [], "errores": []}

    def nodo_guardrails_entrada(state: AgentState) -> dict:
        """PII determinista + clasificadores LLM en paralelo sobre el último mensaje del usuario."""
        humano = _ultimo_humano(state["messages"])
        if humano is None:
            return {}
        resultado = evaluar_entrada(str(humano.content), guardrail_llm)
        update = {
            "guardrails": {k: v for k, v in resultado.items() if k != "texto"},
            "bloqueado": resultado["bloqueado"],
        }
        if resultado["texto"] != humano.content:
            # Mismo id: add_messages REEMPLAZA el mensaje original por su versión enmascarada,
            # así la PII no queda en el historial ni llega al planificador.
            update["messages"] = [HumanMessage(content=resultado["texto"], id=humano.id)]
        if resultado["errores"]:
            update["errores"] = state.get("errores", []) + [
                {"nodo": "guardrails_entrada", "tipo": campo, "detalle": det}
                for campo, det in resultado["errores"].items()
            ]
        return update

    def nodo_respuesta_bloqueada(state: AgentState) -> dict:
        motivo = state["guardrails"].get("motivo") or "fuera_de_tema"
        return {"messages": [AIMessage(content=MENSAJES_BLOQUEO[motivo])]}

    def nodo_recordar(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        """Recuperación proactiva: busca recuerdos ANTES de llamar al LLM y observa el entorno."""
        update = {"entorno": estado_entorno()}
        consulta = _ultimo_mensaje_usuario(state["messages"])
        try:
            update["memorias"] = buscar_memorias(store, _user_id(config), consulta)
        except Exception as e:  # sin embeddings el agente sigue funcionando, sin memoria semántica
            update["memorias"] = []
            update["errores"] = state.get("errores", []) + [_error("recordar", e)]
            telemetry.record_error(_thread_id(config), "recordar", e)
        return update

    def nodo_planificar(state: AgentState, config: RunnableConfig) -> dict:
        """Genera el plan priorizado del turno con salida estructurada."""
        system = SystemMessage(content=PLANNER_SYSTEM_PROMPT.format(
            entorno=describir_entorno(state["entorno"]),
            memorias=formatear_memorias(state["memorias"]),
        ))
        try:
            plan = planificador.invoke([system] + recortar_historial(state["messages"]))
            return {"plan": plan.model_dump()}
        except Exception as e:
            # Si el planificador falla, el agente igual puede razonar paso a paso por su cuenta.
            telemetry.record_error(_thread_id(config), "planificar", e)
            return {"plan": {"tipo": "tarea", "motivo": "Planificador no disponible; decide los pasos "
                             "según las reglas.", "pasos": []},
                    "errores": state.get("errores", []) + [_error("planificar", e)]}

    def nodo_agente(state: AgentState, config: RunnableConfig) -> dict:
        """El LLM ejecuta el plan: decide qué herramienta llamar o responde al usuario."""
        system = SystemMessage(content=AGENT_SYSTEM_PROMPT.format(
            plan=formatear_plan(state["plan"]),
            entorno=describir_entorno(state["entorno"]),
            memorias=formatear_memorias(state["memorias"]),
        ))
        try:
            respuesta = llm_con_herramientas.invoke([system] + recortar_historial(state["messages"]))
            if not isinstance(respuesta.content, str):  # Gemini devuelve bloques: se guarda como texto
                respuesta.content = a_texto(respuesta)
            return {"messages": [respuesta]}
        except Exception as e:
            telemetry.record_error(_thread_id(config), "agente", e)
            return {"messages": [AIMessage(content=MENSAJE_ERROR, additional_kwargs={"error": True})],
                    "errores": state.get("errores", []) + [_error("agente", e)]}

    def nodo_herramientas(state: AgentState, config: RunnableConfig, *, store: BaseStore) -> dict:
        """Ejecuta las tools (a mano en vez de ToolNode para guardar trazabilidad)."""
        ultimo = state["messages"][-1]
        mensajes, llamadas, docs, episodios = [], [], [], []
        errores = list(state.get("errores", []))
        for call in ultimo.tool_calls:
            nombre, args = call["name"], call.get("args", {})
            herramienta = herramientas_por_nombre.get(nombre)
            if herramienta is None:
                resultado = ToolMessage(content=f"Error: la herramienta '{nombre}' no existe.",
                                        tool_call_id=call["id"], name=nombre, status="error")
                errores.append({"nodo": "herramientas", "tipo": "HerramientaInexistente", "detalle": nombre})
            else:
                try:
                    resultado = herramienta.invoke({**call, "type": "tool_call"}, config)
                except Exception as e:
                    resultado = ToolMessage(content=f"Error ejecutando {nombre}: {e}",
                                            tool_call_id=call["id"], name=nombre, status="error")
                    errores.append(_error(f"herramientas:{nombre}", e))
                    telemetry.record_error(_thread_id(config), nombre, e)
            mensajes.append(resultado)
            texto = str(resultado.content)
            llamadas.append({"name": nombre, "args": args, "resultado": texto[:300],
                             "rechazado": texto.startswith("Rechazado")})
            docs.extend(getattr(resultado, "artifact", None) or [])

            # Memoria episódica: toda escritura exitosa queda registrada para futuras sesiones.
            exito = not texto.startswith(("Rechazado", "Error"))
            if nombre in HERRAMIENTAS_ESCRITURA and exito:
                episodio = (f"Ejecutó {nombre} con {json.dumps(args, ensure_ascii=False)}. "
                            f"Resultado: {texto.splitlines()[0][:200]}")
                try:
                    guardar_memoria(store, _user_id(config), episodio, tipo="episodica")
                    episodios.append(episodio)
                except Exception as e:
                    errores.append(_error("memoria_episodica", e))
        return {
            "messages": mensajes,
            "tool_calls": state.get("tool_calls", []) + llamadas,
            "retrieved_docs": state.get("retrieved_docs", []) + docs,
            "episodios": state.get("episodios", []) + episodios,
            "errores": errores,
        }

    def nodo_guardrail_salida(state: AgentState) -> dict:
        """Revisa la respuesta final antes de entregarla."""
        ultimo = state["messages"][-1]
        if not isinstance(ultimo, AIMessage) or not isinstance(ultimo.content, str):
            return {}
        texto, hallazgos = revisar_salida(ultimo.content)
        if texto == ultimo.content:
            return {"guardrail_salida": {}}
        return {"messages": [AIMessage(content=texto, id=ultimo.id)], "guardrail_salida": hallazgos}

    # ---------------- aristas ----------------
    def ruta_guardrails(state: AgentState) -> Literal["respuesta_bloqueada", "recordar"]:
        return "respuesta_bloqueada" if state.get("bloqueado") else "recordar"

    def ruta_agente(state: AgentState) -> Literal["herramientas", "guardrail_salida"]:
        ultimo = state["messages"][-1]
        if isinstance(ultimo, AIMessage) and ultimo.tool_calls:
            return "herramientas"
        return "guardrail_salida"

    builder = StateGraph(AgentState)
    builder.add_node("reset", nodo_reset)
    builder.add_node("guardrails_entrada", nodo_guardrails_entrada)
    builder.add_node("respuesta_bloqueada", nodo_respuesta_bloqueada)
    builder.add_node("recordar", nodo_recordar)
    builder.add_node("planificar", nodo_planificar)
    builder.add_node("agente", nodo_agente)
    builder.add_node("herramientas", nodo_herramientas)
    builder.add_node("guardrail_salida", nodo_guardrail_salida)

    builder.add_edge(START, "reset")
    builder.add_edge("reset", "guardrails_entrada")
    builder.add_conditional_edges("guardrails_entrada", ruta_guardrails,
                                  {"respuesta_bloqueada": "respuesta_bloqueada", "recordar": "recordar"})
    builder.add_edge("respuesta_bloqueada", END)
    builder.add_edge("recordar", "planificar")
    builder.add_edge("planificar", "agente")
    builder.add_conditional_edges("agente", ruta_agente,
                                  {"herramientas": "herramientas", "guardrail_salida": "guardrail_salida"})
    builder.add_edge("herramientas", "agente")
    builder.add_edge("guardrail_salida", END)

    return builder.compile(checkpointer=checkpointer or MemorySaver(), store=store)


@lru_cache(maxsize=1)
def get_agente():
    """Agente compilado una sola vez por proceso."""
    return build_graph()


# ==========================================================================
# 5. INVOCACIÓN INSTRUMENTADA
# ==========================================================================
class _ContadorLLM(BaseCallbackHandler):
    """Cuenta las llamadas a modelos de chat del turno (agente, planificador y guardrails)."""

    def __init__(self):
        self.llamadas = 0

    def on_llm_end(self, response, **kwargs):
        self.llamadas += 1


def _total_tokens(uso: dict) -> tuple[int, int]:
    return (sum(u.get("input_tokens", 0) for u in uso.values()),
            sum(u.get("output_tokens", 0) for u in uso.values()))


def _herramientas_del_paso(nodo: str, update: dict) -> list[str]:
    if nodo == "agente":
        return [tc["name"] for m in update.get("messages", []) if isinstance(m, AIMessage)
                for tc in (m.tool_calls or [])]
    if nodo == "herramientas":
        return [m.name for m in update.get("messages", []) if isinstance(m, ToolMessage)]
    return []


def invocar(agente, texto: str, thread_id: str, user_id: str = "anonimo", canal: str = "script") -> dict:
    """Envía un mensaje al agente, mide cada nodo y registra el turno en la observabilidad.

    Devuelve el estado final del turno con una clave extra `metricas` (latencia, tokens, costo...).
    """
    # La PII se enmascara antes de entrar al grafo: así tampoco aparece en la traza raíz de OpenTelemetry.
    entrada, pii = enmascarar_pii(texto)
    config = {
        "configurable": {"thread_id": thread_id, "user_id": user_id},
        "recursion_limit": cfg.RECURSION_LIMIT,
        "callbacks": [contador := _ContadorLLM()],
        "metadata": {"canal": canal},
    }
    pasos, orden, errores_previos = [], 0, 0
    error_grafo = None
    inicio = anterior = time.perf_counter()
    with get_usage_metadata_callback() as uso_cb:
        uso_anterior = {}
        try:
            for chunk in agente.stream({"messages": [HumanMessage(content=entrada)]}, config=config,
                                       stream_mode="updates"):
                ahora = time.perf_counter()
                uso_actual = {m: dict(u) for m, u in uso_cb.usage_metadata.items()}
                p_ant, c_ant = _total_tokens(uso_anterior)
                p_act, c_act = _total_tokens(uso_actual)
                for nodo, update in chunk.items():
                    update = update or {}
                    errores = update.get("errores")
                    nuevo_error = errores is not None and len(errores) > errores_previos
                    if errores is not None:
                        errores_previos = len(errores)
                    pasos.append({
                        "orden": orden, "nodo": nodo, "duracion_ms": int((ahora - anterior) * 1000),
                        "prompt_tokens": p_act - p_ant, "completion_tokens": c_act - c_ant,
                        "herramientas": _herramientas_del_paso(nodo, update),
                        "error": nuevo_error, "detalle": json.dumps(errores[-1], ensure_ascii=False) if nuevo_error else None,
                    })
                    orden += 1
                uso_anterior, anterior = uso_actual, ahora
        except Exception as e:  # error no capturado por ningún nodo (ej. límite de recursión)
            error_grafo = e
            telemetry.record_error(thread_id, "grafo", e)
        uso_final = dict(uso_cb.usage_metadata)

    latencia_ms = int((time.perf_counter() - inicio) * 1000)
    estado = agente.get_state({"configurable": {"thread_id": thread_id}}).values
    errores = list(estado.get("errores", []))
    if error_grafo is not None:
        errores.append(_error("grafo", error_grafo))
    ultimo = estado.get("messages", [])[-1] if estado.get("messages") else None
    salida = a_texto(ultimo) if isinstance(ultimo, AIMessage) and error_grafo is None else MENSAJE_ERROR
    guardrails = estado.get("guardrails", {})
    prompt_tokens, completion_tokens = _total_tokens(uso_final)

    metricas = {
        "id": uuid.uuid4().hex,
        "fecha": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "canal": canal, "thread_id": thread_id, "user_id": user_id,
        "entrada": entrada, "salida": str(salida),
        "latencia_ms": latencia_ms, "n_pasos": len(pasos), "n_llamadas_llm": contador.llamadas,
        "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
        "costo_usd": calcular_costo(uso_final), "uso_por_modelo": uso_final,
        "herramientas": [c["name"] for c in estado.get("tool_calls", [])],
        "n_rechazos": sum(c.get("rechazado", False) for c in estado.get("tool_calls", [])),
        "plan_tipo": (estado.get("plan") or {}).get("tipo"),
        "n_pasos_plan": len((estado.get("plan") or {}).get("pasos", [])),
        "bloqueado": bool(estado.get("bloqueado")), "motivo_bloqueo": guardrails.get("motivo"),
        "pii": {**guardrails.get("pii", {}), **pii},
        "error": bool(errores), "detalle_error": json.dumps(errores, ensure_ascii=False)[:1000] if errores else "",
    }
    try:
        registrar_turno(metricas, pasos)
    except Exception as e:  # la observabilidad nunca debe botar al agente
        print(f"⚠️ No se pudo registrar el turno: {e}")
    telemetry.record_turno(metricas)

    if error_grafo is not None:
        raise error_grafo
    return {**estado, "metricas": {**metricas, "pasos": pasos}}
