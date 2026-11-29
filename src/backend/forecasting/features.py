"""
Construcción de variables (features) para predecir la ocupación de un recinto.

Cada fila describe el estado de un recinto en el instante t y el horizonte h (min);
el objetivo es la proporción de ocupación O(t + h) / C. Usar el horizonte como
variable permite que un solo modelo responda a cualquier tiempo de traslado.
"""
from functools import lru_cache

import holidays
import numpy as np
import pandas as pd

STEP_MIN = 5                                   # resolución de la serie (min)
HORIZONS_MIN = (15, 30, 45, 60, 90, 120)       # horizontes usados en el entrenamiento
WINDOWS_MIN = (15, 30, 60)                     # ventanas del historial reciente

FEATURES = [
    'hour', 'minute_of_day', 'weekday', 'is_weekend', 'is_holiday',
    'temperature', 'humidity',
    'occ_ratio', 'occ_mean_15', 'occ_mean_30', 'occ_mean_60', 'occ_delta_15',
    'capacity', 'avg_visit_min', 'horizon_min',
]
TARGET = 'target_ratio'


@lru_cache(maxsize=None)
def _peru_holidays(year: int):
    return holidays.country_holidays('PE', years=year)


def is_holiday(day) -> bool:
    return day in _peru_holidays(day.year)


def add_state_features(series: pd.DataFrame) -> pd.DataFrame:
    """
    Agrega las variables de estado a la serie de un recinto en un día.

    `series` tiene índice temporal regular (STEP_MIN) y columnas
    occ_ratio, temperature, humidity, capacity y avg_visit_min.
    """
    df = series.copy()
    idx = df.index
    df['hour'] = idx.hour
    df['minute_of_day'] = idx.hour * 60 + idx.minute
    df['weekday'] = idx.weekday
    df['is_weekend'] = (idx.weekday >= 5).astype(int)
    df['is_holiday'] = [int(is_holiday(t.date())) for t in idx]
    for w in WINDOWS_MIN:
        df[f'occ_mean_{w}'] = df['occ_ratio'].rolling(w // STEP_MIN, min_periods=1).mean()
    lag = 15 // STEP_MIN
    df['occ_delta_15'] = (df['occ_ratio'] - df['occ_ratio'].shift(lag)).fillna(0.0)
    return df


def build_training_rows(series: pd.DataFrame, horizons=HORIZONS_MIN) -> pd.DataFrame:
    """
    Genera filas (estado en t, horizonte h, ocupación en t + h) para un recinto.

    La serie se procesa día por día para que el objetivo nunca cruce el cierre.
    """
    frames = []
    for _, day in series.groupby(series.index.date):
        day = add_state_features(day)
        for h in horizons:
            future = day['occ_ratio'].shift(-(h // STEP_MIN))
            rows = day.assign(horizon_min=h, **{TARGET: future}).dropna(subset=[TARGET])
            frames.append(rows)
    if not frames:
        return pd.DataFrame(columns=FEATURES + [TARGET])
    out = pd.concat(frames)
    out.index.name = 'timestamp'
    return out.reset_index()


def feature_vector(state: dict) -> np.ndarray:
    """Ordena un diccionario de variables según FEATURES (para inferencia)."""
    return np.array([[float(state[name]) for name in FEATURES]], dtype=float)
