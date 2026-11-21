import json
import os
import uuid

import streamlit as st
import streamlit.components.v1 as components

from agent_app import config
from agent_app.agent import build_graph, invocar
from agent_app.memoria import listar_memorias
from agent_app.tools import describir_entorno, estado_entorno

# ==========================================
# 1. CONFIGURACIÓN DE LA PÁGINA
# ==========================================
st.set_page_config(page_title="Agente de Gobernanza IA", page_icon="🛡️", layout="wide")
st.title("🛡️ Agente de Gobernanza de Datos e IA")
st.caption("Ley 21.719 de Protección de Datos Personales · ISO/IEC 42001")


@st.cache_resource(show_spinner="Cargando agente, memoria de largo plazo e índice normativo...")
def cargar_agente():
    """El grafo se compila una sola vez por proceso (comparte checkpointer y store)."""
    return build_graph()


faltantes = [v for v in ("GROQ_API_KEY", "GOOGLE_API_KEY") if not os.getenv(v)]
if faltantes:
    st.error(f"Faltan variables en el archivo .env: {', '.join(faltantes)}. Revisa el README.")
    st.stop()
if not os.path.exists(config.VECTORSTORE_PATH):
    st.warning("No existe el índice normativo. Ejecuta `python -m agent_app.ingest` antes de consultar la ley.")

agente = cargar_agente()

# ==========================================
# 2. SESIÓN: usuario (memoria de largo plazo) e hilo (memoria de corto plazo)
# ==========================================
if "thread_id" not in st.session_state:
    st.session_state.thread_id = str(uuid.uuid4())
if "messages" not in st.session_state:
    st.session_state.messages = []

with st.sidebar:
    st.header("👤 Sesión")
    user_id = st.text_input("Usuario (namespace de memoria)", value="oficial-privacidad")
    st.caption(f"Hilo actual: `{st.session_state.thread_id[:8]}`")
    if st.button("🆕 Nueva conversación", help="Nuevo thread_id: se borra la memoria de corto plazo, "
                                              "pero el agente conserva la de largo plazo."):
        st.session_state.thread_id = str(uuid.uuid4())
        st.session_state.messages = []
        st.rerun()

    st.header("🌐 Estado del entorno")
    st.markdown(describir_entorno(estado_entorno()))

    st.header("🧠 Memoria de largo plazo")
    memorias = listar_memorias(user_id)
    if not memorias:
        st.caption("Sin recuerdos aún. Prueba: *\"Recuerda que la empresa se llama Retail Andes SpA\"*")
    for m in memorias[:15]:
        icono = "📌" if m["tipo"] == "semantica" else "🕑"
        st.markdown(f"{icono} **{m['tipo']}** · {m['fecha']}  \n{m['contenido'][:160]}")


# ==========================================
# 3. HISTORIAL Y TRAZABILIDAD
# ==========================================
def mostrar_traza(traza: dict):
    """Panel con lo que hizo el agente en el turno: plan, herramientas, fuentes y memoria."""
    with st.expander("🔎 Trazabilidad del turno"):
        g = traza.get("guardrails") or {}
        if g.get("bloqueado"):
            st.markdown(f"**🛡️ Bloqueado por guardrail:** `{g.get('motivo')}` (no se llamó al planificador ni a herramientas)")
        if g.get("pii"):
            st.markdown(f"**🔒 Datos enmascarados antes de enviarlos a los modelos:** {g['pii']}")
        plan = traza.get("plan") or {}
        st.markdown(f"**Plan** ({plan.get('tipo', '-')}): {plan.get('motivo', '-')}")
        for p in plan.get("pasos", []):
            st.markdown(f"{p['orden']}. `[{p['prioridad']}]` {p['accion']} → `{p['herramienta']}`")
        if traza.get("tool_calls"):
            st.markdown("**Herramientas ejecutadas**")
            for c in traza["tool_calls"]:
                st.markdown(f"- `{c['name']}` {json.dumps(c['args'], ensure_ascii=False)}  \n  ↳ {c['resultado'][:200]}")
        if traza.get("fuentes"):
            st.markdown("**Fuentes normativas recuperadas (RAG)**")
            for f in traza["fuentes"]:
                st.markdown(f"- {f}")
        if traza.get("memorias"):
            st.markdown("**Memorias recuperadas**")
            for m in traza["memorias"]:
                st.markdown(f"- [{m['tipo']}] {m['contenido'][:160]}")
        if traza.get("episodios"):
            st.markdown("**Nuevos recuerdos episódicos**")
            for e in traza["episodios"]:
                st.markdown(f"- {e[:200]}")
        if traza.get("pasos"):
            st.markdown("**Tiempo por nodo**")
            st.markdown(" · ".join(f"`{p['nodo']}` {p['duracion_ms'] / 1000:.2f}s" for p in traza["pasos"]))


def mostrar_mensaje(mensaje: dict):
    with st.chat_message(mensaje["role"]):
        st.markdown(mensaje["content"])
        if mensaje.get("html"):
            components.html(mensaje["html"], height=450, scrolling=True)
        if mensaje.get("traza"):
            m = mensaje["traza"].get("metricas")
            if m:
                st.caption(f"⏱️ {m['latencia_ms'] / 1000:.1f} s · 🔢 {m['prompt_tokens']:,} tokens de entrada / "
                           f"{m['completion_tokens']:,} de salida · 🤖 {m['n_llamadas_llm']} llamadas LLM · "
                           f"💲 {m['costo_usd']:.5f} USD")
            mostrar_traza(mensaje["traza"])


for mensaje in st.session_state.messages:
    mostrar_mensaje(mensaje)

# ==========================================
# 4. ENTRADA DEL USUARIO Y RESPUESTA
# ==========================================
if prompt := st.chat_input("Ej: Registra una supresión para el titular 5 y genera su consentimiento..."):
    usuario = {"role": "user", "content": prompt}
    st.session_state.messages.append(usuario)
    mostrar_mensaje(usuario)

    with st.spinner("El agente está planificando y usando herramientas..."):
        try:
            estado = invocar(agente, prompt, st.session_state.thread_id, user_id, canal="streamlit")
            texto = estado["metricas"]["salida"]  # ya normalizado a texto (Gemini devuelve bloques)
            traza = {
                "plan": estado.get("plan"),
                "tool_calls": estado.get("tool_calls", []),
                "fuentes": sorted({f"{d['fuente']} — {d['seccion']}" for d in estado.get("retrieved_docs", [])}),
                "memorias": estado.get("memorias", []),
                "episodios": estado.get("episodios", []),
                "guardrails": {**estado.get("guardrails", {}), "pii": estado["metricas"]["pii"]},
                "metricas": {k: estado["metricas"][k] for k in ("latencia_ms", "prompt_tokens", "completion_tokens",
                                                                "n_llamadas_llm", "costo_usd")},
                "pasos": estado["metricas"]["pasos"],
            }
        except Exception as e:
            texto, traza = f"⚠️ Ocurrió un error al ejecutar el agente: {e}", None

    # Si la respuesta trae un documento HTML, se separa para renderizarlo.
    html_doc = None
    if "```html" in texto:
        explicacion, resto = texto.split("```html", 1)
        html_doc = resto.split("```", 1)[0].strip()
        texto = explicacion + resto.split("```", 1)[1] if "```" in resto else explicacion

    respuesta = {"role": "assistant", "content": texto, "html": html_doc, "traza": traza}
    st.session_state.messages.append(respuesta)
    mostrar_mensaje(respuesta)
    st.rerun()  # refresca la barra lateral (entorno y memorias)
