"""Adaptador para los datos del descargador independiente ``bybit_downloader.py``.

Ese descargador guarda (en ``<raíz>/``):

- ``kline/<SYMBOL>_<intervalo Bybit>.parquet``: ``timestamp`` (ms UTC, apertura de la vela),
  ``datetime``, ``open, high, low, close, volume, turnover``.
- ``funding/<SYMBOL>_hist.parquet``: ``timestamp`` (ms UTC), ``datetime``, ``funding_rate``.
- ``open_interest/<SYMBOL>_<5min|15min|30min|1h|4h|1d>.parquet``: ``timestamp``,
  ``datetime``, ``open_interest``. El motor no lo usa; ``downloader_extras`` lo alinea como
  rasgo opcional para estrategias (p. ej. ``ml_baseline``).

Si no tenía ``pyarrow`` los archivos son ``.csv`` con las mismas columnas.

Este módulo los convierte al formato de ``bql``: ``data/processed/<SYMBOL>_<tf>.parquet``
(limpio y validado con ``import_ohlcv``) y ``data/processed/<SYMBOL>_funding.parquet``
(índice UTC y columna ``funding_rate``, el formato que lee ``load_funding``).
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from bybit_quant_lab.data.downloader import funding_path
from bybit_quant_lab.data.importers import import_ohlcv
from bybit_quant_lab.data.storage import save_dataset
from bybit_quant_lab.data.validation import DataQualityReport
from bybit_quant_lab.timeframes import TIMEFRAMES, validate_timeframe


@dataclass
class ImportSummary:
    """Resultado de importar un símbolo."""

    symbol: str
    ohlcv_path: Path
    report: DataQualityReport
    funding_path: Path | None
    funding_rows: int


def _find(base: Path) -> Path | None:
    for ext in (".parquet", ".csv"):
        p = base.with_suffix(ext)
        if p.exists():
            return p
    return None


def _read(path: Path) -> pd.DataFrame:
    return pd.read_parquet(path) if path.suffix == ".parquet" else pd.read_csv(path)


def kline_source(source_dir: Path, symbol: str, timeframe: str) -> Path | None:
    """Archivo de velas del descargador para ``timeframe`` (formato interno, p. ej. ``1h``)."""
    interval = TIMEFRAMES[validate_timeframe(timeframe)][0]
    return _find(Path(source_dir) / "kline" / f"{symbol.upper()}_{interval}")


def funding_source(source_dir: Path, symbol: str) -> Path | None:
    """Archivo de funding del descargador (o ``None`` si no existe)."""
    return _find(Path(source_dir) / "funding" / f"{symbol.upper()}_hist")


OI_INTERVALS = {"5m": "5min", "15m": "15min", "30m": "30min", "1h": "1h", "4h": "4h", "1d": "1d"}


def open_interest_source(source_dir: Path, symbol: str, timeframe: str) -> Path | None:
    """Archivo de open interest del descargador para ``timeframe`` (o ``None``)."""
    it = OI_INTERVALS.get(validate_timeframe(timeframe))
    return _find(Path(source_dir) / "open_interest" / f"{symbol.upper()}_{it}") if it else None


def _ts_series(path: Path, column: str) -> pd.Series:
    raw = _read(path)
    if "timestamp" not in raw.columns or column not in raw.columns:
        raise ValueError(f"{path}: se esperaban columnas 'timestamp' y '{column}'")
    idx = pd.DatetimeIndex(pd.to_datetime(raw["timestamp"].astype("int64"), unit="ms", utc=True))
    s = pd.Series(raw[column].astype("float64").to_numpy(), index=idx, name=column)
    return s[~s.index.duplicated(keep="last")].sort_index()


def align_backward(series: pd.Series, index: pd.DatetimeIndex, lag_bars: int = 0) -> pd.Series:
    """Último valor con marca ``<=`` apertura de cada vela, desplazado ``lag_bars`` velas.

    Sin anticipación: el valor asignado a la vela con apertura ``t`` se publicó en ``t`` o
    antes, por lo que se conoce al cierre de la vela.
    """
    left = pd.DataFrame({"t": index.as_unit("ns")})
    right = pd.DataFrame(
        {"t": pd.DatetimeIndex(series.index).as_unit("ns"), "v": series.to_numpy(float)}
    ).sort_values("t")
    merged = pd.merge_asof(left, right, on="t", direction="backward")
    out = pd.Series(merged["v"].to_numpy(), index=index, name=series.name)
    return out.shift(lag_bars) if lag_bars else out


def downloader_extras(
    source_dir: Path, symbol: str, timeframe: str, index: pd.DatetimeIndex
) -> pd.DataFrame:
    """Columnas opcionales ``funding_rate`` y ``open_interest`` alineadas a ``index``.

    - ``funding_rate``: última tasa liquidada con marca ``<=`` apertura de la vela.
    - ``open_interest``: se desplaza una vela adicional por prudencia, porque la marca del
      endpoint puede referirse al inicio del intervalo agregado.

    Solo se incluyen las columnas cuyos archivos existen.
    """
    out = pd.DataFrame(index=index)
    fsrc = funding_source(source_dir, symbol)
    if fsrc is not None:
        out["funding_rate"] = align_backward(_ts_series(fsrc, "funding_rate"), index)
    osrc = open_interest_source(source_dir, symbol, timeframe)
    if osrc is not None:
        out["open_interest"] = align_backward(_ts_series(osrc, "open_interest"), index, lag_bars=1)
    return out


def import_funding_file(path: Path, symbol: str, data_dir: Path) -> tuple[Path, int]:
    """Convierte un archivo de funding del descargador al formato de ``load_funding``."""
    raw = _read(Path(path))
    if "timestamp" not in raw.columns or "funding_rate" not in raw.columns:
        raise ValueError(f"{path}: se esperaban columnas 'timestamp' y 'funding_rate'")
    idx = pd.DatetimeIndex(pd.to_datetime(raw["timestamp"].astype("int64"), unit="ms", utc=True))
    frame = pd.DataFrame(
        {"funding_rate": raw["funding_rate"].astype("float64").to_numpy()},
        index=idx.rename("funding_time"),
    )
    frame = frame[~frame.index.duplicated(keep="last")].sort_index()
    out = funding_path(data_dir, symbol)
    save_dataset(
        frame,
        out,
        {
            "source": "bybit_downloader",
            "origin_file": str(Path(path).resolve()),
            "endpoint": "/v5/market/funding/history",
            "symbol": symbol.upper(),
            "synthetic": False,
        },
    )
    return out, len(frame)


def import_from_downloader(
    source_dir: Path, symbol: str, timeframe: str, data_dir: Path, funding: bool = True
) -> ImportSummary:
    """Importa velas (y funding si existe) de un símbolo desde la carpeta del descargador."""
    src = kline_source(source_dir, symbol, timeframe)
    if src is None:
        interval = TIMEFRAMES[timeframe][0]
        raise FileNotFoundError(
            f"No hay velas de {symbol.upper()} {timeframe} en {Path(source_dir) / 'kline'} "
            f"(se buscó {symbol.upper()}_{interval}.parquet/.csv)"
        )
    ohlcv_path, report = import_ohlcv(src, symbol, timeframe, data_dir, time_column="timestamp")
    fpath, frows = None, 0
    fsrc = funding_source(source_dir, symbol) if funding else None
    if fsrc is not None:
        fpath, frows = import_funding_file(fsrc, symbol, data_dir)
    return ImportSummary(symbol.upper(), ohlcv_path, report, fpath, frows)
