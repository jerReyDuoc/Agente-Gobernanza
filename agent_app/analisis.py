"""Análisis de los registros de ejecución (turnos y pasos) para encontrar fallas y cuellos de botella.

    python -m agent_app.analisis                    # todos los turnos
    python -m agent_app.analisis --canal streamlit  # solo uso real (excluye la evaluación)

Genera `reports/analisis_logs_<fecha>.md` con:
1. Resumen general (turnos, latencia, tokens, costo, errores, bloqueos).
2. Latencia por nodo: promedio, p50, p95, máximo y % del tiempo total -> cuello de botella.
3. Tokens por nodo: qué componente consume más recursos.
4. Anomalías: turnos con latencia sobre el p95, consumo de tokens sobre el p95 y exceso de pasos.
5. Errores: tasa y detalle por nodo y tipo.
6. Herramientas: frecuencia de uso y tasa de rechazo de las validaciones.
7. Guardrails: tasa de bloqueo por motivo y PII enmascarada.

Las secciones entregan datos y señales; la interpretación y las recomendaciones las hace el equipo.
"""

import argparse
import json
import os
from collections import Counter
from datetime import datetime

import pandas as pd

from agent_app import config
from agent_app.observabilidad import cargar_dataframes

REPORTS_DIR = os.path.join(config.PROJECT_ROOT, "reports")


def _tabla(df) -> str:
    """DataFrame -> tabla markdown (sin depender de tabulate)."""
    if df is None or df.empty:
        return "_(sin datos)_\n"
    cols = list(df.columns)
    lineas = ["| " + " | ".join(str(c) for c in cols) + " |", "|" + "---|" * len(cols)]
    for _, fila in df.iterrows():
        lineas.append("| " + " | ".join(str(fila[c]) for c in cols) + " |")
    return "\n".join(lineas) + "\n"


def analizar(canal: str | None = None) -> str:
    turnos, pasos = cargar_dataframes()
    if canal and not turnos.empty:
        turnos = turnos[turnos["canal"] == canal]
        pasos = pasos[pasos["turno_id"].isin(turnos["id"])]
    if turnos.empty:
        return "# Análisis de logs\n\nNo hay turnos registrados todavía.\n"

    md = [f"# Análisis de logs del agente\n",
          f"Generado: {datetime.now():%Y-%m-%d %H:%M} · Filtro de canal: {canal or 'todos'} · "
          f"Período: {turnos['fecha'].min():%Y-%m-%d %H:%M} a {turnos['fecha'].max():%Y-%m-%d %H:%M}\n"]

    # 1. Resumen
    lat = turnos["latencia_ms"]
    md.append("## 1. Resumen general\n")
    md.append(_tabla(pd.DataFrame([{
        "turnos": len(turnos), "sesiones": turnos["thread_id"].nunique(),
        "latencia media (s)": round(lat.mean() / 1000, 2), "p50 (s)": round(lat.quantile(.5) / 1000, 2),
        "p95 (s)": round(lat.quantile(.95) / 1000, 2), "máx (s)": round(lat.max() / 1000, 2),
        "tokens medios": int(turnos["total_tokens"].mean()), "llamadas LLM medias": round(turnos["n_llamadas_llm"].mean(), 1),
        "costo total (USD)": round(turnos["costo_usd"].sum(), 5),
        "tasa de errores": f"{turnos['error'].mean():.1%}", "tasa de bloqueo": f"{turnos['bloqueado'].mean():.1%}",
    }])))

    # 2. Latencia por nodo
    md.append("\n## 2. Latencia por nodo (cuello de botella)\n")
    total_ms = pasos["duracion_ms"].sum() or 1
    por_nodo = (pasos.groupby("nodo")["duracion_ms"]
                .agg(ejecuciones="count", media_ms="mean", p50_ms=lambda s: s.quantile(.5),
                     p95_ms=lambda s: s.quantile(.95), max_ms="max", total_ms="sum")
                .sort_values("total_ms", ascending=False))
    por_nodo["% del tiempo"] = (100 * por_nodo["total_ms"] / total_ms).round(1)
    por_nodo = por_nodo.round(0).astype({"ejecuciones": int}).reset_index()
    md.append(_tabla(por_nodo))
    cuello = por_nodo.iloc[0]
    md.append(f"\n**Señal:** el nodo `{cuello['nodo']}` concentra el {cuello['% del tiempo']}% del tiempo de "
              f"ejecución (p95 = {cuello['p95_ms'] / 1000:.1f} s por ejecución).\n")

    # 3. Tokens por nodo
    md.append("\n## 3. Uso de tokens por nodo\n")
    pasos["tokens"] = pasos["prompt_tokens"] + pasos["completion_tokens"]
    tok = (pasos[pasos["tokens"] > 0].groupby("nodo")
           .agg(llamadas=("tokens", "count"), entrada_media=("prompt_tokens", "mean"),
                salida_media=("completion_tokens", "mean"), tokens_totales=("tokens", "sum"))
           .sort_values("tokens_totales", ascending=False).round(0).reset_index())
    if not tok.empty:
        tok["% de tokens"] = (100 * tok["tokens_totales"] / tok["tokens_totales"].sum()).round(1)
    md.append(_tabla(tok))

    # 4. Anomalías
    md.append("\n## 4. Anomalías\n")
    p95_lat, p95_tok = lat.quantile(.95), turnos["total_tokens"].quantile(.95)
    umbral_pasos = turnos["n_pasos"].mean() + 2 * turnos["n_pasos"].std(ddof=0)
    lentos = turnos[turnos["latencia_ms"] > p95_lat]
    md.append(f"### Picos de latencia (> p95 = {p95_lat / 1000:.1f} s): {len(lentos)} turnos\n")
    filas = []
    for _, t in lentos.sort_values("latencia_ms", ascending=False).head(10).iterrows():
        sus_pasos = pasos[pasos["turno_id"] == t["id"]]
        peor = sus_pasos.loc[sus_pasos["duracion_ms"].idxmax()] if not sus_pasos.empty else None
        filas.append({"fecha": t["fecha"].strftime("%m-%d %H:%M"), "entrada": t["entrada"][:60],
                      "latencia (s)": round(t["latencia_ms"] / 1000, 1),
                      "nodo más lento": f"{peor['nodo']} ({peor['duracion_ms'] / 1000:.1f}s)" if peor is not None else "-",
                      "pasos": t["n_pasos"], "herramientas": ", ".join(t["herramientas"])})
    md.append(_tabla(pd.DataFrame(filas)))
    gastadores = turnos[turnos["total_tokens"] > p95_tok]
    md.append(f"\n### Consumo de tokens alto (> p95 = {int(p95_tok)} tokens): {len(gastadores)} turnos\n")
    md.append(_tabla(gastadores[["entrada", "total_tokens", "n_llamadas_llm", "n_pasos"]]
                     .assign(entrada=lambda d: d["entrada"].str[:60]).head(10)))
    muchos = turnos[turnos["n_pasos"] > umbral_pasos]
    md.append(f"\n### Exceso de pasos (> media + 2σ = {umbral_pasos:.1f}): {len(muchos)} turnos\n")
    md.append(_tabla(muchos[["entrada", "n_pasos", "n_llamadas_llm"]].assign(entrada=lambda d: d["entrada"].str[:60]).head(10)))

    # 5. Errores
    md.append("\n## 5. Errores\n")
    errores = []
    for _, t in turnos[turnos["error"] == 1].iterrows():
        for e in json.loads(t["detalle_error"] or "[]"):
            errores.append((e.get("nodo", "?"), e.get("tipo", "?")))
    md.append(f"Turnos con error: {int(turnos['error'].sum())} de {len(turnos)} ({turnos['error'].mean():.1%}).\n")
    if errores:
        conteo = Counter(errores)
        md.append(_tabla(pd.DataFrame(
            [{"nodo": n, "tipo": t, "ocurrencias": c} for (n, t), c in conteo.most_common()])))

    # 6. Herramientas
    md.append("\n## 6. Herramientas\n")
    uso = Counter(h for hs in turnos["herramientas"] for h in hs)
    rech = turnos["n_rechazos"].sum()
    md.append(_tabla(pd.DataFrame([{"herramienta": h, "llamadas": c} for h, c in uso.most_common()])))
    md.append(f"\nValidaciones rechazadas (\"Rechazado:\"): {int(rech)} de {sum(uso.values())} llamadas.\n")

    # 7. Guardrails
    md.append("\n## 7. Guardrails y privacidad\n")
    motivos = turnos[turnos["bloqueado"] == 1]["motivo_bloqueo"].value_counts()
    md.append(_tabla(motivos.rename_axis("motivo").reset_index(name="turnos bloqueados")))
    pii = Counter()
    for d in turnos["pii"]:
        pii.update(d)
    md.append(f"\nPII enmascarada antes de llegar a los modelos: {dict(pii) or 'ninguna'}.\n")
    return "\n".join(md)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--canal", help="streamlit | evaluacion | script")
    args = parser.parse_args()
    reporte = analizar(args.canal)
    os.makedirs(REPORTS_DIR, exist_ok=True)
    path = os.path.join(REPORTS_DIR, f"analisis_logs_{datetime.now():%Y%m%d_%H%M%S}.md")
    with open(path, "w", encoding="utf-8") as f:
        f.write(reporte)
    print(reporte)
    print(f"\nReporte guardado en {os.path.relpath(path)}")


if __name__ == "__main__":
    main()
