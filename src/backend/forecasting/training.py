"""
Entrenamiento y validación del modelo XGBoost de ocupación futura.

La validación es temporal (TimeSeriesSplit por días): cada partición entrena con
días anteriores y evalúa con días posteriores, sin mezclar futuro y pasado. Se
compara contra la línea base de persistencia (la ocupación no cambia en el horizonte).
"""
import itertools
import json
from datetime import datetime

import numpy as np
import pandas as pd
from sklearn.model_selection import TimeSeriesSplit
from xgboost import XGBRegressor

from .features import FEATURES, TARGET

DEFAULT_PARAMS = {
    'learning_rate': 0.05,
    'max_depth': 6,
    'n_estimators': 250,
    'subsample': 0.85,
    'colsample_bytree': 0.80,
}
TUNING_GRID = {
    'learning_rate': [0.05, 0.1],
    'max_depth': [4, 6, 8],
    'n_estimators': [150, 250, 400],
}


def make_model(params: dict, seed: int = 42) -> XGBRegressor:
    return XGBRegressor(objective='reg:squarederror', tree_method='hist',
                        random_state=seed, n_jobs=-1, **params)


def _metrics(y_true, y_pred, capacity) -> dict:
    err = y_pred - y_true
    return {
        'mae_ratio': float(np.mean(np.abs(err))),
        'rmse_ratio': float(np.sqrt(np.mean(err ** 2))),
        'mae_visitors': float(np.mean(np.abs(err * capacity))),
    }


def _day_folds(table: pd.DataFrame, n_splits: int):
    days = np.array(sorted(table['timestamp'].dt.date.unique()))
    day_of_row = table['timestamp'].dt.date.to_numpy()
    for train_days, test_days in TimeSeriesSplit(n_splits=n_splits).split(days):
        yield np.isin(day_of_row, days[train_days]), np.isin(day_of_row, days[test_days])


def cross_validate(table: pd.DataFrame, params: dict, n_splits: int = 5, seed: int = 42) -> dict:
    """Valida en orden temporal; devuelve métricas del modelo y de la persistencia."""
    X, y = table[FEATURES], table[TARGET].to_numpy()
    preds = np.full(len(table), np.nan)
    for train_mask, test_mask in _day_folds(table, n_splits):
        model = make_model(params, seed).fit(X[train_mask], y[train_mask])
        preds[test_mask] = np.clip(model.predict(X[test_mask]), 0, 1)

    evaluated = ~np.isnan(preds)
    ev = table[evaluated]
    p, t, cap = preds[evaluated], y[evaluated], ev['capacity'].to_numpy()
    base = ev['occ_ratio'].to_numpy()
    by_h = {}
    for h, idx in ev.groupby('horizon_min').indices.items():
        by_h[int(h)] = {'model': _metrics(t[idx], p[idx], cap[idx]),
                        'persistence': _metrics(t[idx], base[idx], cap[idx])}
    return {
        'model': _metrics(t, p, cap),
        'persistence': _metrics(t, base, cap),
        'by_horizon': by_h,
        'rows_evaluated': int(evaluated.sum()),
    }


def tune(table: pd.DataFrame, n_splits: int = 5, seed: int = 42):
    """Búsqueda en rejilla con la misma validación temporal; minimiza el MAE."""
    best = None
    keys = list(TUNING_GRID)
    for values in itertools.product(*TUNING_GRID.values()):
        params = {**DEFAULT_PARAMS, **dict(zip(keys, values))}
        cv = cross_validate(table, params, n_splits, seed)
        if best is None or cv['model']['mae_ratio'] < best[1]['model']['mae_ratio']:
            best = (params, cv)
    return best


def train(table: pd.DataFrame, model_path, meta_path, params: dict = None,
          n_splits: int = 5, seed: int = 42, do_tune: bool = False) -> dict:
    """Valida, entrena el modelo final con todos los datos y guarda modelo + metadatos."""
    if do_tune:
        params, cv = tune(table, n_splits, seed)
    else:
        params = params or DEFAULT_PARAMS
        cv = cross_validate(table, params, n_splits, seed)

    model = make_model(params, seed).fit(table[FEATURES], table[TARGET])
    model.save_model(str(model_path))

    meta = {
        'trained_at': datetime.now().isoformat(timespec='seconds'),
        'features': FEATURES,
        'params': params,
        'n_splits': n_splits,
        'seed': seed,
        'rows': int(len(table)),
        'sources': table['source'].value_counts().to_dict() if 'source' in table else {},
        'period': [str(table['timestamp'].min()), str(table['timestamp'].max())],
        'cv': cv,
    }
    with open(meta_path, 'w', encoding='utf-8') as f:
        json.dump(meta, f, ensure_ascii=False, indent=2)
    return meta
