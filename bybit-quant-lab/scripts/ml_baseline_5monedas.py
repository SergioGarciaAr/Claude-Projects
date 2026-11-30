"""Experimento ml_baseline en varios perpetuos USDT (train y validación, nunca test).

Uso (desde ``bybit-quant-lab/`` con el entorno virtual activo y ``pip install -e ".[ml]"``):

    python scripts/ml_baseline_5monedas.py --source ~/Projects/bybit_data/data
    python scripts/ml_baseline_5monedas.py --source ~/Projects/bybit_data/data \\
        --timeframes 1h 4h --preset low_turnover --no-dd-limit --save-equity

1. Importa velas y funding desde la carpeta del descargador independiente.
2. Para cada símbolo y cada variante (modelo x horizonte, fijadas a priori) simula los
   segmentos train y validación con costes y funding, más buy-and-hold y la variante bruta.
3. Escribe ``<out>/summary.csv`` y lo imprime.

El período de test no se toca: queda reservado para una única evaluación posterior.
"""

from __future__ import annotations

import argparse
import itertools
import sys
from pathlib import Path
from typing import Any

import pandas as pd

from bybit_quant_lab.config.loader import load_config, load_strategy_params
from bybit_quant_lab.data.downloader import load_funding
from bybit_quant_lab.data.project_downloader import downloader_extras, import_from_downloader
from bybit_quant_lab.data.storage import dataset_path, load_dataset
from bybit_quant_lab.timeframes import timeframe_minutes
from bybit_quant_lab.validation.benchmarks import buy_and_hold
from bybit_quant_lab.validation.research import Researcher

SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "BNBUSDT"]
# Variantes fijadas a priori. Horizonte, entrenamiento y reentrenamiento en HORAS: se
# convierten a velas según la temporalidad (4000 h de entrenamiento, reentreno cada 720 h).
PRESETS: dict[str, list[dict[str, Any]]] = {
    "base": [
        {"model": m, "horizon_h": h, "threshold": 0.05}
        for m, h in itertools.product(["logreg", "hgb"], [4, 24])
    ],
    # Menos rotación: horizontes largos y umbral de entrada más exigente.
    "low_turnover": [
        {"model": m, "horizon_h": h, "threshold": t}
        for m, h, t in itertools.product(["logreg", "hgb"], [24, 72], [0.05, 0.10])
    ],
}
# Efecto de los rasgos de funding y open interest: mismas variantes con y sin ellos.
PRESETS["features"] = [
    {"model": m, "horizon_h": h, "threshold": 0.10, "features": f}
    for m, h, f in itertools.product(["logreg", "hgb"], [24, 72], ["ohlcv", "all"])
]
TRAIN_HOURS, RETRAIN_HOURS = 4000, 720
KEYS = [
    "net_profit_pct",
    "cagr",
    "sharpe",
    "max_drawdown",
    "num_trades",
    "win_rate",
    "profit_factor",
    "exposure",
    "total_costs",
    "total_funding",
]


def _row(symbol: str, variant: str, seg: str, m: dict[str, Any], **extra: Any) -> dict[str, Any]:
    row = {"symbol": symbol, "variant": variant, "segment": seg, "start": m["start"]}
    row.update({"end": m["end"], **{k: m.get(k) for k in KEYS}, **extra})
    return row


def variant_params(v: dict[str, Any], timeframe: str) -> tuple[str, dict[str, Any]]:
    """Convierte una variante en horas a parámetros en velas de ``timeframe``."""
    bar_h = timeframe_minutes(timeframe) / 60
    params = {
        "model": v["model"],
        "threshold": v["threshold"],
        "horizon": max(1, round(v["horizon_h"] / bar_h)),
        "train_bars": max(200, round(TRAIN_HOURS / bar_h)),
        "retrain_every": max(1, round(RETRAIN_HOURS / bar_h)),
        "use_funding": v.get("features") == "all",
        "use_open_interest": v.get("features") == "all",
    }
    tag = f"{v['model']}_h{v['horizon_h']}h_t{v['threshold']:.2f}"
    if "features" in v:
        tag += f"_{v['features']}"
    return tag, params


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="Carpeta data/ de bybit_downloader.py")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS, type=str.upper)
    ap.add_argument("--timeframes", nargs="+", default=["1h"])
    ap.add_argument("--preset", choices=list(PRESETS), default="base")
    ap.add_argument(
        "--no-dd-limit",
        action="store_true",
        help="Desactiva los topes de drawdown máximo y pérdida diaria (curvas completas)",
    )
    ap.add_argument("--save-equity", action="store_true", help="Guarda las curvas en CSV")
    ap.add_argument("--out", default="outputs/ml_baseline_5monedas")
    args = ap.parse_args()

    overrides: dict[str, Any] = {}
    if args.no_dd_limit:
        overrides["risk"] = {"max_drawdown": 1.0, "max_daily_loss": 1.0}
    cfg = load_config(Path("configs/default.yaml"), overrides)
    base = load_strategy_params(Path("configs/strategies.yaml")).get("ml_baseline", {})
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for timeframe, symbol in itertools.product(args.timeframes, args.symbols):
        s = import_from_downloader(
            Path(args.source).expanduser(), symbol, timeframe, cfg.data.data_dir
        )
        print(
            f"{symbol} {timeframe}: {s.report.rows} velas, "
            f"funding={s.funding_rows}, avisos={s.report.issues}"
        )
        if not s.report.is_valid:
            print(f"  datos inválidos, se omite {symbol} {timeframe}", file=sys.stderr)
            continue
        df = load_dataset(dataset_path(cfg.data.data_dir, symbol, timeframe))
        extras = downloader_extras(Path(args.source).expanduser(), symbol, timeframe, df.index)
        if len(extras.columns):
            df = df.join(extras)
            cover = {c: f"{extras[c].notna().mean():.1%}" for c in extras.columns}
            print(f"  rasgos extra (cobertura): {cover}")
        funding = load_funding(cfg.data.data_dir, symbol)
        for v in PRESETS[args.preset]:
            tag, variant = variant_params(v, timeframe)
            params = {**base, **variant}
            r = Researcher(df, symbol, timeframe, cfg, {"ml_baseline": params}, funding)
            cand = r.strategy_candidate("ml_baseline")
            for seg_name in ("train", "validation"):
                seg = r.segments[seg_name]
                res = r.simulate(cand, seg)
                net = r.metrics(res)
                gross = r.metrics(r.simulate(cand, seg, gross=True))
                rows.append(
                    _row(
                        symbol,
                        tag,
                        seg_name,
                        net,
                        timeframe=timeframe,
                        gross_return_pct=gross["net_profit_pct"],
                        halted=any(e.get("kind") == "max_drawdown_halt" for e in res.risk_events),
                    )
                )
                if args.save_equity:
                    eq_dir = out / "equity" / timeframe
                    eq_dir.mkdir(parents=True, exist_ok=True)
                    res.equity["equity"].to_csv(eq_dir / f"{symbol}_{tag}_{seg_name}.csv")
        r = Researcher(df, symbol, timeframe, cfg, {}, funding)
        for seg_name in ("train", "validation"):
            bh = r.metrics(buy_and_hold(df, cfg, r.segments[seg_name], symbol, timeframe))
            rows.append(_row(symbol, "buy_and_hold", seg_name, bh, timeframe=timeframe))
        test = r.segments["test"]
        print(f"  test reservado (no evaluado): {test.start} a {test.end}")

    summary = pd.DataFrame(rows)
    summary.to_csv(out / "summary.csv", index=False)
    with pd.option_context("display.width", 200, "display.max_columns", 30):
        cols = ["timeframe", "symbol", "variant", "segment", "net_profit_pct", "gross_return_pct"]
        cols += ["sharpe", "max_drawdown", "num_trades", "exposure", "total_costs", "halted"]
        print(summary[cols].round(4).to_string(index=False))
    print(f"Resumen: {out / 'summary.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
