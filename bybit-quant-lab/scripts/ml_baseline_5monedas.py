"""Experimento ml_baseline en varios perpetuos USDT (train y validación, nunca test).

Uso (desde ``bybit-quant-lab/`` con el entorno virtual activo y ``pip install -e ".[ml]"``):

    python scripts/ml_baseline_5monedas.py --source ~/Projects/bybit_data/data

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
from bybit_quant_lab.data.project_downloader import import_from_downloader
from bybit_quant_lab.data.storage import dataset_path, load_dataset
from bybit_quant_lab.validation.benchmarks import buy_and_hold
from bybit_quant_lab.validation.research import Researcher

SYMBOLS = ["BTCUSDT", "ETHUSDT", "XRPUSDT", "SOLUSDT", "BNBUSDT"]
VARIANTS = [{"model": m, "horizon": h} for m, h in itertools.product(["logreg", "hgb"], [4, 24])]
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


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--source", required=True, help="Carpeta data/ de bybit_downloader.py")
    ap.add_argument("--symbols", nargs="+", default=SYMBOLS, type=str.upper)
    ap.add_argument("--timeframe", default="1h")
    ap.add_argument("--out", default="outputs/ml_baseline_5monedas")
    args = ap.parse_args()

    cfg = load_config(Path("configs/default.yaml"))
    base = load_strategy_params(Path("configs/strategies.yaml")).get("ml_baseline", {})
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    for symbol in args.symbols:
        s = import_from_downloader(
            Path(args.source).expanduser(), symbol, args.timeframe, cfg.data.data_dir
        )
        print(
            f"{symbol}: {s.report.rows} velas, funding={s.funding_rows}, avisos={s.report.issues}"
        )
        if not s.report.is_valid:
            print(f"  datos inválidos, se omite {symbol}", file=sys.stderr)
            continue
        df = load_dataset(dataset_path(cfg.data.data_dir, symbol, args.timeframe))
        funding = load_funding(cfg.data.data_dir, symbol)
        for variant in VARIANTS:
            tag = f"{variant['model']}_h{variant['horizon']}"
            params = {**base, **variant}
            r = Researcher(df, symbol, args.timeframe, cfg, {"ml_baseline": params}, funding)
            cand = r.strategy_candidate("ml_baseline")
            for seg_name in ("train", "validation"):
                seg = r.segments[seg_name]
                net = r.metrics(r.simulate(cand, seg))
                gross = r.metrics(r.simulate(cand, seg, gross=True))
                rows.append(
                    _row(symbol, tag, seg_name, net, gross_return_pct=gross["net_profit_pct"])
                )
        r = Researcher(df, symbol, args.timeframe, cfg, {}, funding)
        for seg_name in ("train", "validation"):
            bh = r.metrics(buy_and_hold(df, cfg, r.segments[seg_name], symbol, args.timeframe))
            rows.append(_row(symbol, "buy_and_hold", seg_name, bh))
        print(
            f"  test reservado (no evaluado): {r.segments['test'].start} a {r.segments['test'].end}"
        )

    summary = pd.DataFrame(rows)
    summary.to_csv(out / "summary.csv", index=False)
    with pd.option_context("display.width", 200, "display.max_columns", 30):
        cols = ["symbol", "variant", "segment", "net_profit_pct", "gross_return_pct", "sharpe"]
        cols += ["max_drawdown", "num_trades", "exposure", "total_costs", "total_funding"]
        print(summary[cols].round(4).to_string(index=False))
    print(f"Resumen: {out / 'summary.csv'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
