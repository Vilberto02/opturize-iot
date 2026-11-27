"""
Generador de series sintéticas de ocupación para entrenar el modelo de predicción.

El prototipo todavía no tiene un historial real suficiente, así que las series se
simulan con supuestos explícitos (todos ajustables en SimulationConfig):

* Llegadas: proceso de Poisson no homogéneo. La tasa sigue un perfil diario con un
  pico al mediodía y se multiplica por factores de fin de semana, feriado, clima y
  variación aleatoria del día.
* Permanencia: distribución lognormal con media igual a la duración media de visita
  del recinto (average_visit_duration_min).
* Capacidad: con el recinto lleno, la llegada se rechaza (barrera cerrada), igual
  que en el firmware.
* Demanda: la carga de pico (ocupación esperada / capacidad) es alta en el recinto
  de origen y baja en los destinos alternativos.
* Clima: temperatura con estacionalidad anual de Lima y ciclo diario; humedad
  inversa a la temperatura.

Estos supuestos deben declararse en el artículo; el modelo se reentrena con datos
reales cuando el historial de telemetría sea suficiente.
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

import numpy as np
import pandas as pd

from .features import STEP_MIN, is_holiday


@dataclass
class PlaceProfile:
    slug: str
    capacity: int
    avg_visit_min: float
    peak_load: float          # ocupación media esperada en el pico / capacidad (día laborable)


@dataclass
class SimulationConfig:
    open_hour: int = 9
    close_hour: int = 17
    peak_hour: float = 13.0
    peak_width_h: float = 2.2
    base_share: float = 0.25          # fracción de la tasa de pico fuera del pico
    weekend_factor: float = 1.45
    holiday_factor: float = 1.6
    day_sigma: float = 0.18           # variación lognormal entre días
    temp_effect: float = 0.03         # +3 % de demanda por cada °C sobre 21 °C
    stay_cv: float = 0.4              # coeficiente de variación de la permanencia
    origin_peak_load: float = 0.85
    alternative_peak_load: tuple = (0.25, 0.45)
    extra: dict = field(default_factory=dict)


def profiles_from_places(places, config: SimulationConfig, rng) -> list:
    """Crea un perfil por recinto a partir de los modelos TouristPlace."""
    out = []
    for p in places:
        if p.is_alternative_destination:
            load = rng.uniform(*config.alternative_peak_load)
        else:
            load = config.origin_peak_load
        out.append(PlaceProfile(p.slug, p.max_capacity, float(p.average_visit_duration_min), load))
    return out


def _weather(ts: datetime, rng):
    """Temperatura y humedad aproximadas de Lima (estacionalidad anual + ciclo diario)."""
    doy = ts.timetuple().tm_yday
    seasonal = 21.0 + 4.5 * np.cos(2 * np.pi * (doy - 40) / 365.0)   # máximo en febrero
    hour = ts.hour + ts.minute / 60
    diurnal = 2.5 * np.cos(2 * np.pi * (hour - 14) / 24.0)
    temp = seasonal + diurnal + rng.normal(0, 0.4)
    hum = float(np.clip(78 - 2.2 * (temp - 21) + rng.normal(0, 2.0), 45, 98))
    return round(float(temp), 1), round(hum, 1)


def _arrival_profile(minute_of_day: np.ndarray, cfg: SimulationConfig) -> np.ndarray:
    hours = minute_of_day / 60.0
    bump = np.exp(-0.5 * ((hours - cfg.peak_hour) / cfg.peak_width_h) ** 2)
    return cfg.base_share + (1 - cfg.base_share) * bump


def simulate_day(profile: PlaceProfile, day: date, cfg: SimulationConfig, rng) -> pd.DataFrame:
    """Simula un día de un recinto con resolución de 1 min y devuelve la serie cada STEP_MIN."""
    start = datetime.combine(day, datetime.min.time()) + timedelta(hours=cfg.open_hour)
    minutes = np.arange((cfg.close_hour - cfg.open_hour) * 60)
    minute_of_day = cfg.open_hour * 60 + minutes

    factor = rng.lognormal(0, cfg.day_sigma)
    if day.weekday() >= 5:
        factor *= cfg.weekend_factor
    if is_holiday(day):
        factor *= cfg.holiday_factor
    noon_temp, _ = _weather(start.replace(hour=13), rng)
    factor *= max(0.5, 1 + cfg.temp_effect * (noon_temp - 21))

    # Ley de Little: ocupación ≈ tasa de llegada × permanencia media
    peak_rate = profile.peak_load * profile.capacity / profile.avg_visit_min
    rates = peak_rate * factor * _arrival_profile(minute_of_day, cfg)

    sigma = np.sqrt(np.log(1 + cfg.stay_cv ** 2))
    mu = np.log(profile.avg_visit_min) - sigma ** 2 / 2
    departures = []          # minuto de salida de cada visitante presente
    rows = []
    for m, rate in zip(minutes, rates):
        departures = [d for d in departures if d > m]
        for _ in range(rng.poisson(rate)):
            if len(departures) < profile.capacity:
                departures.append(m + max(1.0, rng.lognormal(mu, sigma)))
        if m % STEP_MIN == 0:
            ts = start + timedelta(minutes=int(m))
            temp, hum = _weather(ts, rng)
            rows.append((ts, len(departures), temp, hum))

    df = pd.DataFrame(rows, columns=['timestamp', 'occupancy', 'temperature', 'humidity'])
    df['place_slug'] = profile.slug
    df['capacity'] = profile.capacity
    df['avg_visit_min'] = profile.avg_visit_min
    return df


def generate(profiles, start: date, days: int, cfg: SimulationConfig = None, seed: int = 42) -> pd.DataFrame:
    """Genera la serie sintética de todos los recintos para `days` días desde `start`."""
    cfg = cfg or SimulationConfig()
    rng = np.random.default_rng(seed)
    frames = [simulate_day(p, start + timedelta(days=i), cfg, rng)
              for i in range(days) for p in profiles]
    out = pd.concat(frames, ignore_index=True)
    out['source'] = 'synthetic'
    return out
