import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from places.models import TelemetryLog, TouristPlace
from recommendations.services import calculate_distance_km, get_fogg_recommendations
from . import predictor
from .dataset import training_table
from .features import FEATURES, STEP_MIN, TARGET, build_training_rows
from .simulation import (
    RedistributionConfig,
    choose_destination,
    compute_hhi,
    run_redistribution_experiment,
    sites_from_places,
)
from .synthetic import PlaceProfile, SimulationConfig, generate
from .training import train


def _profile(**kw):
    base = dict(slug='origen', capacity=20, avg_visit_min=60.0, peak_load=1.2)
    return PlaceProfile(**{**base, **kw})


class SyntheticGeneratorTests(TestCase):
    def test_respects_capacity_and_opening_hours(self):
        cfg = SimulationConfig()
        df = generate([_profile()], date(2025, 7, 26), days=3, cfg=cfg, seed=1)
        self.assertTrue((df['occupancy'] <= 20).all())
        self.assertTrue((df['occupancy'] >= 0).all())
        hours = df['timestamp'].dt.hour
        self.assertGreaterEqual(hours.min(), cfg.open_hour)
        self.assertLess(hours.max(), cfg.close_hour)
        self.assertEqual(df['occupancy'].max(), 20, 'con carga de pico > 1 el recinto debe llenarse')

    def test_same_seed_gives_same_series(self):
        a = generate([_profile()], date(2025, 7, 1), days=2, seed=7)
        b = generate([_profile()], date(2025, 7, 1), days=2, seed=7)
        pd.testing.assert_frame_equal(a, b)


class FeatureTests(TestCase):
    def test_target_is_future_ratio_and_never_crosses_the_day(self):
        idx = pd.date_range('2025-07-01 09:00', periods=12, freq=f'{STEP_MIN}min')
        idx = idx.append(pd.date_range('2025-07-02 09:00', periods=12, freq=f'{STEP_MIN}min'))
        series = pd.DataFrame({
            'occ_ratio': np.r_[np.linspace(0, 0.55, 12), np.full(12, 0.9)],
            'temperature': 21.0, 'humidity': 75.0, 'capacity': 20, 'avg_visit_min': 60.0,
        }, index=idx)
        rows = build_training_rows(series, horizons=(15,))
        first = rows.iloc[0]
        self.assertAlmostEqual(first[TARGET], series['occ_ratio'].iloc[3])
        # Ninguna fila del día 1 toma su objetivo del día 2.
        day1 = rows[rows['timestamp'].dt.day == 1]
        self.assertLess(day1[TARGET].max(), 0.9)
        self.assertEqual(len(rows), 2 * (12 - 3))
        self.assertTrue(set(FEATURES) <= set(rows.columns))


@override_settings(OPTURIZE_ENFORCE_OPENING_HOURS=False)
class PredictorTests(TestCase):
    def setUp(self):
        self.place = TouristPlace.objects.create(
            name='Huaca Pucllana', slug='huaca-pucllana', district='Miraflores',
            max_capacity=20, current_occupancy=10, average_visit_duration_min=60,
        )

    def test_without_model_falls_back_to_current_occupancy(self):
        with mock.patch.object(predictor, 'MODEL_PATH', Path(tempfile.gettempdir()) / 'no-existe.json'):
            result = predictor.predict_occupancy(self.place, 30)
        self.assertEqual(result['source'], 'fallback')
        self.assertEqual(result['predicted_occupancy'], 10)
        self.assertEqual(result['predicted_ratio'], 0.5)

    def test_state_uses_recent_telemetry_on_the_training_grid(self):
        now = timezone.now()
        for minutes_ago, occ in [(20, 2), (10, 6)]:
            log = TelemetryLog.objects.create(
                place=self.place, device_id='d', occupancy=occ, max_capacity=20,
                occupancy_pct=occ * 5, traffic_state='VERDE', barrier_open=True)
            TelemetryLog.objects.filter(pk=log.pk).update(timestamp=now - timedelta(minutes=minutes_ago))
        state = predictor.current_state(self.place, now)
        # rejilla: ahora 0.5, -5 min 0.3, -10 min 0.3, -15 min 0.1
        self.assertAlmostEqual(state['occ_ratio'], 0.5)
        self.assertAlmostEqual(state['occ_mean_15'], (0.5 + 0.3 + 0.3) / 3)
        self.assertAlmostEqual(state['occ_delta_15'], 0.5 - 0.1)

    def test_trained_model_predicts_a_valid_ratio_through_the_api(self):
        raw = generate([_profile(slug='huaca-pucllana')], date(2025, 7, 1), days=12, seed=3)
        table = training_table(raw).assign(source='synthetic')
        with tempfile.TemporaryDirectory() as tmp:
            model_path, meta_path = Path(tmp) / 'm.json', Path(tmp) / 'meta.json'
            meta = train(table, model_path, meta_path, params={'n_estimators': 30, 'max_depth': 3}, n_splits=3)
            self.assertIn('persistence', meta['cv'])
            with mock.patch.object(predictor, 'MODEL_PATH', model_path), \
                 mock.patch.object(predictor, 'META_PATH', meta_path):
                response = self.client.get(reverse('api-forecast', args=[self.place.id]), {'horizon': 45})
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['source'], 'model')
        self.assertEqual(body['horizon_min'], 45)
        self.assertTrue(0 <= body['predicted_ratio'] <= 1)
        self.assertTrue(0 <= body['predicted_occupancy'] <= 20)

    def test_api_rejects_invalid_horizon(self):
        url = reverse('api-forecast', args=[self.place.id])
        self.assertEqual(self.client.get(url, {'horizon': 'abc'}).status_code, 400)
        self.assertEqual(self.client.get(url, {'horizon': '-5'}).status_code, 400)


@override_settings(OPTURIZE_ENFORCE_OPENING_HOURS=False)
class RedistributionSimulationTests(TestCase):
    def setUp(self):
        call_command('seed_places', stdout=tempfile.TemporaryFile(mode='w+'))
        self.places = list(TouristPlace.objects.all())

    def test_hhi_bounds_for_four_sites(self):
        self.assertAlmostEqual(compute_hhi([100, 0, 0, 0]), 10000.0)
        self.assertAlmostEqual(compute_hhi([25, 25, 25, 25]), 2500.0)

    def test_reproducible_runs_and_redirection_reduces_origin_congestion(self):
        cfg = RedistributionConfig(runs=4, acceptance_rate=0.667, seed=42, origin_peak_load=1.35)
        with mock.patch.object(predictor, 'MODEL_PATH', Path(tempfile.gettempdir()) / 'no-existe.json'):
            exp_a = run_redistribution_experiment(self.places, cfg=cfg)
            exp_b = run_redistribution_experiment(self.places, cfg=cfg)
        pd.testing.assert_frame_equal(exp_a['runs_df'], exp_b['runs_df'])

        for sc, curves in exp_a['origin_curves'].items():
            self.assertLessEqual(float(curves['mean'].max()), 20.0, f'capacidad excedida en {sc}')

        none_stats = exp_a['by_scenario']['NONE']
        m4_stats = exp_a['by_scenario']['M4']
        self.assertLess(m4_stats['metrics']['hhi']['mean'], none_stats['metrics']['hhi']['mean'])
        self.assertLess(
            m4_stats['metrics']['origin_red_minutes']['mean'],
            none_stats['metrics']['origin_red_minutes']['mean'],
        )
        self.assertLess(
            m4_stats['extra']['origin_rejected_entries']['mean'],
            none_stats['extra']['origin_rejected_entries']['mean'],
        )
        self.assertGreater(m4_stats['extra']['redirected_visitors']['mean'], 0.0)

    def test_choose_destination_matches_service_top_pick(self):
        cfg = RedistributionConfig(seed=42)
        sites = sites_from_places(self.places, cfg)
        origin = [s for s in sites if not s.is_alternative][0]
        alts = [s for s in sites if s.slug != origin.slug]
        occ_now = {p.slug: p.current_occupancy for p in self.places}
        occ_hist = {s.slug: np.full(60, occ_now[s.slug], dtype=int) for s in sites}
        dist = {a.slug: calculate_distance_km(origin.latitude, origin.longitude, a.latitude, a.longitude) for a in alts}
        transit = {a.slug: max(5, int(dist[a.slug] * 4)) for a in alts}

        with mock.patch.object(predictor, 'MODEL_PATH', Path(tempfile.gettempdir()) / 'no-existe.json'):
            origin_obj = TouristPlace.objects.get(slug=origin.slug)
            for strategy in ('M1', 'M2', 'M3', 'M4'):
                expected_slug = TouristPlace.objects.get(
                    pk=get_fogg_recommendations(origin_obj.id, strategy)[0]['recommended_place']['id']
                ).slug
                picked = choose_destination(
                    origin, alts, strategy, 0, datetime(2025, 6, 7, 12, 0),
                    22.0, 72.0, occ_now, occ_hist, dist, transit, model=None
                )
                self.assertEqual(picked.slug, expected_slug)

    def test_simulate_redistribution_command_generates_artifacts(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_dir = Path(tmp)
            with mock.patch.object(predictor, 'MODEL_PATH', out_dir / 'no-existe.json'):
                call_command(
                    'simulate_redistribution',
                    '--runs', '3',
                    '--acceptance-rate', '0.667',
                    '--out-dir', str(out_dir),
                    stdout=tempfile.TemporaryFile(mode='w+'),
                )
            runs_csv = out_dir / 'redistribution_runs.csv'
            summary_json = out_dir / 'redistribution_summary.json'
            fig_png = out_dir / 'fig4_origin_occupancy.png'
            fig_pdf = out_dir / 'fig4_origin_occupancy.pdf'
            for path in (runs_csv, summary_json, fig_png, fig_pdf):
                self.assertTrue(path.exists(), f'Falta {path.name}')
                self.assertGreater(path.stat().st_size, 0)
            df = pd.read_csv(runs_csv)
            self.assertEqual(len(df), 5 * 3)

