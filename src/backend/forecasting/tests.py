import tempfile
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

import numpy as np
import pandas as pd
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from places.models import TelemetryLog, TouristPlace
from . import predictor
from .dataset import training_table
from .features import FEATURES, STEP_MIN, TARGET, build_training_rows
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
