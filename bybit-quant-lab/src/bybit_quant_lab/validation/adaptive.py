"""Selección adaptativa de parámetros por régimen de mercado (walk-forward).

Pregunta: ¿mejora una estrategia clásica si sus parámetros se eligen según el régimen
(tendencia/volatilidad) en lugar de usar una sola configuración?

Para cada estrategia y su rejilla de parámetros:

1. Cada configuración se simula una vez sobre train + validación (el test nunca se usa) y se
   obtienen sus rendimientos por vela ``r_j``.
2. En cada ventana walk-forward (entrenamiento -> prueba) un *selector* decide, cada
   ``hold_bars`` velas de la prueba, qué configuración usar (o quedarse fuera):

   - ``static``: la de mejor Sharpe en la ventana de entrenamiento (walk-forward clásico).
   - ``regime``: la de mejor Sharpe **dentro del régimen** observado al cierre de la vela de
     decisión (etiqueta ``trend|volatility`` de ``classify_regime``).
   - ``ml``: una regresión (``Ridge`` por defecto) por configuración predice el rendimiento
     de los próximos ``ml_horizon`` velas a partir de rasgos continuos de régimen; se usa la
     de mayor predicción.

   Los tres pueden abstenerse (FLAT) si la mejor puntuación no es positiva.
3. Las señales de la configuración elegida forman una señal compuesta que se simula con el
   motor en la ventana de prueba (costes, slippage y funding reales). Los resultados de las
   ventanas de prueba se encadenan: todo es fuera de muestra.

Sin anticipación: el rendimiento ``r_j[i+1]`` se atribuye al régimen de la vela ``i`` (en la
que se decidió la exposición); el modelo ML se entrena solo con filas cuyo objetivo termina
dentro de la ventana de entrenamiento (purga de ``ml_horizon``).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
import pandas as pd

from bybit_quant_lab.analytics.metrics import bar_returns
from bybit_quant_lab.indicators import adx, atr, ema, rolling_percentile
from bybit_quant_lab.strategies.base import SIGNAL_COLUMNS
from bybit_quant_lab.timeframes import bars_per_year
from bybit_quant_lab.validation.research import Candidate, Researcher
from bybit_quant_lab.validation.sensitivity import param_grid
from bybit_quant_lab.validation.splits import walk_forward_windows

SELECTORS = ("static", "regime", "ml")


@dataclass(frozen=True)
class AdaptiveConfig:
    """Parámetros del estudio adaptativo (fijados a priori)."""

    train_bars: int = 2000
    test_bars: int = 500
    hold_bars: int = 24
    min_regime_bars: int = 100
    ml_horizon: int = 24
    ml_model: Literal["ridge", "hgb"] = "ridge"
    allow_flat: bool = True


def regime_features(data: pd.DataFrame) -> pd.DataFrame:
    """Rasgos continuos y causales del régimen (entrada del selector ML)."""
    c = data["close"]
    logc = pd.Series(np.log(c.to_numpy(float)), index=c.index)
    r1 = logc.diff()
    f = pd.DataFrame(index=data.index)
    f["adx"] = adx(data, 14)["adx"] / 100
    f["atr_pct_rank"] = rolling_percentile(atr(data, 14) / c, 500)
    f["vol_ratio"] = r1.rolling(24).std() / r1.rolling(168).std()
    f["ret_24"] = logc.diff(24)
    f["ret_168"] = logc.diff(168)
    f["dist_ema200"] = c / ema(c, 200) - 1
    return f.replace([np.inf, -np.inf], np.nan)


def _sharpe(r: np.ndarray) -> float:
    if len(r) < 2:
        return float("-inf")
    sd = float(np.std(r, ddof=1))
    return float(np.mean(r) / sd) if sd > 0 else float("-inf")


def _make_regressor(kind: str) -> Any:
    from sklearn.ensemble import HistGradientBoostingRegressor  # noqa: PLC0415
    from sklearn.linear_model import Ridge  # noqa: PLC0415
    from sklearn.pipeline import make_pipeline  # noqa: PLC0415
    from sklearn.preprocessing import StandardScaler  # noqa: PLC0415

    if kind == "hgb":
        return HistGradientBoostingRegressor(
            max_iter=100, learning_rate=0.05, min_samples_leaf=100, random_state=0
        )
    return make_pipeline(StandardScaler(), Ridge(alpha=10.0))


def _choose_static(
    rets: np.ndarray, a: int, b: int, decisions: np.ndarray, allow_flat: bool
) -> np.ndarray:
    scores = np.array([_sharpe(rets[j, a + 1 : b + 1]) for j in range(rets.shape[0])])
    best = int(np.argmax(scores))
    pick = -1 if allow_flat and not scores[best] > 0 else best
    return np.full(len(decisions), pick)


def _choose_regime(
    rets: np.ndarray,
    labels: np.ndarray,
    a: int,
    b: int,
    decisions: np.ndarray,
    cfg: AdaptiveConfig,
) -> np.ndarray:
    # r[i+1] se atribuye a la etiqueta de la vela i (i en [a, b-1]).
    lab = labels[a:b]
    fwd = rets[:, a + 1 : b + 1]
    glob = np.array([_sharpe(fwd[j]) for j in range(rets.shape[0])])
    gbest = int(np.argmax(glob))
    table: dict[str, int] = {}
    for label in np.unique(lab):
        mask = lab == label
        if "unknown" in label or mask.sum() < cfg.min_regime_bars:
            continue
        scores = np.array([_sharpe(fwd[j, mask]) for j in range(rets.shape[0])])
        best = int(np.argmax(scores))
        table[str(label)] = -1 if cfg.allow_flat and not scores[best] > 0 else best
    fallback = -1 if cfg.allow_flat and not glob[gbest] > 0 else gbest
    return np.array([table.get(str(labels[d]), fallback) for d in decisions])


def _choose_ml(
    rets: np.ndarray,
    feats: np.ndarray,
    a: int,
    b: int,
    decisions: np.ndarray,
    cfg: AdaptiveConfig,
) -> np.ndarray:
    h = cfg.ml_horizon
    n_cfg = rets.shape[0]
    # Objetivo: suma de r_j[i+1 .. i+h]; la fila i solo es válida si i + h <= b.
    rows = np.arange(a, b - h + 1)
    ok = np.isfinite(feats[rows]).all(axis=1)
    rows = rows[ok]
    dec_ok = np.isfinite(feats[decisions]).all(axis=1)
    if len(rows) < 200:
        return _choose_static(rets, a, b, decisions, cfg.allow_flat)
    csum = np.concatenate([np.zeros((n_cfg, 1)), np.cumsum(rets, axis=1)], axis=1)
    preds = np.full((n_cfg, len(decisions)), -np.inf)
    for j in range(n_cfg):
        y = csum[j, rows + h + 1] - csum[j, rows + 1]
        if np.std(y) == 0:
            continue
        model = _make_regressor(cfg.ml_model)
        model.fit(feats[rows], y)
        if dec_ok.any():
            preds[j, dec_ok] = model.predict(feats[decisions[dec_ok]])
    best = preds.argmax(axis=0)
    top = preds[best, np.arange(len(decisions))]
    out = np.where(np.isfinite(top), best, -1)
    if cfg.allow_flat:
        out = np.where(top > 0, out, -1)
    return out


def composite_signals(cands: list[Candidate], choice: np.ndarray) -> pd.DataFrame:
    """Señal compuesta: en cada vela, las columnas de la configuración elegida (-1 = FLAT)."""
    base = cands[0].signals
    stack = np.stack([c.signals[list(SIGNAL_COLUMNS)].to_numpy(float) for c in cands])
    out = np.zeros((len(base), len(SIGNAL_COLUMNS)))
    out[:, 2:] = np.nan
    sel = choice >= 0
    out[sel] = stack[choice[sel], np.flatnonzero(sel)]
    frame = pd.DataFrame(out, index=base.index, columns=list(SIGNAL_COLUMNS))
    frame["signal"] = frame["signal"].astype("int64")
    return frame


def adaptive_walk_forward(
    research: Researcher,
    strategy: str,
    space: dict[str, list[Any]],
    cfg: AdaptiveConfig | None = None,
    selectors: tuple[str, ...] = SELECTORS,
    max_grid: int = 200,
    through: Literal["validation", "test"] = "validation",
) -> dict[str, Any]:
    """Walk-forward adaptativo de ``strategy`` con cada selector.

    Por defecto solo usa train + validación. ``through="test"`` extiende las ventanas hasta el
    final del test; reservado a la evaluación final única de una selección ya congelada
    (``scripts/final_test_donchian_4h.py``), que registra el uso con ``guard_final_test``.
    """
    cfg = cfg or AdaptiveConfig()
    grid = param_grid(space, max_grid)
    usable = research.segments[through].end_pos + 1
    index = pd.DatetimeIndex(research.data.index)
    full = research.segments["train"].__class__(
        f"hasta_{through}", 0, usable - 1, index[0], index[usable - 1]
    )
    cands = [research.strategy_candidate(strategy, p) for p in grid]
    rets = np.zeros((len(cands), len(index)))
    for j, cand in enumerate(cands):
        res = research.simulate(cand, full, record=False)
        r = bar_returns(res.equity["equity"], res.initial_capital).to_numpy(float)
        rets[j, : len(r)] = np.nan_to_num(r)
    labels = research.regime["label"].astype(str).to_numpy()
    feats = regime_features(research.data).to_numpy(float)
    windows = walk_forward_windows(pd.DatetimeIndex(index[:usable]), cfg.train_bars, cfg.test_bars)
    out: dict[str, Any] = {"strategy": strategy, "grid": grid, "selectors": {}}
    for sel in selectors:
        chained: list[pd.Series] = []
        trades: list[pd.DataFrame] = []
        rows: list[dict[str, Any]] = []
        for k, (tr, te) in enumerate(windows):
            a, b = tr.start_pos, tr.end_pos
            # Decisiones al cierre de la vela anterior a cada bloque (rigen desde su apertura).
            starts = np.arange(te.start_pos, te.end_pos + 1, cfg.hold_bars)
            decisions = starts - 1
            if sel == "static":
                picks = _choose_static(rets, a, b, decisions, cfg.allow_flat)
            elif sel == "regime":
                picks = _choose_regime(rets, labels, a, b, decisions, cfg)
            elif sel == "ml":
                picks = _choose_ml(rets, feats, a, b, decisions, cfg)
            else:
                raise ValueError(f"Selector desconocido: {sel}")
            choice = np.full(len(index), -1)
            for s, p in zip(starts, picks, strict=True):
                # La señal de la vela i se ejecuta en i+1: el bloque [s, s+hold) usa señales
                # desde la vela s-1 (decisión) hasta s+hold-2.
                choice[s - 1 : min(s - 1 + cfg.hold_bars, te.end_pos + 1)] = p
            comp = Candidate(f"{strategy}:{sel}", "adaptive", composite_signals(cands, choice), {})
            res = research.simulate(comp, te, record=False)
            chained.append(bar_returns(res.equity["equity"], res.initial_capital))
            trades.append(res.trades.assign(window=k))
            used, counts = np.unique(picks, return_counts=True)
            rows.append(
                {
                    "window": k,
                    "test_start": str(te.start),
                    "test_end": str(te.end),
                    "flat_share": float(np.mean(picks < 0)),
                    "n_configs_used": int(np.sum(used >= 0)),
                    "top_config": int(used[np.argmax(counts)]),
                    "oos_return": float(res.equity["equity"].iloc[-1] / res.initial_capital - 1),
                    "oos_trades": len(res.trades),
                }
            )
        r = pd.concat(chained)
        eq = (1 + r).cumprod()
        sd = float(r.std(ddof=1))
        ann = bars_per_year(research.timeframe)
        tr_df = pd.concat(trades, ignore_index=True)
        out["selectors"][sel] = {
            "returns": r,
            "windows": pd.DataFrame(rows),
            "trades": tr_df,
            "total_return": float(eq.iloc[-1] - 1),
            "sharpe": float(r.mean() / sd * np.sqrt(ann)) if sd > 0 else None,
            "bar_sharpe": float(r.mean() / sd) if sd > 0 else None,
            "max_drawdown": float(-(eq / eq.cummax() - 1).min()),
            "num_trades": len(tr_df),
            "flat_share": float(pd.DataFrame(rows)["flat_share"].mean()),
            "oos_start": str(windows[0][1].start),
            "oos_end": str(windows[-1][1].end),
        }
    return out
