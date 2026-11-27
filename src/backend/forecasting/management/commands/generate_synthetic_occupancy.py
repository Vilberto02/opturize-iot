"""
Genera la serie sintética de ocupación de los recintos registrados.
Uso: python manage.py generate_synthetic_occupancy --days 180 --start 2025-06-01
"""
from datetime import date
from pathlib import Path

import numpy as np
from django.core.management.base import BaseCommand, CommandError

from forecasting.synthetic import SimulationConfig, generate, profiles_from_places
from places.models import TouristPlace

DEFAULT_OUT = Path(__file__).resolve().parents[2] / 'data' / 'synthetic_occupancy.csv'


class Command(BaseCommand):
    help = 'Genera series sintéticas de ocupación para entrenar el modelo de predicción.'

    def add_arguments(self, parser):
        parser.add_argument('--days', type=int, default=180)
        parser.add_argument('--start', type=date.fromisoformat, default=date(2025, 6, 1))
        parser.add_argument('--seed', type=int, default=42)
        parser.add_argument('--out', type=Path, default=DEFAULT_OUT)

    def handle(self, *args, **opts):
        places = list(TouristPlace.objects.order_by('id'))
        if not places:
            raise CommandError('No hay recintos registrados. Ejecuta primero: python manage.py seed_places')

        cfg = SimulationConfig()
        profiles = profiles_from_places(places, cfg, np.random.default_rng(opts['seed']))
        df = generate(profiles, opts['start'], opts['days'], cfg, seed=opts['seed'])
        opts['out'].parent.mkdir(parents=True, exist_ok=True)
        df.to_csv(opts['out'], index=False)

        for p in profiles:
            occ = df[df['place_slug'] == p.slug]['occupancy'] / p.capacity
            self.stdout.write(f'  {p.slug}: carga de pico {p.peak_load:.2f}, '
                              f'ocupación media {occ.mean():.0%}, máxima {occ.max():.0%}')
        self.stdout.write(self.style.SUCCESS(f'{len(df)} registros guardados en {opts["out"]}'))
