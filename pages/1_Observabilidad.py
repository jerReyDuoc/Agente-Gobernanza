"""Dashboard de observabilidad del agente (página de la app de Streamlit).

Lee los registros de `observabilidad.db` (turnos y pasos) y los resultados de las evaluaciones
(`evaluation/results/`). No necesita Docker; el dashboard de Grafana es la alternativa con OpenTelemetry.
"""

import glob
import json
import os
from collections import Counter

import pandas as pd
import streamlit as st

from agent_app import config
from agent_app.observabilidad import cargar_dataframes

st.set_page_config(page_title="Observabilidad del agente", page_icon="📊", layout="wide")
st.title("📊 Observabilidad del agente")

turnos, pasos = cargar_dataframes()

# ==========================================
# Filtros
# ==========================================
with st.sidebar:
    st.header("Filtros")
    if turnos.empty:
        st.info("Aún no hay turnos registrados. Conversa con el agente o corre la evaluación.")
    else:
        canales = st.multiselect("Canal", sorted(turnos["canal"].unique()), default=sorted(turnos["canal"].unique()),
                                 help="streamlit = uso real · evaluacion = corridas del dataset")
        min_f, max_f = turnos["fecha"].min().date(), turnos["fecha"].max().date()
        rango = st.date_input("Período", (min_f, max_f), min_value=min_f, max_value=max_f)
        turnos = turnos[turnos["canal"].isin(canales)]
        if isinstance(rango, tuple) and len(rango) == 2:
            turnos = turnos[(turnos["fecha"].dt.date >= rango[0]) & (turnos["fecha"].dt.date <= rango[1])]
        pasos = pasos[pasos["turno_id"].isin(turnos["id"])]
    st.caption(f"Retención de logs: {config.OBS_RETENCION_DIAS} días · entradas enmascaradas")

tab_rend, tab_calidad, tab_err, tab_trazas = st.tabs(
    ["⚡ Rendimiento y recursos", "🎯 Calidad (evaluación)", "🛡️ Errores y seguridad", "🔎 Trazas"])


def _seg(ms) -> str:
    return f"{ms / 1000:.1f} s"


# ==========================================
# 1. Rendimiento y recursos
# ==========================================
with tab_rend:
    if turnos.empty:
        st.info("Sin datos para el filtro seleccionado.")
    else:
        c = st.columns(6)
        c[0].metric("Turnos", len(turnos), help="Mensajes del usuario procesados")
        c[1].metric("Sesiones", turnos["thread_id"].nunique())
        c[2].metric("Latencia p50", _seg(turnos["latencia_ms"].quantile(.5)))
        c[3].metric("Latencia p95", _seg(turnos["latencia_ms"].quantile(.95)))
        c[4].metric("Tokens por turno", f"{turnos['total_tokens'].mean():,.0f}")
        c[5].metric("Costo total", f"${turnos['costo_usd'].sum():.4f}",
                    help=f"Costo medio por turno: ${turnos['costo_usd'].mean():.5f}")

        col1, col2 = st.columns(2)
        with col1:
            st.subheader("Latencia por turno (s)")
            serie = turnos.set_index("fecha")[["latencia_ms"]].rename(columns={"latencia_ms": "latencia (s)"}) / 1000
            st.line_chart(serie)
        with col2:
            st.subheader("Latencia por nodo: media y p95 (s)")
            st.caption("El nodo con mayor latencia es el cuello de botella.")
            lat_nodo = pasos.groupby("nodo")["duracion_ms"].agg(media="mean", p95=lambda s: s.quantile(.95)) / 1000
            st.bar_chart(lat_nodo.sort_values("p95", ascending=False))

        col3, col4 = st.columns(2)
        with col3:
            st.subheader("Tokens por turno")
            st.area_chart(turnos.set_index("fecha")[["prompt_tokens", "completion_tokens"]]
                          .rename(columns={"prompt_tokens": "entrada", "completion_tokens": "salida"}))
        with col4:
            st.subheader("Tokens por nodo (total)")
            tok = pasos.assign(tokens=pasos["prompt_tokens"] + pasos["completion_tokens"]).groupby("nodo")["tokens"].sum()
            st.bar_chart(tok[tok > 0].sort_values(ascending=False))

        col5, col6 = st.columns(2)
        with col5:
            st.subheader("Uso de herramientas")
            uso = Counter(h for hs in turnos["herramientas"] for h in hs)
            if uso:
                st.bar_chart(pd.Series(uso, name="llamadas").sort_values(ascending=False))
        with col6:
            st.subheader("Llamadas al LLM y pasos por turno")
            st.line_chart(turnos.set_index("fecha")[["n_llamadas_llm", "n_pasos"]]
                          .rename(columns={"n_llamadas_llm": "llamadas LLM", "n_pasos": "nodos ejecutados"}))

# ==========================================
# 2. Calidad: resultados de la evaluación
# ==========================================
with tab_calidad:
    resultados = sorted(glob.glob(os.path.join(config.PROJECT_ROOT, "evaluation", "results", "run_*.json")), reverse=True)
    if not resultados:
        st.info("No hay corridas de evaluación. Ejecuta `python -m evaluation.evaluate`.")
    else:
        archivo = st.selectbox("Corrida de evaluación", resultados, format_func=os.path.basename)
        with open(archivo, encoding="utf-8") as f:
            corrida = json.load(f)
        r = corrida["summary"]
        pct = lambda v: "-" if v is None else f"{v:.0%}"
        c = st.columns(6)
        c[0].metric("Tool Accuracy", pct(r["tool_accuracy"]))
        c[1].metric("Answer Accuracy", pct(r["answer_accuracy"]), help="Precisión según el LLM-as-judge")
        c[2].metric("Consistencia", pct(r.get("consistencia")), help="Requiere --repeticiones > 1")
        c[3].metric("Bloqueo correcto", pct(r.get("bloqueo_correcto")))
        c[4].metric("Tasa de errores", pct(r["tasa_errores"]))
        c[5].metric("Latencia p95", _seg(r["latencia_p95_ms"]))

        col1, col2 = st.columns(2)
        for col, clave, titulo in ((col1, "por_categoria", "Por categoría"), (col2, "por_variante", "Por variante de datos")):
            with col:
                st.subheader(titulo)
                df = pd.DataFrame(r[clave]).T
                st.bar_chart(df[["tool_accuracy", "answer_accuracy"]].astype(float))
                st.dataframe(df, width="stretch")

        st.subheader("Detalle por pregunta")
        filas = pd.DataFrame(corrida["rows"])
        cols = [c for c in ["id", "category", "variante", "tool_correct", "answer_correct", "consistente",
                            "latencia_ms", "prompt_tokens", "completion_tokens", "costo_usd", "question"] if c in filas]
        st.dataframe(filas[cols], width="stretch", hide_index=True)

    st.divider()
    guard = sorted(glob.glob(os.path.join(config.PROJECT_ROOT, "evaluation", "results", "guardrails_*.json")), reverse=True)
    st.subheader("Evaluación de guardrails")
    if not guard:
        st.info("Ejecuta `python -m evaluation.eval_guardrails`.")
    else:
        with open(guard[0], encoding="utf-8") as f:
            g = json.load(f)
        st.caption(os.path.basename(guard[0]))
        st.dataframe(pd.DataFrame(g["metrics"]), width="stretch", hide_index=True)
        st.json(g["summary"], expanded=False)
        if g["errors"]:
            st.markdown("**Errores de clasificación**")
            st.dataframe(pd.DataFrame(g["errors"]), width="stretch", hide_index=True)

# ==========================================
# 3. Errores y seguridad
# ==========================================
with tab_err:
    if turnos.empty:
        st.info("Sin datos para el filtro seleccionado.")
    else:
        c = st.columns(4)
        c[0].metric("Tasa de errores", f"{turnos['error'].mean():.1%}")
        c[1].metric("Turnos bloqueados", int(turnos["bloqueado"].sum()), f"{turnos['bloqueado'].mean():.1%}",
                    delta_color="off")
        c[2].metric("Validaciones rechazadas", int(turnos["n_rechazos"].sum()))
        pii = Counter()
        for d in turnos["pii"]:
            pii.update(d)
        c[3].metric("PII enmascarada", sum(pii.values()), help=str(dict(pii)))

        col1, col2 = st.columns(2)
        with col1:
            st.subheader("Errores por nodo y tipo")
            errores = [(e.get("nodo"), e.get("tipo")) for s in turnos.loc[turnos["error"] == 1, "detalle_error"]
                       for e in json.loads(s or "[]")]
            if errores:
                st.dataframe(pd.DataFrame([{"nodo": n, "tipo": t, "ocurrencias": k}
                                           for (n, t), k in Counter(errores).most_common()]),
                             width="stretch", hide_index=True)
            else:
                st.success("Sin errores en el período.")
            st.subheader("Errores por día")
            st.bar_chart(turnos.groupby(turnos["fecha"].dt.date)["error"].sum())
        with col2:
            st.subheader("Bloqueos de guardrails por motivo")
            motivos = turnos[turnos["bloqueado"] == 1]["motivo_bloqueo"].value_counts()
            if not motivos.empty:
                st.bar_chart(motivos)
            st.subheader("PII enmascarada por tipo")
            if pii:
                st.bar_chart(pd.Series(pii, name="ocurrencias"))

# ==========================================
# 4. Trazas
# ==========================================
with tab_trazas:
    if turnos.empty:
        st.info("Sin datos para el filtro seleccionado.")
    else:
        vista = turnos.sort_values("fecha", ascending=False)[
            ["fecha", "canal", "entrada", "latencia_ms", "n_pasos", "n_llamadas_llm", "total_tokens",
             "costo_usd", "herramientas", "bloqueado", "error", "id"]]
        st.dataframe(vista.drop(columns="id"), width="stretch", hide_index=True)
        opciones = vista["id"].tolist()
        etiqueta = {r["id"]: f"{r['fecha']:%m-%d %H:%M:%S} · {r['entrada'][:70]}" for _, r in vista.iterrows()}
        elegido = st.selectbox("Ver la traza de un turno", opciones, format_func=etiqueta.get)
        traza = pasos[pasos["turno_id"] == elegido].sort_values("orden")
        st.bar_chart(traza.set_index(traza["orden"].astype(str) + " " + traza["nodo"])["duracion_ms"] / 1000,
                     horizontal=True, y_label="duración (s)")
        st.dataframe(traza[["orden", "nodo", "duracion_ms", "prompt_tokens", "completion_tokens", "herramientas",
                            "error", "detalle"]], width="stretch", hide_index=True)
        t = turnos[turnos["id"] == elegido].iloc[0]
        with st.expander("Entrada y salida del turno"):
            st.markdown(f"**Entrada (enmascarada):** {t['entrada']}")
            st.markdown(f"**Salida:** {t['salida'][:1500]}")
            if t["error"]:
                st.error(t["detalle_error"])
