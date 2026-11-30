"""Evaluación final ÚNICA del período de test: Donchian breakout en 4 h, 5 monedas.

Selección congelada ANTES de mirar el test (2026-11-30), a partir del estudio
``scripts/adaptive_params_5monedas.py`` (fuera de muestra 2023-05 a 2026-01):

- Principal: ``donchian_breakout`` en 4 h con el selector ``static`` del walk-forward
  adaptativo (rejilla de ``configs/strategies.yaml``; reoptimización cada 720 h con 3000 h de
  entrenamiento; decisión cada 24 h; abstención si ninguna configuración tiene Sharpe > 0).
  Es exactamente el procedimiento que dio +15 % de mediana y 5/5 monedas positivas.
- Secundaria (referencia): ``donchian_breakout`` con los parámetros por defecto de
  ``configs/strategies.yaml``, sin reoptimizar.
- Comparación: comprar y mantener 1x en el mismo tramo.

Costes, slippage y funding reales; topes de drawdown y pérdida diaria desactivados, igual
que en el estudio. El uso del test queda registrado en ``outputs/experiments.jsonl``: una
segunda ejecución sobre los mismos datos falla salvo ``--allow-repeat`` (y queda marcada
como repetición, que invalida la evaluación como prueba independiente).

Uso (desde ``bybit-quant-lab/``):

    python scripts/final_test_donchian_4h.py --source ~/Projects/bybit_data/data_ml
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd
import yaml

from bybit_quant_lab.analytics.metrics import bar_returns
from bybit_quant_lab.config.loader import load_config, load_strategy_params
from bybit_quant_lab.data.downloader import load_funding
from bybit_quant_lab.data.project_downloader import import_from_downloader
from bybit_quant_lab.data.storage import data_hash, dataset_path, load_dataset
from bybit_quant_lab.timeframes import bars_per_year
from bybit_quant_lab.validation.adaptive import adaptive_walk_forward
from bybit_quant_lab.validation.benchmarks import buy_and_hold
from bybit_quant_lab.validation.experiment_log import (
    ExperimentLog,
    FinalTestAlreadyEvaluatedError,
    guard_final_test,
)
from bybit_quant_lab.validation.research import Researcher

sys.path.insert(0, str(Path(__file__).parent))
from adaptive_params_5monedas import adaptive_config

SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "BNBUSDT"]
STRATEGY, TIMEFRAME = "donchian_breakout", "4h"


def _stats(r: pd.Series, timeframe: str) -> dict[str, Any]:
    eq = (1 + r).cumprod()
    sd = float(r.std(ddof=1))
    return {
        "total_return": float(eq.iloc[-1] - 1),
        "sharpe": float(r.mean() / sd * np.sqrt(bars_per_year(timeframe))) if sd > 0 else None,
        "max_drawdown": float(-(eq / eq.cummax() - 1).min()),
    }


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True)
    ap.add_argument("--out", default="outputs/final_test_donchian_4h")
    ap.add_argument("--allow-repeat", action="store_true")
    args = ap.parse_args()

    cfg = load_config(
        Path("configs/default.yaml"), {"risk": {"max_drawdown": 1.0, "max_daily_loss": 1.0}}
    )
    sfile = Path("configs/strategies.yaml")
    params = load_strategy_params(sfile)
    grid = yaml.safe_load(sfile.read_text())["grids"][STRATEGY]
    acfg = adaptive_config(TIMEFRAME, "ridge")
    selection = {
        "strategy": STRATEGY,
        "timeframe": TIMEFRAME,
        "symbols": SYMBOLS,
        "primary": {"selector": "static", "grid": grid, "adaptive_config": acfg.__dict__},
        "secondary": {"fixed_params": params.get(STRATEGY, {})},
        "frozen_on": "2026-11-30",
    }
    sel_id = hashlib.sha256(json.dumps(selection, sort_keys=True).encode()).hexdigest()[:16]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "selection.json").write_text(json.dumps({"selection_id": sel_id, **selection}, indent=2))
    log = ExperimentLog(Path(cfg.output_dir) / "experiments.jsonl")

    # Primero se cargan y verifican todos los datos; la guardia se comprueba para todos antes
    # de evaluar nada, para no gastar el test de una moneda y fallar en otra.
    datasets: dict[str, tuple[pd.DataFrame, Researcher]] = {}
    for symbol in SYMBOLS:
        s = import_from_downloader(
            Path(args.source).expanduser(), symbol, TIMEFRAME, cfg.data.data_dir
        )
        if not s.report.is_valid:
            print(f"{symbol}: datos inválidos {s.report.issues}. No se evalúa nada.")
            return 1
        df = load_dataset(dataset_path(cfg.data.data_dir, symbol, TIMEFRAME))
        r = Researcher(df, symbol, TIMEFRAME, cfg, params, load_funding(cfg.data.data_dir, symbol))
        datasets[symbol] = (df, r)
    repeated = {}
    for symbol, (df, r) in datasets.items():
        try:
            repeated[symbol] = guard_final_test(
                log, sel_id, args.allow_repeat, data_hash(df), r.segments["test"].to_dict()
            )
        except FinalTestAlreadyEvaluatedError as exc:
            print(f"{symbol}: {exc}")
            return 2

    rows: list[dict[str, Any]] = []
    for symbol, (df, r) in datasets.items():
        test = r.segments["test"]
        wf = adaptive_walk_forward(r, STRATEGY, grid, acfg, ("static",), through="test")
        m = wf["selectors"]["static"]
        ret = m["returns"]
        ret = ret[ret.index >= test.start]
        span = df["close"].loc[ret.index[0] : ret.index[-1]]
        fixed = r.simulate(r.strategy_candidate(STRATEGY), test, record=False)
        bh = buy_and_hold(df, cfg, test, symbol, TIMEFRAME)
        trades = m["trades"]
        n_trades = (
            int((pd.to_datetime(trades["entry_time"]) >= test.start).sum()) if len(trades) else 0
        )
        row = {
            "symbol": symbol,
            "test_start": str(test.start),
            "test_end": str(test.end),
            "primary_start": str(ret.index[0]),
            "primary_end": str(ret.index[-1]),
            **{f"primary_{k}": v for k, v in _stats(ret, TIMEFRAME).items()},
            "primary_trades": n_trades,
            "primary_flat_share": float(
                m["windows"]
                .loc[pd.to_datetime(m["windows"]["test_start"]) >= test.start, "flat_share"]
                .mean()
            ),
            "primary_buy_hold_same_span": float(span.iloc[-1] / span.iloc[0] - 1),
            **{
                f"fixed_{k}": v
                for k, v in _stats(
                    bar_returns(fixed.equity["equity"], fixed.initial_capital), TIMEFRAME
                ).items()
            },
            "fixed_trades": len(fixed.trades),
            "fixed_funding": fixed.totals["funding"],
            **{
                f"buy_hold_{k}": v
                for k, v in _stats(
                    bar_returns(bh.equity["equity"], bh.initial_capital), TIMEFRAME
                ).items()
            },
        }
        rows.append(row)
        log.append(
            {
                "kind": "final_test",
                "selection_id": sel_id,
                "data_hash": data_hash(df),
                "test_segment": test.to_dict(),
                "symbol": symbol,
                "repeated": repeated[symbol],
                "result": {k: v for k, v in row.items() if k != "symbol"},
            }
        )

    res = pd.DataFrame(rows)
    res.to_csv(out / "results.csv", index=False)
    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 40)
    if any(repeated.values()):
        print("AVISO: repetición del test; no vale como evaluación independiente.")
    print(f"Selección {sel_id} (congelada 2026-11-30). Test por moneda:")
    cols = ["symbol", "primary_total_return", "primary_buy_hold_same_span", "primary_sharpe"]
    cols += ["primary_max_drawdown", "primary_trades", "primary_flat_share"]
    cols += ["fixed_total_return", "fixed_sharpe", "fixed_max_drawdown", "fixed_trades"]
    cols += ["buy_hold_total_return", "buy_hold_max_drawdown"]
    print(res[cols].round(4).to_string(index=False))
    num = res.select_dtypes("number")
    print("\nMedianas:")
    print(num.median().round(4).to_string())
    print(
        f"\nPrincipal > 0: {int((res['primary_total_return'] > 0).sum())}/5; "
        f"principal > comprar y mantener (mismo tramo): "
        f"{int((res['primary_total_return'] > res['primary_buy_hold_same_span']).sum())}/5"
    )
    print(f"Resultados: {out / 'results.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
