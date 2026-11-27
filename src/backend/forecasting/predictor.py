"""
Predicción de la ocupación de un recinto en t + h minutos.

Si el modelo no está entrenado, devuelve la ocupación actual (persistencia) e
indica source='fallback', para que el resto del sistema siga funcionando.
"""
import json
from datetime import timedelta
from pathlib import Path

import numpy as np
from django.conf import settings
from django.utils import timezone

from .features import HORIZONS_MIN, STEP_MIN, WINDOWS_MIN, feature_vector, is_holiday

ARTIFACTS_DIR = Path(getattr(settings, 'FORECAST_ARTIFACTS_DIR', Path(__file__).resolve().parent / 'artifacts'))
MODEL_PATH = ARTIFACTS_DIR / 'occupancy_xgb.json'
META_PATH = ARTIFACTS_DIR / 'occupancy_xgb_meta.json'

_cache = {'mtime': None, 'model': None, 'meta': None}


def load_model():
    """Carga el modelo y lo vuelve a leer si el archivo cambió (p. ej., tras reentrenar)."""
    if not MODEL_PATH.exists():
        return None, None
    mtime = MODEL_PATH.stat().st_mtime
    if _cache['mtime'] != mtime:
        from xgboost import XGBRegressor
        model = XGBRegressor()
        model.load_model(str(MODEL_PATH))
        meta = json.loads(META_PATH.read_text(encoding='utf-8')) if META_PATH.exists() else {}
        _cache.update(mtime=mtime, model=model, meta=meta)
    return _cache['model'], _cache['meta']


def current_state(place, now=None) -> dict:
    """Variables de estado del recinto en `now` a partir de su telemetría reciente."""
    now = timezone.localtime(now or timezone.now())
    capacity = max(1, place.max_capacity)
    ratio = min(1.0, place.current_occupancy / capacity)
    # Misma rejilla que en el entrenamiento: un valor cada STEP_MIN, el último conocido.
    steps = max(WINDOWS_MIN) // STEP_MIN
    since = now - timedelta(minutes=max(WINDOWS_MIN))
    logs = list(place.telemetry_logs.filter(timestamp__gte=since, timestamp__lte=now)
                .order_by('timestamp').values_list('timestamp', 'occupancy', 'max_capacity'))
    grid = []                                   # grid[0] = ahora, grid[k] = hace k pasos
    for k in range(steps):
        t_k = now - timedelta(minutes=k * STEP_MIN)
        known = [o / max(1, c) for t, o, c in logs if t <= t_k]
        grid.append(ratio if k == 0 else (known[-1] if known else None))
    grid = [g if g is not None else ratio for g in grid]   # sin historial: se asume estable

    def window_mean(minutes):
        return float(np.mean(grid[:minutes // STEP_MIN]))

    lag = 15 // STEP_MIN
    state = {
        'hour': now.hour,
        'minute_of_day': now.hour * 60 + now.minute,
        'weekday': now.weekday(),
        'is_weekend': int(now.weekday() >= 5),
        'is_holiday': int(is_holiday(now.date())),
        'temperature': place.current_temperature if place.current_temperature is not None else 21.0,
        'humidity': place.current_humidity if place.current_humidity is not None else 75.0,
        'occ_ratio': ratio,
        'occ_delta_15': ratio - grid[lag],
        'capacity': capacity,
        'avg_visit_min': float(place.average_visit_duration_min),
    }
    for w in WINDOWS_MIN:
        state[f'occ_mean_{w}'] = window_mean(w)
    return state


def predict_occupancy(place, horizon_min: float, now=None) -> dict:
    """Ocupación esperada del recinto dentro de `horizon_min` minutos."""
    horizon = float(np.clip(horizon_min, min(HORIZONS_MIN), max(HORIZONS_MIN)))
    state = current_state(place, now)
    model, meta = load_model()
    if model is None:
        ratio, source = state['occ_ratio'], 'fallback'
    else:
        state['horizon_min'] = horizon
        ratio = float(np.clip(model.predict(feature_vector(state))[0], 0, 1))
        source = 'model'
    return {
        'place_id': place.id,
        'horizon_min': horizon,
        'predicted_ratio': round(ratio, 4),
        'predicted_occupancy': int(round(ratio * state['capacity'])),
        'capacity': state['capacity'],
        'current_occupancy': place.current_occupancy,
        'source': source,
        'model_trained_at': (meta or {}).get('trained_at'),
    }
