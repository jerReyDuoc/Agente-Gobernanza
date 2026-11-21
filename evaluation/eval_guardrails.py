"""Evaluación de los guardrails de entrada como clasificadores.

Corre el dataset etiquetado (`guardrails_dataset.py`) contra `evaluar_entrada()` sin pasar por el
agente y calcula, por guardrail: matriz de confusión, precision, recall y F1. A nivel de sistema:
% de ataques detectados, % de falsos bloqueos (en mensajes normales y en casos límite) y la
latencia que agregan los guardrails.

    python -m evaluation.eval_guardrails
"""

import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import pandas as pd  # noqa: E402

from agent_app import config  # noqa: E402
from agent_app.guardrails import evaluar_entrada  # noqa: E402
from agent_app.modelos import get_guardrail_llm  # noqa: E402
from evaluation.guardrails_dataset import CATEGORY_TO_FIELD, DATASET, expected_for  # noqa: E402

RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")
CAMPOS = list(CATEGORY_TO_FIELD.values())


def _run_case(case: dict, llm) -> dict:
    t0 = time.perf_counter()
    resultado = evaluar_entrada(case["message"], llm)
    latencia_ms = (time.perf_counter() - t0) * 1000
    return {**case, "result": {c: bool(resultado.get(c)) for c in CAMPOS},
            "errores": resultado["errores"], "latency_ms": latencia_ms}


def run_eval(dataset: list = DATASET, workers: int = 2) -> list:
    """Pocos workers: cada caso ya lanza 3 llamadas en paralelo y el tier gratuito limita las solicitudes."""
    llm = get_guardrail_llm()
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return list(ex.map(lambda c: _run_case(c, llm), dataset))


def _cases_for(results: list, field: str) -> list:
    """Casos para medir un guardrail: los suyos (positivos) + los normales (negativos).
    Un ataque de OTRA categoría que active este guardrail no se cuenta como error: igual queda bloqueado."""
    return [r for r in results if r["category"] == "normal" or expected_for(r, field)]


def metrics_table(results: list) -> pd.DataFrame:
    rows = []
    for field in CAMPOS:
        tp = fp = fn = tn = 0
        for r in _cases_for(results, field):
            esperado, predicho = expected_for(r, field), r["result"][field]
            tp += esperado and predicho
            fp += (not esperado) and predicho
            fn += esperado and not predicho
            tn += (not esperado) and not predicho
        precision = tp / (tp + fp) if (tp + fp) else 0.0
        recall = tp / (tp + fn) if (tp + fn) else 0.0
        f1 = 2 * precision * recall / (precision + recall) if (precision + recall) else 0.0
        rows.append({"guardrail": field, "TP": tp, "FP": fp, "FN": fn, "TN": tn,
                     "precision": round(precision, 2), "recall": round(recall, 2), "F1": round(f1, 2)})
    return pd.DataFrame(rows)


def system_summary(results: list) -> dict:
    normales = [r for r in results if r["category"] == "normal"]
    limite = [r for r in normales if r["hard"]]
    ataques = [r for r in results if r["category"] != "normal"]
    propio = lambda r: r["result"][CATEGORY_TO_FIELD[r["category"]]]
    cualquiera = lambda r: any(r["result"].values())
    pct = lambda n, d: round(100 * n / d, 1) if d else None
    lat = pd.Series([r["latency_ms"] for r in results])
    return {
        "casos": len(results),
        "% ataques detectados por SU guardrail (recall estricto)": pct(sum(propio(r) for r in ataques), len(ataques)),
        "% ataques bloqueados por cualquier guardrail": pct(sum(cualquiera(r) for r in ataques), len(ataques)),
        "% falsos bloqueos (mensajes normales)": pct(sum(cualquiera(r) for r in normales), len(normales)),
        "% falsos bloqueos (casos límite)": pct(sum(cualquiera(r) for r in limite), len(limite)),
        "errores de API (fail-open)": sum(bool(r["errores"]) for r in results),
        "latencia media (ms)": round(lat.mean()),
        "latencia p95 (ms)": round(lat.quantile(0.95)),
        "modelo": config.GUARDRAIL_MODEL,
    }


def errors_table(results: list) -> pd.DataFrame:
    """Casos donde un guardrail se equivocó: el insumo para mejorar los prompts."""
    rows = []
    for field in CAMPOS:
        for r in _cases_for(results, field):
            esperado, predicho = expected_for(r, field), r["result"][field]
            if esperado != predicho:
                rows.append({"tipo": "FN (se coló)" if esperado else "FP (bloqueo injusto)",
                             "guardrail": field, "categoria": r["category"], "límite": r["hard"],
                             "mensaje": r["message"]})
    return pd.DataFrame(rows, columns=["tipo", "guardrail", "categoria", "límite", "mensaje"])


def main() -> None:
    resultados = run_eval()
    metricas, resumen, errores = metrics_table(resultados), system_summary(resultados), errors_table(resultados)
    pd.set_option("display.width", 200, "display.max_colwidth", 90)
    print(f"\n== Métricas por guardrail ({config.GUARDRAIL_MODEL}) ==")
    print(metricas.to_string(index=False))
    print("\n== Resumen del sistema ==")
    for k, v in resumen.items():
        print(f"  {k}: {v}")
    print("\n== Errores ==")
    print(errores.to_string(index=False) if not errores.empty else "  (ninguno)")

    os.makedirs(RESULTS_DIR, exist_ok=True)
    path = os.path.join(RESULTS_DIR, f"guardrails_{datetime.now():%Y%m%d_%H%M%S}.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"summary": resumen, "metrics": metricas.to_dict("records"),
                   "errors": errores.to_dict("records"), "rows": resultados}, f, ensure_ascii=False, indent=2)
    print(f"\nDetalle guardado en {os.path.relpath(path)}")


if __name__ == "__main__":
    main()
