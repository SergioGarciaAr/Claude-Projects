"""Registro de estrategias por nombre."""

from __future__ import annotations

from typing import Any

from bybit_quant_lab.strategies.base import Strategy

_REGISTRY: dict[str, type[Strategy]] = {}


def register(cls: type[Strategy]) -> type[Strategy]:
    """Decorador que registra una estrategia por su atributo ``name``."""
    if cls.name in _REGISTRY and _REGISTRY[cls.name] is not cls:
        raise ValueError(f"Estrategia duplicada: {cls.name}")
    _REGISTRY[cls.name] = cls
    return cls


def available_strategies(include_experimental: bool = False) -> list[str]:
    """Nombres de estrategias registradas, en orden de registro.

    Por defecto excluye las experimentales (p. ej. ``ml_baseline``), de modo que las
    comparaciones por defecto siguen usando las diez estrategias clásicas.
    """
    return [n for n, c in _REGISTRY.items() if include_experimental or not c.experimental]


def get_strategy_class(name: str) -> type[Strategy]:
    """Clase de estrategia por nombre."""
    try:
        return _REGISTRY[name]
    except KeyError as exc:
        raise KeyError(
            f"Estrategia desconocida: {name!r}. Disponibles: {available_strategies()}"
        ) from exc


def create_strategy(name: str, params: dict[str, Any] | None = None) -> Strategy:
    """Instancia una estrategia registrada con parámetros validados."""
    return get_strategy_class(name)(params or {})
