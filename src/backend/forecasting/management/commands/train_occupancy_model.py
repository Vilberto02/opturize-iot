"""
Entrena el modelo XGBoost de ocupación futura y guarda el modelo y sus métricas.
Uso: python manage.py train_occupancy_model [--no-real] [--tune]
"""
from pathlib import Path

import pandas as pd
from django.core.management.base import BaseCommand, CommandError

from forecasting import predictor
from forecasting.dataset import real_telemetry, training_table
from forecasting.training import train

DEFAULT_DATA = Path(__file__).resolve().parents[2] / 'data' / 'synthetic_occupancy.csv'


class Command(BaseCommand):
    help = 'Entrena el modelo de predicción de ocupación (XGBoost) con validación temporal.'

    def add_arguments(self, parser):
        parser.add_argument('--data', type=Path, default=DEFAULT_DATA, help='CSV de series sintéticas')
        parser.add_argument('--no-real', action='store_true', help='No usar la telemetría real de la BD')
        parser.add_argument('--tune', action='store_true', help='Buscar hiperparámetros en rejilla')
        parser.add_argument('--splits', type=int, default=5)
        parser.add_argument('--seed', type=int, default=42)

    def handle(self, *args, **opts):
        tables = []
        if opts['data'].exists():
            raw = pd.read_csv(opts['data'], parse_dates=['timestamp'])
            tables.append(training_table(raw).assign(source='synthetic'))
        if not opts['no_real']:
            real = real_telemetry()
            if not real.empty:
                tables.append(training_table(real).assign(source='real'))
        tables = [t for t in tables if not t.empty]
        if not tables:
            raise CommandError(f'No hay datos. Genera la serie con generate_synthetic_occupancy ({opts["data"]}).')

        table = pd.concat(tables, ignore_index=True).sort_values('timestamp', kind='stable').reset_index(drop=True)
        self.stdout.write(f'Filas de entrenamiento: {len(table)} {table["source"].value_counts().to_dict()}')

        predictor.ARTIFACTS_DIR.mkdir(parents=True, exist_ok=True)
        meta = train(table, predictor.MODEL_PATH, predictor.META_PATH,
                     n_splits=opts['splits'], seed=opts['seed'], do_tune=opts['tune'])

        cv = meta['cv']
        self.stdout.write(f'Hiperparámetros: {meta["params"]}')
        self.stdout.write('Validación temporal (MAE en visitantes / RMSE en proporción):')
        self.stdout.write(f'  {"horizonte":>9} | {"XGBoost":>17} | {"persistencia":>17}')
        for h, m in sorted(cv['by_horizon'].items()):
            xm, pm = m['model'], m['persistence']
            self.stdout.write(f'  {h:>6} min | {xm["mae_visitors"]:6.2f} / {xm["rmse_ratio"]:.3f}   '
                              f'| {pm["mae_visitors"]:6.2f} / {pm["rmse_ratio"]:.3f}')
        xm, pm = cv['model'], cv['persistence']
        self.stdout.write(f'  {"total":>9} | {xm["mae_visitors"]:6.2f} / {xm["rmse_ratio"]:.3f}   '
                          f'| {pm["mae_visitors"]:6.2f} / {pm["rmse_ratio"]:.3f}')
        self.stdout.write(self.style.SUCCESS(f'Modelo guardado en {predictor.MODEL_PATH}'))
