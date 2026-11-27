"""
Preparación del conjunto de datos: series crudas -> serie regular -> filas de entrenamiento.

Una serie cruda tiene columnas timestamp, place_slug, occupancy, capacity,
temperature, humidity y avg_visit_min (sintética o leída de TelemetryLog).
"""
import pandas as pd
from django.utils import timezone

from .features import STEP_MIN, build_training_rows

RAW_COLUMNS = ['timestamp', 'place_slug', 'occupancy', 'capacity', 'temperature', 'humidity', 'avg_visit_min']


def regularize(raw: pd.DataFrame) -> dict:
    """Lleva cada recinto a una rejilla de STEP_MIN minutos (último valor conocido)."""
    out = {}
    for slug, g in raw.groupby('place_slug'):
        g = g.sort_values('timestamp').set_index('timestamp')
        grid = []
        for _, day in g.groupby(g.index.date):
            r = day[['occupancy', 'capacity', 'temperature', 'humidity', 'avg_visit_min']]
            r = r.resample(f'{STEP_MIN}min').last().ffill()
            grid.append(r)
        s = pd.concat(grid)
        s['occ_ratio'] = (s['occupancy'] / s['capacity']).clip(0, 1)
        s[['temperature', 'humidity']] = s[['temperature', 'humidity']].ffill().bfill().fillna({'temperature': 21.0, 'humidity': 75.0})
        out[slug] = s
    return out


def training_table(raw: pd.DataFrame) -> pd.DataFrame:
    """Filas de entrenamiento de todos los recintos, ordenadas por tiempo."""
    frames = []
    for slug, series in regularize(raw).items():
        rows = build_training_rows(series)
        rows['place_slug'] = slug
        frames.append(rows)
    table = pd.concat(frames, ignore_index=True)
    return table.sort_values('timestamp', kind='stable').reset_index(drop=True)


def real_telemetry() -> pd.DataFrame:
    """Lee TelemetryLog y lo convierte en una serie cruda (hora local, sin zona)."""
    from places.models import TelemetryLog

    logs = TelemetryLog.objects.select_related('place').order_by('timestamp')
    rows = [(
        timezone.localtime(log.timestamp).replace(tzinfo=None),
        log.place.slug, log.occupancy, log.max_capacity,
        log.temperature, log.humidity, float(log.place.average_visit_duration_min),
    ) for log in logs]
    df = pd.DataFrame(rows, columns=RAW_COLUMNS)
    df['source'] = 'real'
    return df
