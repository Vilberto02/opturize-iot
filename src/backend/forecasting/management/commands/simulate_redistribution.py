"""
Ejecuta la simulación de eventos discretos de redistribución de visitantes (Sección III-F).
Uso: python manage.py simulate_redistribution [--runs 30] [--acceptance-rate 0.667]
"""
import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from forecasting import predictor
from forecasting.simulation import (
    DEFAULT_ACCEPTANCE_RATE,
    SCENARIOS,
    RedistributionConfig,
    run_redistribution_experiment,
    save_origin_occupancy_figure,
)
from places.models import TouristPlace


class Command(BaseCommand):
    help = 'Simula la redistribución de visitantes bajo cinco escenarios (sin recomendador y M1-M4).'

    def add_arguments(self, parser):
        parser.add_argument('--runs', type=int, default=30, help='Repeticiones por escenario (por defecto: 30)')
        parser.add_argument(
            '--acceptance-rate',
            type=float,
            default=DEFAULT_ACCEPTANCE_RATE,
            help=f'Probabilidad de aceptar la 1.ª recomendación (por defecto: {DEFAULT_ACCEPTANCE_RATE})',
        )
        parser.add_argument('--seed', type=int, default=42, help='Semilla base fija (por defecto: 42)')
        parser.add_argument(
            '--origin-peak-load',
            type=float,
            default=1.35,
            help='Carga de pico del origen antes de factores de fin de semana/clima (por defecto: 1.35)',
        )
        parser.add_argument(
            '--out-dir',
            type=Path,
            default=predictor.ARTIFACTS_DIR,
            help='Directorio de salida para CSV, JSON y Fig. 6',
        )

    def handle(self, *args, **opts):
        if not 0.0 <= opts['acceptance_rate'] <= 1.0:
            raise CommandError('La tasa de aceptación debe estar entre 0 y 1.')
        if opts['runs'] < 1:
            raise CommandError('El número de repeticiones debe ser al menos 1.')

        places = list(TouristPlace.objects.all())
        if len(places) < 2:
            raise CommandError('Se requieren al menos 2 recintos. Ejecuta primero: python manage.py seed_places')

        cfg = RedistributionConfig(
            runs=opts['runs'],
            acceptance_rate=opts['acceptance_rate'],
            seed=opts['seed'],
            origin_peak_load=opts['origin_peak_load'],
        )
        experiment = run_redistribution_experiment(places, cfg=cfg)

        out_dir: Path = opts['out_dir']
        out_dir.mkdir(parents=True, exist_ok=True)
        runs_csv = out_dir / 'redistribution_runs.csv'
        summary_json = out_dir / 'redistribution_summary.json'
        fig_png = out_dir / 'fig4_origin_occupancy.png'
        fig_pdf = out_dir / 'fig4_origin_occupancy.pdf'

        experiment['runs_df'].to_csv(runs_csv, index=False)
        save_origin_occupancy_figure(experiment, fig_png, fig_pdf)

        serializable = {
            'config': experiment['config'],
            'origin': experiment['origin'],
            'sites': experiment['sites'],
            'by_scenario': experiment['by_scenario'],
            'contrasts_vs_m4': experiment['contrasts_vs_m4'],
            'origin_curves': {
                sc: {k: [round(float(x), 4) for x in arr] for k, arr in curves.items()}
                for sc, curves in experiment['origin_curves'].items()
            },
        }
        summary_json.write_text(json.dumps(serializable, ensure_ascii=False, indent=2), encoding='utf-8')

        src = experiment['config']['model_source']
        if src != 'xgboost':
            self.stdout.write(self.style.WARNING(
                'Aviso: no se encontró occupancy_xgb.json; M4 usó persistencia (entrena con train_occupancy_model).'
            ))

        self.stdout.write(
            f'\nSimulación completada ({cfg.runs} repeticiones/escenario, '
            f'p_aceptación={cfg.acceptance_rate:.3f}, modelo={src}):\n'
        )
        header = (
            f'  {"Escenario":<22} | {"HHI (media ± IC95%)":>23} | '
            f'{"Min. en rojo":>18} | {"Rechazos lleno":>18}'
        )
        self.stdout.write(header)
        self.stdout.write('  ' + '-' * (len(header) - 2))
        for sc in SCENARIOS:
            info = experiment['by_scenario'][sc]
            hhi = info['metrics']['hhi']
            red = info['metrics']['origin_red_minutes']
            rej = info['metrics']['rejected_entries']
            self.stdout.write(
                f'  {info["label"]:<22} | '
                f'{hhi["mean"]:7.1f} ± {hhi["ci95_half"]:6.1f}       | '
                f'{red["mean"]:6.1f} ± {red["ci95_half"]:5.1f}    | '
                f'{rej["mean"]:6.1f} ± {rej["ci95_half"]:5.1f}'
            )

        self.stdout.write('\nContrastes pareados frente a M4 (valor p):')
        for other in ('NONE', 'M1', 'M2', 'M3'):
            c = experiment['contrasts_vs_m4'][other]
            self.stdout.write(
                f'  M4 vs. {other:<4} -> '
                f'HHI p={c["hhi"]["p_value"]:.4f} ({c["hhi"]["test"]}), '
                f'Rojo p={c["origin_red_minutes"]["p_value"]:.4f}, '
                f'Rechazos p={c["rejected_entries"]["p_value"]:.4f}'
            )

        self.stdout.write(self.style.SUCCESS(
            f'\nArchivos guardados en:\n  - {runs_csv}\n  - {summary_json}\n  - {fig_png}\n  - {fig_pdf}'
        ))
