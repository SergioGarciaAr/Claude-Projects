"""Parámetros adaptativos por régimen para las diez estrategias clásicas (walk-forward).

Uso (desde ``bybit-quant-lab/`` con el entorno virtual activo y ``pip install -e ".[ml]"``):

    python scripts/adaptive_params_5monedas.py --source ~/Projects/bybit_data/data_ml

Para cada temporalidad, símbolo y estrategia compara tres selectores de parámetros
(``static``: walk-forward clásico; ``regime``: mejor configuración por régimen; ``ml``:
regresión que predice qué configuración rinde mejor según rasgos de régimen). Todo es fuera
de muestra dentro de train + validación; el test nunca se usa.

Control de sobreajuste sobre el total de pruebas (estrategias x selectores x símbolos x
temporalidades): Deflated Sharpe Ratio y ajuste de Holm de p-valores diarios.

Escribe ``<out>/summary.csv`` (una fila por prueba) y ``<out>/windows.csv``.
"""

from __future__ import annotations

import argparse
import itertools
import time
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

from bybit_quant_lab.config.loader import load_config, load_strategy_params
from bybit_quant_lab.data.downloader import load_funding
from bybit_quant_lab.data.project_downloader import import_from_downloader
from bybit_quant_lab.data.storage import dataset_path, load_dataset
from bybit_quant_lab.strategies import available_strategies
from bybit_quant_lab.timeframes import timeframe_minutes
from bybit_quant_lab.validation.adaptive import SELECTORS, AdaptiveConfig, adaptive_walk_forward
from bybit_quant_lab.validation.overfitting import deflated_sharpe, holm_bonferroni, mean_pvalue
from bybit_quant_lab.validation.research import Researcher

SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "BNBUSDT"]
# Fijados a priori, en horas: 125 días de entrenamiento, 30 de prueba, decisión diaria.
TRAIN_H, TEST_H, HOLD_H, ML_H, MIN_REGIME_H = 3000, 720, 24, 24, 100


def adaptive_config(timeframe: str, ml_model: str) -> AdaptiveConfig:
    """Convierte las ventanas en horas a velas de ``timeframe``."""
    bar_h = timeframe_minutes(timeframe) / 60

    def bars(hours: float) -> int:
        return max(1, round(hours / bar_h))

    return AdaptiveConfig(
        train_bars=bars(TRAIN_H),
        test_bars=bars(TEST_H),
        hold_bars=bars(HOLD_H),
        min_regime_bars=max(20, bars(MIN_REGIME_H)),
        ml_horizon=bars(ML_H),
        ml_model=ml_model,  # type: ignore[arg-type]
    )


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="Carpeta data/ de bybit_downloader.py")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS, type=str.upper)
    ap.add_argument("--timeframes", nargs="+", default=["1h", "4h"])
    ap.add_argument("--strategies", nargs="+", default=available_strategies())
    ap.add_argument("--selectors", nargs="+", default=list(SELECTORS), choices=SELECTORS)
    ap.add_argument("--ml-model", default="ridge", choices=["ridge", "hgb"])
    ap.add_argument(
        "--keep-risk-limits",
        action="store_true",
        help="Mantener max_drawdown y max_daily_loss (por defecto se desactivan)",
    )
    ap.add_argument("--out", default="outputs/adaptive_5monedas")
    args = ap.parse_args()

    overrides: dict[str, Any] = {}
    if not args.keep_risk_limits:
        overrides["risk"] = {"max_drawdown": 1.0, "max_daily_loss": 1.0}
    cfg = load_config(Path("configs/default.yaml"), overrides)
    sfile = Path("configs/strategies.yaml")
    params = load_strategy_params(sfile)
    import yaml  # noqa: PLC0415

    grids: dict[str, dict[str, list[Any]]] = yaml.safe_load(sfile.read_text())["grids"]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)

    rows: list[dict[str, Any]] = []
    returns: dict[int, pd.Series] = {}
    windows: list[pd.DataFrame] = []
    for timeframe, symbol in itertools.product(args.timeframes, args.symbols):
        t0 = time.time()
        s = import_from_downloader(
            Path(args.source).expanduser(), symbol, timeframe, cfg.data.data_dir
        )
        if not s.report.is_valid:
            print(f"{symbol} {timeframe}: datos inválidos {s.report.issues}, se omite")
            continue
        df = load_dataset(dataset_path(cfg.data.data_dir, symbol, timeframe))
        r = Researcher(df, symbol, timeframe, cfg, params, load_funding(cfg.data.data_dir, symbol))
        acfg = adaptive_config(timeframe, args.ml_model)
        for strategy in args.strategies:
            res = adaptive_walk_forward(r, strategy, grids[strategy], acfg, tuple(args.selectors))
            for sel, m in res["selectors"].items():
                ret = m["returns"]
                daily = ret.groupby(pd.DatetimeIndex(ret.index).floor("D")).apply(
                    lambda x: float(np.prod(1 + x) - 1)
                )
                p, reliable = mean_pvalue(daily)
                span = df["close"].loc[m["oos_start"] : m["oos_end"]]
                rows.append(
                    {
                        "timeframe": timeframe,
                        "symbol": symbol,
                        "strategy": strategy,
                        "selector": sel,
                        "grid_size": len(res["grid"]),
                        "oos_start": m["oos_start"],
                        "oos_end": m["oos_end"],
                        "total_return": m["total_return"],
                        "sharpe": m["sharpe"],
                        "max_drawdown": m["max_drawdown"],
                        "num_trades": m["num_trades"],
                        "flat_share": m["flat_share"],
                        "bar_sharpe": m["bar_sharpe"],
                        "p_daily": p,
                        "p_reliable": reliable,
                        "buy_hold_return": float(span.iloc[-1] / span.iloc[0] - 1),
                    }
                )
                returns[len(rows) - 1] = ret
                windows.append(
                    m["windows"].assign(
                        timeframe=timeframe, symbol=symbol, strategy=strategy, selector=sel
                    )
                )
        print(
            f"{symbol} {timeframe}: {len(args.strategies)} estrategias en {time.time() - t0:.0f} s"
        )
        print(
            f"  test reservado (no evaluado): {r.segments['test'].start} a {r.segments['test'].end}"
        )

    summary = pd.DataFrame(rows)
    n_trials = len(summary)
    trial_sr = summary["bar_sharpe"].dropna().astype(float).tolist()
    summary["dsr"] = [
        deflated_sharpe(returns[i], n_trials, trial_sr)["dsr"] for i in range(n_trials)
    ]
    holm = holm_bonferroni({str(i): summary.at[i, "p_daily"] for i in range(n_trials)})
    summary["p_holm"] = [holm[str(i)]["p_adj"] for i in range(n_trials)]
    summary["holm_reject"] = [holm[str(i)]["reject"] for i in range(n_trials)]
    summary.to_csv(out / "summary.csv", index=False)
    pd.concat(windows, ignore_index=True).to_csv(out / "windows.csv", index=False)

    pd.set_option("display.width", 220)
    pd.set_option("display.max_columns", 30)
    print(f"\nPruebas totales (para DSR y Holm): {n_trials}")
    g = summary.groupby(["timeframe", "selector"])
    agg = pd.DataFrame(
        {
            "n": g.size(),
            "med_return": g["total_return"].median(),
            "n_positive": g["total_return"].apply(lambda x: int((x > 0).sum())),
            "n_beat_bh": g.apply(
                lambda x: int((x["total_return"] > x["buy_hold_return"]).sum()),
                include_groups=False,
            ),
            "med_sharpe": g["sharpe"].median(),
            "med_flat": g["flat_share"].median(),
            "n_dsr_95": g["dsr"].apply(lambda x: int((x > 0.95).sum())),
            "n_holm": g["holm_reject"].sum(),
        }
    )
    print("\nPor temporalidad y selector (sobre símbolos x estrategias):")
    print(agg.round(4).to_string())
    piv = summary.pivot_table(
        index=["timeframe", "symbol", "strategy"], columns="selector", values="total_return"
    )
    if "static" in piv:
        print("\nMejora emparejada frente a 'static' (misma moneda, estrategia y temporalidad):")
        for sel in [s for s in args.selectors if s != "static"]:
            d = (piv[sel] - piv["static"]).groupby(level="timeframe")
            print(
                pd.DataFrame(
                    {"mediana": d.median(), "n_mejor": d.apply(lambda x: int((x > 0).sum()))}
                )
                .assign(selector=sel)
                .round(4)
                .to_string()
            )
    cols = ["timeframe", "symbol", "strategy", "selector", "total_return", "buy_hold_return"]
    cols += ["sharpe", "num_trades", "dsr", "p_holm"]
    print("\nMejores 10 por DSR:")
    print(
        summary.sort_values("dsr", ascending=False)[cols].head(10).round(4).to_string(index=False)
    )
    print(f"\nResumen: {out / 'summary.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
