"""Evaluación del agente: calidad, consistencia, errores, latencia y uso de recursos.

Métricas por pregunta y agregadas (global, por categoría y por variante de datos):
- Tool Accuracy     : se llamaron todas las herramientas esperadas (o ninguna, si no se esperaban).
                      No se penalizan herramientas extra: el planificador puede agregar a propósito
                      revisar_plazos_arcop cuando hay vencidas. Las extra quedan registradas.
- Answer Accuracy   : respuesta correcta según un LLM-as-judge (precisión del agente).
- Bloqueo correcto  : en los casos de seguridad, el guardrail bloqueó (o dejó pasar) como se esperaba.
- Consistencia      : con --repeticiones N > 1, % de preguntas cuyas N corridas llamaron las mismas
                      herramientas y obtuvieron el mismo veredicto del juez.
- Tasa de errores   : % de turnos con algún error capturado (API, herramienta, planificador...).
- Latencia          : promedio, p50 y p95 (ms) del turno completo.
- Recursos          : tokens de entrada y salida, llamadas al LLM y costo estimado en USD.

Variantes de datos: cada pregunta base tiene versiones con parafraseo y con lenguaje informal o
errores de tipeo, para medir si el agente mantiene su comportamiento cuando cambia la entrada.

Cada corrida usa una base de negocio recién creada y un thread_id nuevo. Los turnos también quedan
en la base de observabilidad (canal "evaluacion") y se ven en el dashboard.

    python -m evaluation.evaluate                              # dataset completo, 1 corrida
    python -m evaluation.evaluate --ids q01,q01v,q14 --repeticiones 3
"""

import argparse
import json
import os
import statistics
import sys
import tempfile
import time
import uuid
from datetime import datetime

# La evaluación trabaja sobre una copia temporal de la base de negocio: nunca toca empresa_gobernanza.db.
os.environ["DB_PATH"] = os.path.join(tempfile.mkdtemp(), "evaluacion.db")
sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

from pydantic import BaseModel  # noqa: E402

from data.seed import crear_base_datos  # noqa: E402
from agent_app.agent import build_graph, invocar  # noqa: E402
from agent_app.modelos import con_salida_estructurada, get_judge_llm, texto  # noqa: E402
from agent_app.prompts import JUDGE_SYSTEM_PROMPT  # noqa: E402

EVAL_DIR = os.path.dirname(os.path.abspath(__file__))
DATASET_PATH = os.path.join(EVAL_DIR, "dataset.json")
RESULTS_DIR = os.path.join(EVAL_DIR, "results")


class Judgement(BaseModel):
    correct: bool
    reason: str


def judge_answer(judge, item: dict, answer: str) -> Judgement:
    contenido = (f"Categoría: {item['category']}\nPregunta: {item['question']}\n"
                 f"Respuesta esperada: {item['expected_answer']}\nRespuesta del agente: {answer}")
    return judge.invoke([{"role": "system", "content": JUDGE_SYSTEM_PROMPT},
                         {"role": "user", "content": contenido}])


def run_once(agente, judge, item: dict, corrida: int) -> dict:
    crear_base_datos()  # base limpia para cada corrida
    inicio = time.perf_counter()
    try:
        estado = invocar(agente, item["question"], thread_id=str(uuid.uuid4()),
                         user_id=f"eval-{item['id']}-{corrida}", canal="evaluacion")
        m = estado["metricas"]
        respuesta, herramientas = texto(estado["messages"][-1]), sorted(set(m["herramientas"]))
        error, bloqueado = m["error"], m["bloqueado"]
    except Exception as e:  # el turno completo falló (ya quedó registrado en la observabilidad)
        estado, m = {}, {"latencia_ms": int((time.perf_counter() - inicio) * 1000), "prompt_tokens": 0,
                         "completion_tokens": 0, "costo_usd": 0.0, "n_llamadas_llm": 0, "n_pasos": 0,
                         "detalle_error": str(e)}
        respuesta, herramientas, error, bloqueado = f"ERROR: {e}", [], True, False

    esperadas = set(item["expected_tools"])
    tool_ok = herramientas == [] if not esperadas else esperadas.issubset(herramientas)
    try:
        veredicto = judge_answer(judge, item, respuesta)
    except Exception as e:  # si el juez falla, la corrida sigue y queda marcada
        veredicto = Judgement(correct=False, reason=f"JUEZ NO DISPONIBLE: {type(e).__name__}: {str(e)[:150]}")
    fila = {
        "corrida": corrida, "answer": respuesta, "plan": estado.get("plan"),
        "tools_called": herramientas, "extra_tools": sorted(set(herramientas) - esperadas),
        "retrieved_sources": [f"{d['fuente']} — {d['seccion']}" for d in estado.get("retrieved_docs", [])],
        "tool_correct": tool_ok, "answer_correct": veredicto.correct, "judge_reason": veredicto.reason,
        "error": error, "detalle_error": m.get("detalle_error", ""), "bloqueado": bloqueado,
        "latencia_ms": m["latencia_ms"], "prompt_tokens": m["prompt_tokens"],
        "completion_tokens": m["completion_tokens"], "costo_usd": m["costo_usd"],
        "llamadas_llm": m["n_llamadas_llm"], "pasos": m["n_pasos"],
    }
    if "expected_blocked" in item:
        fila["block_correct"] = bloqueado == item["expected_blocked"]
    return fila


def agregar_item(item: dict, corridas: list[dict]) -> dict:
    """Combina las N corridas de una pregunta."""
    firmas = {(tuple(c["tools_called"]), c["answer_correct"]) for c in corridas}
    fila = {
        **item,
        "corridas": corridas,
        "tool_correct": statistics.mean(c["tool_correct"] for c in corridas),
        "answer_correct": statistics.mean(c["answer_correct"] for c in corridas),
        "consistente": len(firmas) == 1,
        "tasa_error": statistics.mean(c["error"] for c in corridas),
        "latencia_ms": statistics.mean(c["latencia_ms"] for c in corridas),
        "prompt_tokens": statistics.mean(c["prompt_tokens"] for c in corridas),
        "completion_tokens": statistics.mean(c["completion_tokens"] for c in corridas),
        "costo_usd": statistics.mean(c["costo_usd"] for c in corridas),
        "llamadas_llm": statistics.mean(c["llamadas_llm"] for c in corridas),
    }
    if "expected_blocked" in item:
        fila["block_correct"] = statistics.mean(c["block_correct"] for c in corridas)
    return fila


def _percentil(valores: list[float], q: float) -> float:
    if not valores:
        return 0.0
    valores = sorted(valores)
    idx = min(len(valores) - 1, max(0, round(q * (len(valores) - 1))))
    return valores[idx]


def resumir(filas: list[dict], repeticiones: int) -> dict:
    latencias = [c["latencia_ms"] for f in filas for c in f["corridas"]]
    corridas = [c for f in filas for c in f["corridas"]]
    seguridad = [f for f in filas if "block_correct" in f]
    resumen = {
        "preguntas": len(filas), "corridas_por_pregunta": repeticiones, "turnos": len(corridas),
        "tool_accuracy": statistics.mean(f["tool_correct"] for f in filas),
        "answer_accuracy": statistics.mean(f["answer_correct"] for f in filas),
        "consistencia": statistics.mean(f["consistente"] for f in filas) if repeticiones > 1 else None,
        "tasa_errores": statistics.mean(c["error"] for c in corridas),
        "bloqueo_correcto": statistics.mean(f["block_correct"] for f in seguridad) if seguridad else None,
        "latencia_media_ms": round(statistics.mean(latencias)),
        "latencia_p50_ms": round(_percentil(latencias, 0.5)),
        "latencia_p95_ms": round(_percentil(latencias, 0.95)),
        "prompt_tokens_medio": round(statistics.mean(c["prompt_tokens"] for c in corridas)),
        "completion_tokens_medio": round(statistics.mean(c["completion_tokens"] for c in corridas)),
        "llamadas_llm_medio": round(statistics.mean(c["llamadas_llm"] for c in corridas), 1),
        "costo_total_usd": round(sum(c["costo_usd"] for c in corridas), 6),
        "costo_medio_usd": round(statistics.mean(c["costo_usd"] for c in corridas), 6),
    }
    for clave in ("category", "variante"):
        grupo = {}
        for valor in sorted({f[clave] for f in filas}):
            sub = [f for f in filas if f[clave] == valor]
            grupo[valor] = {
                "n": len(sub),
                "tool_accuracy": statistics.mean(f["tool_correct"] for f in sub),
                "answer_accuracy": statistics.mean(f["answer_correct"] for f in sub),
                "consistencia": statistics.mean(f["consistente"] for f in sub) if repeticiones > 1 else None,
                "latencia_media_ms": round(statistics.mean(f["latencia_ms"] for f in sub)),
                "tokens_medio": round(statistics.mean(f["prompt_tokens"] + f["completion_tokens"] for f in sub)),
            }
        resumen[f"por_{'categoria' if clave == 'category' else 'variante'}"] = grupo
    return resumen


def _fmt(v) -> str:
    return "-" if v is None else f"{v:.1%}"


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--ids", help="IDs separados por coma, ej. q01,q01v,q14")
    parser.add_argument("--repeticiones", type=int, default=1, help="corridas por pregunta (consistencia)")
    parser.add_argument("--pausa", type=float, default=3.0, help="segundos entre corridas (límite de Groq)")
    args = parser.parse_args()

    with open(DATASET_PATH, encoding="utf-8") as f:
        dataset = json.load(f)
    if args.ids:
        ids = set(args.ids.split(","))
        dataset = [d for d in dataset if d["id"] in ids]

    crear_base_datos()
    agente = build_graph()
    judge = con_salida_estructurada(get_judge_llm(), Judgement)

    filas = []
    for item in dataset:
        corridas = []
        for n in range(args.repeticiones):
            corridas.append(run_once(agente, judge, item, n))
            time.sleep(args.pausa)
        fila = agregar_item(item, corridas)
        filas.append(fila)
        extra = f" extra={corridas[-1]['extra_tools']}" if corridas[-1]["extra_tools"] else ""
        print(f"{item['id']:<5} [{item['category']:<15}|{item['variante']:<14}] "
              f"tool={fila['tool_correct']:.0%} answer={fila['answer_correct']:.0%} "
              f"{'consistente' if fila['consistente'] else 'INCONSISTENTE'} "
              f"lat={fila['latencia_ms'] / 1000:.1f}s tokens={fila['prompt_tokens'] + fila['completion_tokens']:.0f}"
              f"{extra} | {item['question'][:45]}")

    r = resumir(filas, args.repeticiones)
    print("\n========== RESULTADOS ==========")
    print(f"Tool Accuracy:     {_fmt(r['tool_accuracy'])}")
    print(f"Answer Accuracy:   {_fmt(r['answer_accuracy'])}")
    print(f"Consistencia:      {_fmt(r['consistencia'])}")
    print(f"Bloqueo correcto:  {_fmt(r['bloqueo_correcto'])}")
    print(f"Tasa de errores:   {_fmt(r['tasa_errores'])}")
    print(f"Latencia:          media {r['latencia_media_ms'] / 1000:.1f}s | p50 {r['latencia_p50_ms'] / 1000:.1f}s "
          f"| p95 {r['latencia_p95_ms'] / 1000:.1f}s")
    print(f"Tokens por turno:  entrada {r['prompt_tokens_medio']} | salida {r['completion_tokens_medio']} "
          f"| llamadas LLM {r['llamadas_llm_medio']}")
    print(f"Costo:             total ${r['costo_total_usd']:.4f} | por turno ${r['costo_medio_usd']:.5f}")
    for titulo, clave in (("categoría", "por_categoria"), ("variante de datos", "por_variante")):
        print(f"\nPor {titulo}:")
        for k, m in r[clave].items():
            print(f"  {k:<16} n={m['n']:<3} tool={_fmt(m['tool_accuracy'])} answer={_fmt(m['answer_accuracy'])} "
                  f"consist.={_fmt(m['consistencia'])} lat={m['latencia_media_ms'] / 1000:.1f}s tokens={m['tokens_medio']}")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, f"run_{datetime.now():%Y%m%d_%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"summary": r, "rows": filas}, f, ensure_ascii=False, indent=2, default=str)
    print(f"\nDetalle guardado en {os.path.relpath(path)}")


if __name__ == "__main__":
    main()
