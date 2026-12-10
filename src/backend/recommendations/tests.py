from pathlib import Path
from unittest import mock

from django.core.exceptions import ValidationError
from django.forms import modelform_factory
from django.test import TestCase, override_settings
from django.urls import reverse

from places.models import TouristPlace
from forecasting import predictor
from .services import get_fogg_recommendations


def without_model(test_case):
    """Las pruebas no dependen de un modelo entrenado en la máquina local."""
    patcher = mock.patch.object(predictor, 'MODEL_PATH', Path('no-existe') / 'modelo.json')
    patcher.start()
    test_case.addCleanup(patcher.stop)


@override_settings(OPTURIZE_ENFORCE_OPENING_HOURS=False)
class RecommendationShortMessageTests(TestCase):
    def setUp(self):
        without_model(self)
        self.origin = TouristPlace.objects.create(
            name='Huaca Pucllana', slug='origen', district='Miraflores',
            max_capacity=20, current_occupancy=18, traffic_state='AMARILLO',
            latitude=-12.111222, longitude=-77.033611,
        )
        self.target = TouristPlace.objects.create(
            name='Huaca Huallamarca', slug='destino', district='San Isidro',
            max_capacity=30, current_occupancy=5, traffic_state='VERDE',
            is_alternative_destination=True,
            fogg_motivation_text='Descubre el museo de sitio con acceso preferente y visitas guiadas.',
            fogg_motivation_short='Museo de sitio y acceso preferente.',
            latitude=-12.096389, longitude=-77.039722,
        )

    def test_api_adds_short_messages_and_preserves_original_content(self):
        response = self.client.get(reverse('api-recommendations'), {'origin_id': self.origin.id})
        self.assertEqual(response.status_code, 200)
        item = response.json()['results'][0]
        fogg = item['fogg_model']
        self.assertEqual(item['recommended_place']['id'], self.target.id)
        self.assertEqual(fogg['motivation'], self.target.fogg_motivation_text)
        self.assertEqual(fogg['motivation_short'], self.target.fogg_motivation_short)
        self.assertIn('desde tu ubicación', fogg['ability'])
        self.assertIn(self.origin.name, fogg['trigger'])
        self.assertIn('25 cupos libres', fogg['trigger_short'])
        self.assertEqual(fogg['cta_button'], 'Trazar Ruta y Explorar')

    def test_blank_short_motivation_uses_destination_district(self):
        for text in ('', '   '):
            with self.subTest(text=text):
                self.target.fogg_motivation_short = text
                self.target.save()
                fogg = get_fogg_recommendations(self.origin.id)[0]['fogg_model']
                self.assertEqual(fogg['motivation_short'], 'Descubre una alternativa en San Isidro.')
                self.assertEqual(fogg['motivation'], self.target.fogg_motivation_text)

    def test_messages_use_each_route_data_and_keep_score_order(self):
        other = TouristPlace.objects.create(
            name='Pachacamac', slug='pachacamac', district='Lurín',
            max_capacity=100, current_occupancy=24, traffic_state='VERDE',
            latitude=-12.259167, longitude=-76.900278,
            fogg_motivation_short='Recorrido panorámico al Templo del Sol.',
        )
        items = get_fogg_recommendations(self.origin.id)
        self.assertEqual(len(items), 2)
        scores = [item['fogg_model']['fogg_score'] for item in items]
        self.assertEqual(scores, sorted(scores, reverse=True))
        by_target = {item['recommended_place']['id']: item for item in items}
        self.assertNotEqual(
            by_target[self.target.id]['fogg_model']['ability_short'],
            by_target[other.id]['fogg_model']['ability_short'],
        )
        for target in (self.target, other):
            fogg = by_target[target.id]['fogg_model']
            self.assertEqual(fogg['motivation_short'], target.fogg_motivation_short)
            self.assertIn(f"{fogg['distance_km']:.2f} km", fogg['ability_short'])
            self.assertIn(f"{fogg['estimated_transit_minutes']} min", fogg['ability_short'])
            self.assertIn(str(target.max_capacity - target.current_occupancy), fogg['trigger_short'])

    def test_trigger_reflects_saturation_and_actual_destination_availability(self):
        cases = [
            ('AMARILLO', 'VERDE', 5, '25 cupos libres'),
            ('ROJO', 'VERDE', 5, 'Evita la saturación del origen'),
            ('ROJO', 'VERDE', 29, '1 cupo libre.'),
            ('ROJO', 'AMARILLO', 25, 'Revisa el aforo'),
            # Destino lleno: el filtrado lo excluye (sin cupos actuales ni proyectados).
            ('ROJO', 'VERDE', 30, None),
            ('ROJO', 'ROJO', 30, None),
        ]
        for origin_state, target_state, occupancy, expected in cases:
            with self.subTest(origin=origin_state, target=target_state, occupancy=occupancy):
                self.origin.traffic_state = origin_state
                self.origin.save()
                self.target.traffic_state = target_state
                self.target.current_occupancy = occupancy
                self.target.save()
                items = get_fogg_recommendations(self.origin.id)
                if expected is None:
                    self.assertNotIn(self.target.id, [i['recommended_place']['id'] for i in items])
                    continue
                fogg = items[0]['fogg_model']
                self.assertIn(expected, fogg['trigger_short'])
                if expected == 'Revisa el aforo':
                    self.assertNotIn('cupos libres', fogg['trigger_short'])

    def test_motivation_form_accepts_blank_and_limits_editorial_copy(self):
        form_class = modelform_factory(TouristPlace, fields=['fogg_motivation_short'])
        field = form_class.base_fields['fogg_motivation_short']
        self.assertEqual(field.clean(''), '')
        self.assertEqual(field.clean('a' * 140), 'a' * 140)
        with self.assertRaises(ValidationError):
            field.clean('a' * 141)


@override_settings(OPTURIZE_ENFORCE_OPENING_HOURS=False)
class RecommendationStrategyTests(TestCase):
    """M1-M4 ordenan el mismo conjunto de candidatos con criterios distintos."""

    def setUp(self):
        without_model(self)
        self.origin = TouristPlace.objects.create(
            name='Origen', slug='origen', district='Miraflores', max_capacity=20,
            current_occupancy=18, traffic_state='AMARILLO', latitude=-12.111222, longitude=-77.033611)
        # Cercano y con pocos cupos libres ahora.
        self.near = TouristPlace.objects.create(
            name='Cercano', slug='cercano', district='San Isidro', max_capacity=40,
            current_occupancy=34, traffic_state='VERDE', latitude=-12.096389, longitude=-77.039722)
        # Lejano y casi vacío.
        self.far = TouristPlace.objects.create(
            name='Lejano', slug='lejano', district='Lurín', max_capacity=40,
            current_occupancy=2, traffic_state='VERDE', latitude=-12.259167, longitude=-76.900278)

    def order(self, strategy):
        return [r['recommended_place']['id'] for r in get_fogg_recommendations(self.origin.id, strategy)]

    def test_baselines_rank_by_proximity_and_by_free_capacity(self):
        self.assertEqual(self.order('M1'), [self.near.id, self.far.id])
        self.assertEqual(self.order('M2'), [self.far.id, self.near.id])

    def test_m1_ignores_destination_traffic_state_unlike_m2_to_m4(self):
        self.near.current_occupancy = 40
        self.near.traffic_state = 'ROJO'
        self.near.save()
        self.assertEqual(self.order('M1')[0], self.near.id)
        for strategy in ('M2', 'M3', 'M4'):
            self.assertEqual(self.order(strategy)[0], self.far.id)

    def test_m4_uses_occupancy_predicted_at_arrival(self):
        mid = TouristPlace.objects.create(
            name='Medio', slug='medio', district='Pueblo Libre', max_capacity=40,
            current_occupancy=4, traffic_state='VERDE', latitude=-12.072222, longitude=-77.066944)

        def fake_forecast(place, horizon_min, now=None):
            # Se prevé que el destino "Medio" se llene antes de que llegue el turista.
            occ = 40 if place.id == mid.id else place.current_occupancy
            return {'horizon_min': horizon_min, 'predicted_occupancy': occ, 'source': 'model'}

        self.assertEqual(self.order('M3')[0], mid.id)
        with mock.patch('recommendations.services.predict_occupancy', side_effect=fake_forecast):
            items = get_fogg_recommendations(self.origin.id, 'M4')
        # Con saturación proyectada a la llegada (Ô_i >= C_i), M4 excluye el destino de la lista.
        self.assertNotIn(mid.id, [i['recommended_place']['id'] for i in items])
        self.assertTrue(items)

    def test_fallback_never_recommends_a_full_destination(self):
        for place in (self.near, self.far):
            place.traffic_state = 'ROJO' if place is self.near else 'AMARILLO'
            place.is_alternative_destination = True
            place.save()
        for strategy in ('M2', 'M3', 'M4'):
            self.assertNotIn(self.near.id, self.order(strategy))

    @override_settings(OPTURIZE_ENFORCE_OPENING_HOURS=True, OPTURIZE_OPENING_HOURS=(9, 17))
    def test_excludes_destinations_closed_at_arrival(self):
        from datetime import datetime
        from django.utils import timezone
        tz = timezone.get_current_timezone()
        # A las 16:40, el destino cercano (7 min) sigue abierto y el lejano (> 20 min) ya habrá cerrado.
        late = timezone.make_aware(datetime(2025, 6, 7, 16, 40), tz)
        ids = [r['recommended_place']['id'] for r in get_fogg_recommendations(self.origin.id, 'M3', now=late)]
        self.assertIn(self.near.id, ids)
        self.assertNotIn(self.far.id, ids)
        night = timezone.make_aware(datetime(2025, 6, 7, 20, 0), tz)
        self.assertEqual(get_fogg_recommendations(self.origin.id, 'M3', now=night), [])

    def test_api_defaults_to_m4_and_rejects_unknown_strategy(self):
        url = reverse('api-recommendations')
        body = self.client.get(url, {'origin_id': self.origin.id}).json()
        self.assertEqual(body['strategy'], 'M4')
        self.assertEqual(self.client.get(url, {'strategy': 'm1'}).json()['strategy'], 'M1')
        self.assertEqual(self.client.get(url, {'strategy': 'M9'}).status_code, 400)
