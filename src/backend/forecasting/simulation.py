"""
Simulación de eventos discretos para evaluar la redistribución de visitantes (Sección II-F.5).

Modela una jornada de fin de semana (9:00 a 17:00 h, resolución de 1 min) en el recinto
de origen (Huaca Pucllana) y los destinos alternativos registrados:

* Llegadas: proceso de Poisson no homogéneo reutilizando el perfil horario y climático
  de `forecasting/synthetic.py`, con una carga de pico en el origen que lo lleva a
  saturarse y demanda basal propia en los destinos alternativos.
* Permanencia: distribución lognormal con media `average_visit_duration_min` por recinto.
* Desvío persuasivo: mientras el origen está en estado AMARILLO (>= 70 % de capacidad)
  o ROJO (100 %), cada visitante que arriba al origen acepta la primera recomendación
  de la estrategia activa (M1, M2, M3 o M4) con probabilidad `acceptance_rate` (0.667,
  obtenida en la evaluación con usuarios de la Sección III-D) y se traslada durante
  `t_i` minutos hacia el destino sugerido.
* Rechazo por aforo lleno: quien intenta ingresar a un recinto en estado ROJO (barrera
  cerrada) se contabiliza como ingreso rechazado.
* Semillas fijas y números aleatorios comunes: cada repetición `r` comparte exactamente
  el mismo flujo exógeno de llegadas, clima, factores de permanencia y decisiones de
  aceptación entre los cinco escenarios, habilitando el contraste pareado (Sección II-F.6).
"""
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
from scipy import stats

from recommendations.services import STRATEGIES, calculate_distance_km, motivation_score
from .features import FEATURES, HORIZONS_MIN, STEP_MIN, WINDOWS_MIN, is_holiday
from .predictor import load_model
from .synthetic import SimulationConfig, _arrival_profile, _weather

SCENARIOS = ('NONE',) + STRATEGIES
SCENARIO_LABELS = {
    'NONE': 'Sin recomendador',
    'M1': 'M1 (proximidad)',
    'M2': 'M2 (cupos libres)',
    'M3': 'M3 (Fogg actual)',
    'M4': 'M4 (Fogg predicho)',
}
DEFAULT_ACCEPTANCE_RATE = 0.667  # 30/45 participantes ("sí" en Sección III-D)


@dataclass(frozen=True)
class SiteSpec:
    id: int
    slug: str
    name: str
    capacity: int
    warning_threshold_pct: float
    avg_visit_min: float
    latitude: float
    longitude: float
    is_alternative: bool
    peak_load: float


@dataclass
class RedistributionConfig:
    runs: int = 30
    acceptance_rate: float = DEFAULT_ACCEPTANCE_RATE
    seed: int = 42
    start_date: date = date(2025, 6, 7)       # sábado inicial para muestrear fines de semana
    origin_peak_load: float = 1.35            # tasa que satura el origen en fin de semana
    alternative_peak_load: tuple = (0.06, 0.12)  # demanda basal baja en atractivos menos visitados
    sim: SimulationConfig = field(default_factory=SimulationConfig)


@dataclass
class ExogenousDay:
    run_index: int
    seed: int
    day: date
    weather_temp: np.ndarray                  # (T,)
    weather_hum: np.ndarray                   # (T,)
    arrivals_count: dict                      # slug -> np.ndarray (T,) int
    arrival_u_accept: dict                    # slug -> list[np.ndarray] por minuto
    arrival_stay_factor: dict                 # slug -> list[np.ndarray] por minuto


def traffic_state_for(occupancy: int, capacity: int, warning_pct: float = 70.0) -> str:
    """Replica exactamente la regla de semáforo de TouristPlace.update_occupancy_and_state."""
    if occupancy >= capacity:
        return 'ROJO'
    pct = round((occupancy / capacity) * 100.0, 1) if capacity > 0 else 0.0
    if pct >= warning_pct:
        return 'AMARILLO'
    return 'VERDE'


def compute_hhi(visits_by_site: list[int] | np.ndarray) -> float:
    """Índice de Herfindahl-Hirschman HHI = sum(s_i^2), con s_i en porcentaje (2500 a 10000)."""
    arr = np.asarray(visits_by_site, dtype=float)
    total = float(arr.sum())
    if total <= 0:
        return 0.0
    shares_pct = (arr / total) * 100.0
    return float(np.sum(shares_pct ** 2))


def sites_from_places(places, cfg: RedistributionConfig) -> list[SiteSpec]:
    """Construye las especificaciones de recintos respetando el orden de TouristPlace."""
    rng = np.random.default_rng(cfg.seed)
    # Asignar cargas de pico deterministas por orden de id (igual que generate_synthetic_occupancy)
    by_id = sorted(places, key=lambda p: p.id)
    loads = {}
    for p in by_id:
        if p.is_alternative_destination:
            loads[p.id] = float(rng.uniform(*cfg.alternative_peak_load))
        else:
            loads[p.id] = float(cfg.origin_peak_load)

    # Conservar el orden alfabético por nombre de TouristPlace.Meta.ordering para desempates idénticos
    ordered = sorted(places, key=lambda p: p.name)
    return [
        SiteSpec(
            id=p.id,
            slug=p.slug,
            name=p.name,
            capacity=int(p.max_capacity),
            warning_threshold_pct=float(p.warning_threshold_pct),
            avg_visit_min=float(p.average_visit_duration_min),
            latitude=float(p.latitude) if p.latitude is not None else None,
            longitude=float(p.longitude) if p.longitude is not None else None,
            is_alternative=bool(p.is_alternative_destination),
            peak_load=loads[p.id],
        )
        for p in ordered
    ]


def weekend_dates(start: date, count: int) -> list[date]:
    """Devuelve `count` fechas consecutivas de fin de semana (sábado/domingo) desde `start`."""
    days = []
    cur = start
    while len(days) < count:
        if cur.weekday() >= 5:
            days.append(cur)
        cur += timedelta(days=1)
    return days


def generate_exogenous_day(sites: list[SiteSpec], day: date, run_index: int,
                           seed: int, cfg: RedistributionConfig) -> ExogenousDay:
    """Pre-genera llegadas, clima, permanencias y decisiones de aceptación de una repetición."""
    rng = np.random.default_rng(seed)
    sim = cfg.sim
    total_min = (sim.close_hour - sim.open_hour) * 60
    start_ts = datetime.combine(day, datetime.min.time()) + timedelta(hours=sim.open_hour)
    minutes = np.arange(total_min)
    minute_of_day = sim.open_hour * 60 + minutes

    weather_temp = np.empty(total_min, dtype=float)
    weather_hum = np.empty(total_min, dtype=float)
    for m in minutes:
        t_m, h_m = _weather(start_ts + timedelta(minutes=int(m)), rng)
        weather_temp[m] = t_m
        weather_hum[m] = h_m

    noon_idx = min(total_min - 1, max(0, (13 - sim.open_hour) * 60))
    noon_temp = float(weather_temp[noon_idx])
    profile_curve = _arrival_profile(minute_of_day, sim)

    sigma = float(np.sqrt(np.log(1.0 + sim.stay_cv ** 2)))
    mu_unit = -0.5 * sigma ** 2  # factor lognormal de media 1.0

    arrivals_count = {}
    arrival_u_accept = {}
    arrival_stay_factor = {}

    for site in sites:
        day_factor = float(rng.lognormal(0.0, sim.day_sigma))
        if day.weekday() >= 5:
            day_factor *= sim.weekend_factor
        if is_holiday(day):
            day_factor *= sim.holiday_factor
        day_factor *= max(0.5, 1.0 + sim.temp_effect * (noon_temp - 21.0))

        peak_rate = site.peak_load * site.capacity / site.avg_visit_min
        rates = peak_rate * day_factor * profile_curve
        counts = rng.poisson(rates)

        u_list = []
        stay_list = []
        for k in counts:
            if k > 0:
                u_list.append(rng.random(int(k)))
                stay_list.append(rng.lognormal(mu_unit, sigma, size=int(k)))
            else:
                u_list.append(np.empty(0, dtype=float))
                stay_list.append(np.empty(0, dtype=float))

        arrivals_count[site.slug] = counts
        arrival_u_accept[site.slug] = u_list
        arrival_stay_factor[site.slug] = stay_list

    return ExogenousDay(
        run_index=run_index,
        seed=seed,
        day=day,
        weather_temp=weather_temp,
        weather_hum=weather_hum,
        arrivals_count=arrivals_count,
        arrival_u_accept=arrival_u_accept,
        arrival_stay_factor=arrival_stay_factor,
    )


def _predict_arrival_occupancies(candidates: list[SiteSpec], minute_idx: int,
                                 ts: datetime, temp: float, hum: float,
                                 occ_now: dict[str, int], occ_history: dict[str, np.ndarray],
                                 transit_by_slug: dict[str, int], model) -> dict[str, int]:
    """Predice la ocupación a la llegada de cada candidato replicando `predictor.predict_occupancy`."""
    if model is None or not candidates:
        return {
            c.slug: int(round(min(1.0, occ_now[c.slug] / max(1, c.capacity)) * max(1, c.capacity)))
            for c in candidates
        }

    steps = max(WINDOWS_MIN) // STEP_MIN
    lag = 15 // STEP_MIN
    holiday_flag = int(is_holiday(ts.date()))
    weekend_flag = int(ts.weekday() >= 5)
    hour = ts.hour
    minute_of_day = ts.hour * 60 + ts.minute
    weekday = ts.weekday()

    rows = np.empty((len(candidates), len(FEATURES)), dtype=float)
    for idx, c in enumerate(candidates):
        cap = max(1, c.capacity)
        ratio = min(1.0, occ_now[c.slug] / cap)
        hist = occ_history[c.slug]
        # Misma rejilla de STEP_MIN minutos hacia atrás que predictor.current_state
        grid = [ratio]
        for k in range(1, steps):
            past_m = minute_idx - k * STEP_MIN
            if past_m >= 0:
                grid.append(min(1.0, float(hist[past_m]) / cap))
            else:
                grid.append(ratio)

        mean_15 = float(np.mean(grid[:15 // STEP_MIN]))
        mean_30 = float(np.mean(grid[:30 // STEP_MIN]))
        mean_60 = float(np.mean(grid[:60 // STEP_MIN]))
        delta_15 = ratio - grid[lag]
        horizon = float(np.clip(transit_by_slug[c.slug], min(HORIZONS_MIN), max(HORIZONS_MIN)))

        rows[idx] = [
            hour, minute_of_day, weekday, weekend_flag, holiday_flag,
            temp, hum,
            ratio, mean_15, mean_30, mean_60, delta_15,
            cap, c.avg_visit_min, horizon,
        ]

    preds = np.clip(model.predict(rows), 0.0, 1.0)
    return {
        c.slug: int(round(float(preds[idx]) * max(1, c.capacity)))
        for idx, c in enumerate(candidates)
    }


def choose_destination(origin: SiteSpec, alternatives: list[SiteSpec], strategy: str,
                       minute_idx: int, ts: datetime, temp: float, hum: float,
                       occ_now: dict[str, int], occ_history: dict[str, np.ndarray],
                       dist_by_slug: dict[str, float], transit_by_slug: dict[str, int],
                       model, close_hour: int | None = None) -> SiteSpec | None:
    """Selecciona el primer destino alternativo según la estrategia M1, M2, M3 o M4."""
    if not alternatives:
        return None

    if strategy == 'M1':
        candidates = alternatives
    else:
        green = [
            alt for alt in alternatives
            if traffic_state_for(occ_now[alt.slug], alt.capacity, alt.warning_threshold_pct) == 'VERDE'
        ]
        if not green:
            # Respaldo: destinos alternativos que no estén llenos (nunca un recinto en ROJO).
            green = [
                alt for alt in alternatives
                if alt.is_alternative and occ_now[alt.slug] < alt.capacity
            ]
        candidates = green

    # Se excluyen los recintos que estarán cerrados a la llegada del turista.
    close_minute = (close_hour * 60) if close_hour is not None else None
    if close_minute is not None:
        now_minute = ts.hour * 60 + ts.minute
        candidates = [alt for alt in candidates if now_minute + transit_by_slug[alt.slug] < close_minute]

    if strategy == 'M4':
        pred_occ = _predict_arrival_occupancies(
            candidates, minute_idx, ts, temp, hum, occ_now, occ_history, transit_by_slug, model
        )
        # Se excluyen los destinos con saturación proyectada a la llegada (Ô_i >= C_i).
        candidates = [alt for alt in candidates if pred_occ[alt.slug] < alt.capacity]
    else:
        pred_occ = {}

    if not candidates:
        return None

    scored = []
    for alt in candidates:
        dist_km = dist_by_slug[alt.slug]
        transit_min = transit_by_slug[alt.slug]
        free_slots = max(0, alt.capacity - occ_now[alt.slug])
        ability = max(0.2, min(1.0, 1.0 - (transit_min / 60.0)))

        if strategy == 'M1':
            rank = -dist_km
        elif strategy == 'M2':
            rank = free_slots / max(1, alt.capacity)
        elif strategy == 'M3':
            m_now = motivation_score(free_slots, alt.capacity)
            rank = round(m_now * ability, 2)
        elif strategy == 'M4':
            free_arrival = max(0, alt.capacity - pred_occ[alt.slug])
            m_arr = motivation_score(free_arrival, alt.capacity)
            rank = round(m_arr * ability, 2)
        else:
            raise ValueError(f'Estrategia desconocida: {strategy}')
        scored.append((rank, alt))

    # Orden estable de mayor a menor (desempata en el mismo orden que TouristPlace.Meta.ordering)
    scored.sort(key=lambda pair: pair[0], reverse=True)
    return scored[0][1]


def simulate_single_run(sites: list[SiteSpec], exo: ExogenousDay, scenario: str,
                        cfg: RedistributionConfig, model=None) -> dict:
    """Ejecuta una jornada (9:00 a 17:00 h) para un escenario y devuelve métricas y curva del origen."""
    if scenario not in SCENARIOS:
        raise ValueError(f'Escenario desconocido: {scenario}')

    origins = [s for s in sites if not s.is_alternative]
    origin = origins[0] if origins else sites[0]
    alternatives = [s for s in sites if s.slug != origin.slug]

    dist_by_slug = {
        alt.slug: calculate_distance_km(origin.latitude, origin.longitude, alt.latitude, alt.longitude)
        for alt in alternatives
    }
    transit_by_slug = {
        alt.slug: max(5, int(dist_by_slug[alt.slug] * 4))
        for alt in alternatives
    }

    sim = cfg.sim
    total_min = (sim.close_hour - sim.open_hour) * 60
    start_ts = datetime.combine(exo.day, datetime.min.time()) + timedelta(hours=sim.open_hour)

    departures = {s.slug: [] for s in sites}
    in_transit = {m: [] for m in range(total_min)}  # minuto_llegada -> list[(dest_site, stay_factor)]
    occ_history = {s.slug: np.zeros(total_min, dtype=int) for s in sites}
    visits = {s.slug: 0 for s in sites}

    origin_red_minutes = 0
    origin_alert_minutes = 0
    origin_rejected = 0
    alt_rejected = 0
    redirected_count = 0

    for m in range(total_min):
        ts = start_ts + timedelta(minutes=m)
        temp = float(exo.weather_temp[m])
        hum = float(exo.weather_hum[m])

        # 1. Salidas de visitantes que completaron su permanencia
        for s in sites:
            departures[s.slug] = [d for d in departures[s.slug] if d > m]

        # 2. Llegadas de visitantes previamente desviados cuyo traslado culmina en m
        for dest, stay_factor in in_transit[m]:
            if len(departures[dest.slug]) < dest.capacity:
                stay = max(1.0, dest.avg_visit_min * stay_factor)
                departures[dest.slug].append(m + stay)
                visits[dest.slug] += 1
            else:
                alt_rejected += 1

        # 3. Llegadas locales exógenas a los destinos alternativos
        for alt in alternatives:
            for stay_factor in exo.arrival_stay_factor[alt.slug][m]:
                if len(departures[alt.slug]) < alt.capacity:
                    stay = max(1.0, alt.avg_visit_min * float(stay_factor))
                    departures[alt.slug].append(m + stay)
                    visits[alt.slug] += 1
                else:
                    alt_rejected += 1

        # 4. Llegadas exógenas al recinto de origen y regla de desvío persuasivo
        u_arr = exo.arrival_u_accept[origin.slug][m]
        stay_arr = exo.arrival_stay_factor[origin.slug][m]
        cached_choice = None
        cached_occ_tuple = None

        for u_val, stay_factor in zip(u_arr, stay_arr):
            occ_origin = len(departures[origin.slug])
            origin_state = traffic_state_for(occ_origin, origin.capacity, origin.warning_threshold_pct)

            if scenario != 'NONE' and origin_state in ('AMARILLO', 'ROJO') and float(u_val) < cfg.acceptance_rate:
                occ_now = {s.slug: len(departures[s.slug]) for s in sites}
                occ_tuple = tuple(occ_now[alt.slug] for alt in alternatives)
                if cached_occ_tuple != occ_tuple:
                    cached_choice = choose_destination(
                        origin, alternatives, scenario, m, ts, temp, hum,
                        occ_now, occ_history, dist_by_slug, transit_by_slug, model,
                        close_hour=sim.close_hour,
                    )
                    cached_occ_tuple = occ_tuple

                if cached_choice is not None:
                    redirected_count += 1
                    arr_min = m + transit_by_slug[cached_choice.slug]
                    if arr_min < total_min:
                        in_transit[arr_min].append((cached_choice, float(stay_factor)))
                    continue

            # Si no hay recomendador, el origen está en VERDE o el visitante no acepta el desvío:
            if len(departures[origin.slug]) < origin.capacity:
                stay = max(1.0, origin.avg_visit_min * float(stay_factor))
                departures[origin.slug].append(m + stay)
                visits[origin.slug] += 1
            else:
                origin_rejected += 1

        # 5. Registro de estado al cierre del minuto m
        for s in sites:
            occ_history[s.slug][m] = len(departures[s.slug])

        end_state = traffic_state_for(occ_history[origin.slug][m], origin.capacity, origin.warning_threshold_pct)
        if end_state == 'ROJO':
            origin_red_minutes += 1
        if end_state in ('AMARILLO', 'ROJO'):
            origin_alert_minutes += 1

    visit_counts = [visits[s.slug] for s in sites]
    total_visits = int(sum(visit_counts))
    hhi = compute_hhi(visit_counts)

    row = {
        'scenario': scenario,
        'run': exo.run_index,
        'seed': exo.seed,
        'day': exo.day.isoformat(),
        'hhi': hhi,
        'origin_red_minutes': origin_red_minutes,
        'origin_alert_minutes': origin_alert_minutes,
        'rejected_entries': origin_rejected + alt_rejected,
        'origin_rejected_entries': origin_rejected,
        'alt_rejected_entries': alt_rejected,
        'redirected_visitors': redirected_count,
        'total_visits': total_visits,
        'origin_visits': visits[origin.slug],
    }
    for s in sites:
        row[f'visits_{s.slug}'] = visits[s.slug]
        row[f'share_pct_{s.slug}'] = (visits[s.slug] / total_visits * 100.0) if total_visits > 0 else 0.0

    return {
        'metrics': row,
        'origin_occupancy': occ_history[origin.slug],
    }


def _ci95_stats(values: np.ndarray) -> dict:
    arr = np.asarray(values, dtype=float)
    n = len(arr)
    mean = float(np.mean(arr))
    if n <= 1:
        return {'mean': mean, 'std': 0.0, 'ci95_half': 0.0, 'ci95_low': mean, 'ci95_high': mean}
    sd = float(np.std(arr, ddof=1))
    sem = sd / np.sqrt(n)
    t_crit = float(stats.t.ppf(0.975, df=n - 1))
    half = t_crit * sem
    return {
        'mean': mean,
        'std': sd,
        'ci95_half': half,
        'ci95_low': mean - half,
        'ci95_high': mean + half,
    }


def _paired_contrast(a: np.ndarray, b: np.ndarray) -> dict:
    """Contraste pareado según protocolo II-F.6: Shapiro-Wilk sobre diferencias -> t pareada o Wilcoxon."""
    diff = np.asarray(a, dtype=float) - np.asarray(b, dtype=float)
    if len(diff) < 3 or np.allclose(diff, 0.0):
        return {'test': 'identical', 'shapiro_p': 1.0, 'p_value': 1.0, 'mean_diff': float(np.mean(diff))}

    # Si todas las diferencias son idénticas (varianza cero), Shapiro no aplica
    if np.std(diff, ddof=1) == 0.0:
        shapiro_p = 0.0
    else:
        _, shapiro_p = stats.shapiro(diff)
        shapiro_p = float(shapiro_p)

    if shapiro_p >= 0.05:
        _, p_val = stats.ttest_rel(a, b)
        test_name = 'ttest_rel'
    else:
        non_zero = diff[diff != 0.0]
        if len(non_zero) == 0:
            p_val = 1.0
        else:
            _, p_val = stats.wilcoxon(diff)
        test_name = 'wilcoxon'

    return {
        'test': test_name,
        'shapiro_p': shapiro_p,
        'p_value': float(p_val),
        'mean_diff': float(np.mean(diff)),
    }


def run_redistribution_experiment(places, cfg: RedistributionConfig = None, model=None) -> dict:
    """Corre los 5 escenarios × `cfg.runs` repeticiones con semillas fijas y resume resultados."""
    cfg = cfg or RedistributionConfig()
    sites = sites_from_places(places, cfg)
    if model is None:
        model, meta = load_model()
    else:
        meta = None

    days = weekend_dates(cfg.start_date, cfg.runs)
    exo_days = [
        generate_exogenous_day(sites, day=days[r], run_index=r, seed=cfg.seed + r, cfg=cfg)
        for r in range(cfg.runs)
    ]

    records = []
    origin_curves = {sc: [] for sc in SCENARIOS}

    for sc in SCENARIOS:
        for exo in exo_days:
            res = simulate_single_run(sites, exo, sc, cfg, model=model)
            records.append(res['metrics'])
            origin_curves[sc].append(res['origin_occupancy'])

    runs_df = pd.DataFrame(records)
    key_metrics = ('hhi', 'origin_red_minutes', 'rejected_entries')

    by_scenario = {}
    for sc in SCENARIOS:
        sub = runs_df[runs_df['scenario'] == sc].sort_values('run')
        by_scenario[sc] = {
            'label': SCENARIO_LABELS[sc],
            'metrics': {m: _ci95_stats(sub[m].to_numpy()) for m in key_metrics},
            'extra': {
                'origin_rejected_entries': _ci95_stats(sub['origin_rejected_entries'].to_numpy()),
                'alt_rejected_entries': _ci95_stats(sub['alt_rejected_entries'].to_numpy()),
                'redirected_visitors': _ci95_stats(sub['redirected_visitors'].to_numpy()),
                'total_visits': _ci95_stats(sub['total_visits'].to_numpy()),
                'shares_pct': {
                    s.slug: float(sub[f'share_pct_{s.slug}'].mean()) for s in sites
                },
            },
        }

    # Contrastes pareados de M4 contra NONE, M1, M2 y M3
    m4_df = runs_df[runs_df['scenario'] == 'M4'].sort_values('run')
    contrasts_vs_m4 = {}
    for other in ('NONE', 'M1', 'M2', 'M3'):
        other_df = runs_df[runs_df['scenario'] == other].sort_values('run')
        contrasts_vs_m4[other] = {
            m: _paired_contrast(m4_df[m].to_numpy(), other_df[m].to_numpy())
            for m in key_metrics
        }

    curves_summary = {}
    for sc in SCENARIOS:
        mat = np.vstack(origin_curves[sc])  # (runs, total_min)
        mean_curve = mat.mean(axis=0)
        if cfg.runs > 1:
            sem_curve = mat.std(axis=0, ddof=1) / np.sqrt(cfg.runs)
            half_curve = float(stats.t.ppf(0.975, df=cfg.runs - 1)) * sem_curve
        else:
            half_curve = np.zeros_like(mean_curve)
        curves_summary[sc] = {
            'mean': mean_curve,
            'ci95_low': np.clip(mean_curve - half_curve, 0.0, None),
            'ci95_high': mean_curve + half_curve,
        }

    origins = [s for s in sites if not s.is_alternative]
    origin = origins[0] if origins else sites[0]

    return {
        'config': {
            'runs': cfg.runs,
            'acceptance_rate': cfg.acceptance_rate,
            'seed': cfg.seed,
            'start_date': cfg.start_date.isoformat(),
            'open_hour': cfg.sim.open_hour,
            'close_hour': cfg.sim.close_hour,
            'origin_peak_load': cfg.origin_peak_load,
            'alternative_peak_load': list(cfg.alternative_peak_load),
            'model_source': 'xgboost' if model is not None else 'fallback_persistence',
            'model_trained_at': (meta or {}).get('trained_at'),
        },
        'origin': {
            'slug': origin.slug,
            'name': origin.name,
            'capacity': origin.capacity,
            'warning_occupancy': int(np.ceil(origin.capacity * origin.warning_threshold_pct / 100.0)),
        },
        'sites': [
            {'slug': s.slug, 'name': s.name, 'capacity': s.capacity,
             'avg_visit_min': s.avg_visit_min, 'is_alternative': s.is_alternative,
             'peak_load': round(s.peak_load, 4)}
            for s in sites
        ],
        'runs_df': runs_df,
        'by_scenario': by_scenario,
        'contrasts_vs_m4': contrasts_vs_m4,
        'origin_curves': curves_summary,
    }


def save_origin_occupancy_figure(experiment: dict, out_png: Path, out_pdf: Path = None) -> None:
    """Genera la Fig. 6 en formato IEEE (8 pt, legible en blanco y negro): sin recomendador vs. M4."""
    import matplotlib
    matplotlib.use('Agg')
    import matplotlib.pyplot as plt

    open_h = experiment['config']['open_hour']
    close_h = experiment['config']['close_hour']
    total_min = (close_h - open_h) * 60
    hours = open_h + np.arange(total_min) / 60.0

    none_curve = experiment['origin_curves']['NONE']
    m4_curve = experiment['origin_curves']['M4']
    cap = experiment['origin']['capacity']
    warn = experiment['origin']['warning_occupancy']

    plt.rcParams.update({
        'font.family': 'serif',
        'font.serif': ['Times New Roman', 'DejaVu Serif'],
        'font.size': 8,
        'axes.labelsize': 8,
        'xtick.labelsize': 8,
        'ytick.labelsize': 8,
        'legend.fontsize': 7.5,
    })

    fig, ax = plt.subplots(figsize=(3.5, 2.35), dpi=300)

    # Bandas de confianza del 95 % diferenciables en escala de grises
    ax.fill_between(
        hours, none_curve['ci95_low'], np.minimum(none_curve['ci95_high'], cap),
        color='#cfcfcf', alpha=0.55, linewidth=0,
    )
    ax.fill_between(
        hours, m4_curve['ci95_low'], np.minimum(m4_curve['ci95_high'], cap),
        facecolor='none', edgecolor='#666666', hatch='///', linewidth=0.3, alpha=0.55,
    )

    # Curvas medias
    ax.plot(hours, none_curve['mean'], color='#000000', linestyle='-', linewidth=1.6,
            label='Sin recomendador (media ± IC 95 %)')
    ax.plot(hours, m4_curve['mean'], color='#222222', linestyle='--', linewidth=1.6,
            label='Estrategia M4 (media ± IC 95 %)')

    # Umbrales operativos del recinto de origen
    ax.axhline(cap, color='#000000', linestyle=':', linewidth=0.9,
               label=f'Capacidad máxima (C = {cap})')
    ax.axhline(warn, color='#555555', linestyle='-.', linewidth=0.8,
               label=f'Umbral de alerta (70 %, {warn} vis.)')

    ax.set_xlim(open_h, close_h)
    ax.set_ylim(0, cap + 2.5)
    ax.set_xticks(range(open_h, close_h + 1))
    ax.set_xticklabels([f'{h:02d}:00' for h in range(open_h, close_h + 1)])
    ax.set_xlabel('Hora del día (h)')
    ax.set_ylabel('Ocupación en Huaca Pucllana (visitantes)')
    ax.grid(True, linestyle=':', linewidth=0.45, color='#bdbdbd')
    ax.spines['top'].set_visible(False)
    ax.spines['right'].set_visible(False)
    ax.legend(loc='lower center', frameon=True, facecolor='white', edgecolor='#cccccc',
               framealpha=0.92, ncol=1)

    fig.tight_layout(pad=0.4)
    out_png.parent.mkdir(parents=True, exist_ok=True)
    fig.savefig(out_png, dpi=300, bbox_inches='tight')
    if out_pdf is not None:
        fig.savefig(out_pdf, bbox_inches='tight')
    plt.close(fig)
