"""Estrategia ML baseline (categoría ml, experimental).

Hipótesis: un clasificador sencillo (regresión logística o gradient boosting) entrenado con
rasgos OHLCV causales estima la probabilidad de que el cierre dentro de ``horizon`` velas sea
mayor que el actual. Se entra cuando la probabilidad se aleja de 0,5 más que ``threshold`` y
se sale cuando vuelve a cruzar 0,5 (o al llegar al stop).

Sin anticipación. El modelo se reentrena en *walk-forward* dentro de ``generate_signals``:

- En la vela ``t`` (primera de cada bloque de ``retrain_every`` velas) se ajusta con las filas
  ``j <= t - horizon``, cuyas etiquetas (``close[j + horizon]``) ya se conocen al cierre de
  ``t``. Es la purga del solapamiento de etiquetas.
- El modelo ajustado en ``t`` solo predice las velas ``[t, t + retrain_every)``.
- Antes de ``train_bars`` no hay predicción: la señal es FLAT.

Toda predicción es, por tanto, fuera de muestra. Los umbrales se fijan a priori y no se
deben optimizar sobre el período de test.

Requiere scikit-learn (``pip install -e ".[ml]"``). Se importa al generar señales, de modo
que el resto del paquete funciona sin esta dependencia.
"""

from __future__ import annotations

from typing import Any, Literal

import numpy as np
import pandas as pd
from pydantic import Field

from bybit_quant_lab.indicators import atr, ema, rsi
from bybit_quant_lab.strategies.base import Category, Events, Strategy, StrategyParams
from bybit_quant_lab.strategies.registry import register

RETURN_LAGS = (1, 2, 4, 8, 24)


class MLBaselineParams(StrategyParams):
    """Parámetros del baseline ML."""

    model: Literal["logreg", "hgb"] = "logreg"
    horizon: int = Field(4, ge=1, le=500)
    threshold: float = Field(0.05, ge=0, lt=0.5)
    train_bars: int = Field(4000, ge=200)
    retrain_every: int = Field(720, ge=1)
    max_train_bars: int | None = Field(None, ge=200)
    take_profit_r: float | None = Field(None, gt=0, le=50)
    use_funding: bool = True
    use_open_interest: bool = True
    seed: int = 0


def _zscore(x: pd.Series, window: int, min_periods: int | None = None) -> pd.Series:
    """Z-score móvil; 0 donde la desviación es nula (serie constante), NaN en calentamiento."""
    roll = x.rolling(window, min_periods=min_periods)
    std = roll.std()
    z = (x - roll.mean()) / std
    return z.where(std != 0, 0.0)


def build_features(
    data: pd.DataFrame, use_funding: bool = True, use_open_interest: bool = True
) -> pd.DataFrame:
    """Rasgos causales: cada fila usa solo información disponible al cierre de esa vela.

    Si ``data`` trae las columnas opcionales ``funding_rate`` (última tasa liquidada) u
    ``open_interest`` (ya alineadas sin anticipación, ver ``data.project_downloader``), se
    añaden rasgos de funding y de open interest. Sin esas columnas solo hay rasgos OHLCV.
    """
    c, v = data["close"], data["volume"]
    logc = pd.Series(np.log(c.to_numpy(float)), index=c.index)
    r1 = logc.diff()
    f = pd.DataFrame(index=data.index)
    for k in RETURN_LAGS:
        f[f"ret_{k}"] = logc.diff(k)
    f["vol_24"] = r1.rolling(24).std()
    f["vol_168"] = r1.rolling(168).std()
    f["vol_ratio"] = f["vol_24"] / f["vol_168"]
    f["rsi_14"] = rsi(c, 14) / 100
    f["atr_pct"] = atr(data, 14) / c
    f["dist_ema50"] = c / ema(c, 50) - 1
    f["dist_ema200"] = c / ema(c, 200) - 1
    f["range_pct"] = (data["high"] - data["low"]) / c
    lv = pd.Series(np.log1p(v.clip(lower=0).to_numpy(float)), index=v.index)
    f["volume_z"] = (lv - lv.rolling(168).mean()) / lv.rolling(168).std()
    hour = pd.DatetimeIndex(data.index).hour.to_numpy()
    f["hour_sin"] = np.sin(2 * np.pi * hour / 24)
    f["hour_cos"] = np.cos(2 * np.pi * hour / 24)
    if use_funding and "funding_rate" in data.columns:
        fr = data["funding_rate"].astype("float64")
        f["funding"] = fr * 1e4  # en puntos básicos
        f["funding_mean_168"] = fr.rolling(168, min_periods=24).mean() * 1e4
        f["funding_z_720"] = _zscore(fr, 720, min_periods=168)
    if use_open_interest and "open_interest" in data.columns:
        loi = pd.Series(
            np.log(data["open_interest"].astype("float64").where(lambda x: x > 0).to_numpy()),
            index=data.index,
        )
        for k in (1, 4, 24):
            f[f"oi_chg_{k}"] = loi.diff(k)
        f["oi_z_168"] = _zscore(loi, 168)
        f["oi_price_div_24"] = f["oi_chg_24"] - f["ret_24"]
    return f.replace([np.inf, -np.inf], np.nan)


def build_labels(close: pd.Series, horizon: int) -> pd.Series:
    """1 si ``close[i + horizon] > close[i]``, 0 si no, NaN donde aún no se conoce."""
    fwd = close.shift(-horizon)
    y = (fwd > close).astype("float64")
    return y.where(fwd.notna())


def _make_model(kind: str, seed: int) -> Any:
    try:
        from sklearn.ensemble import HistGradientBoostingClassifier  # noqa: PLC0415
        from sklearn.linear_model import LogisticRegression  # noqa: PLC0415
        from sklearn.pipeline import make_pipeline  # noqa: PLC0415
        from sklearn.preprocessing import StandardScaler  # noqa: PLC0415
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise ImportError('ml_baseline requiere scikit-learn: pip install -e ".[ml]"') from exc
    if kind == "hgb":
        return HistGradientBoostingClassifier(
            max_iter=200,
            learning_rate=0.05,
            max_leaf_nodes=15,
            min_samples_leaf=100,
            l2_regularization=1.0,
            early_stopping=False,
            random_state=seed,
        )
    return make_pipeline(StandardScaler(), LogisticRegression(C=0.1, max_iter=1000))


def walk_forward_proba(
    features: pd.DataFrame,
    labels: pd.Series,
    *,
    model: str,
    horizon: int,
    train_bars: int,
    retrain_every: int,
    max_train_bars: int | None = None,
    seed: int = 0,
) -> pd.Series:
    """Probabilidad de subida fuera de muestra (NaN donde no hay modelo o rasgos)."""
    n = len(features)
    x = features.to_numpy(float)
    y = labels.to_numpy(float)
    feat_ok = np.isfinite(x).all(axis=1)
    out = np.full(n, np.nan)
    for t in range(train_bars, n, retrain_every):
        last = t - horizon  # última fila con etiqueta conocida al cierre de t
        first = 0 if max_train_bars is None else max(0, last + 1 - max_train_bars)
        rows = np.arange(first, last + 1)
        rows = rows[feat_ok[rows] & np.isfinite(y[rows])]
        block = np.arange(t, min(t + retrain_every, n))
        block = block[feat_ok[block]]
        if len(rows) < 100 or len(block) == 0 or len(np.unique(y[rows])) < 2:
            continue
        clf = _make_model(model, seed)
        clf.fit(x[rows], y[rows].astype(int))
        out[block] = clf.predict_proba(x[block])[:, 1]
    return pd.Series(out, index=features.index, name="proba_up")


@register
class MLBaselineStrategy(Strategy):
    """Clasificador walk-forward sobre rasgos OHLCV (logreg o gradient boosting)."""

    name = "ml_baseline"
    category = Category.ML
    description = "Clasificador ML walk-forward (logreg/hgb) sobre rasgos OHLCV"
    experimental = True
    params_model = MLBaselineParams
    params: MLBaselineParams

    def warmup_bars(self) -> int:
        return self.params.train_bars

    def predict_proba(self, data: pd.DataFrame) -> pd.Series:
        """Probabilidad de subida fuera de muestra para cada vela."""
        p = self.params
        return walk_forward_proba(
            build_features(data, p.use_funding, p.use_open_interest),
            build_labels(data["close"], p.horizon),
            model=p.model,
            horizon=p.horizon,
            train_bars=p.train_bars,
            retrain_every=p.retrain_every,
            max_train_bars=p.max_train_bars,
            seed=p.seed,
        )

    def compute_events(self, data: pd.DataFrame) -> Events:
        p = self.params
        proba = self.predict_proba(data)
        known = proba.notna()
        return Events(
            long_entry=known & (proba >= 0.5 + p.threshold),
            short_entry=known & (proba <= 0.5 - p.threshold),
            long_exit=known & (proba < 0.5),
            short_exit=known & (proba > 0.5),
            conviction=((proba - 0.5).abs() * 2).fillna(0.0),
        )
