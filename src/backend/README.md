# Backend OpTurize

Backend central del sistema **OpTurize (SIT-Opt)** para monitoreo en tiempo real, gestión de aforo, control de acceso y motor de recomendación persuasiva de destinos turísticos alternativos (Modelo de Fogg).

## Stack Tecnológico

* **Lenguaje:** Python 3.14 / 3.11+
* **Framework:** Django 5.2 + Django REST Framework (DRF)
* **Panel de Administración:** Django-Jazzmin con diseño visual adaptado
* **Protocolo IoT:** MQTT (Paho-MQTT v2) suscrito a `opturize/turismo/+/telemetria`
* **Persistencia:** SQLite (`db.sqlite3` en desarrollo local) $\rightarrow$ PostgreSQL en AWS RDS
* **CORS:** `django-cors-headers` configurado para el frontend TanStack
* **Analítica & Persuasión:** Motor basado en el **Modelo de Comportamiento de Fogg** ($B = MAP$)

## Estructura del módulo

```
src/backend/
├── .venv/                         # Entorno virtual de Python (ignorado por Git)
├── opturize_core/                 # Núcleo de configuración de Django
│   ├── settings.py                # Configuración DRF, CORS, Jazzmin, MQTT
│   └── urls.py                    # Enrutador maestro
├── places/                        # App de Lugares Turísticos y Aforo
│   ├── models.py                  # TouristPlace, TelemetryLog, CrowdAlert
│   ├── serializers.py             # Serializadores REST
│   ├── views.py                   # ViewSets y endpoints de telemetría y control
│   ├── urls.py                    # Rutas /api/places/ y /api/telemetry/
│   ├── admin.py                   # Panel visual con badges de aforo y semáforo
│   └── management/commands/
│       └── seed_places.py         # Precarga de lugares de prueba en Lima
├── recommendations/               # Motor de Persuasión (Modelo de Fogg)
│   ├── services.py                # Algoritmo B = MAP, distancia y disparadores
│   ├── views.py                   # Endpoint /api/recommendations/
│   └── urls.py
├── iot/                           # Módulo de Comunicación IoT
│   ├── mqtt_service.py            # Parser de payloads y publicación de comandos
│   └── management/commands/
│       └── run_mqtt.py            # Listener MQTT en segundo plano
├── manage.py
├── requirements.txt
└── .env                           # Variables de entorno locales
```

---

## Puesta en marcha (Local)

### 1. Activar el Entorno Virtual

En Windows (PowerShell):
```powershell
cd src/backend
.venv\Scripts\Activate.ps1
```

### 2. Ejecutar migraciones y precargar datos
```powershell
python manage.py migrate
python manage.py seed_places
```

### 3. Iniciar el servidor de la API REST
```powershell
python manage.py runserver
```
* **API REST:** [http://127.0.0.1:8000/api/](http://127.0.0.1:8000/api/)
* **Panel Administrativo (Jazzmin):** [http://127.0.0.1:8000/admin/](http://127.0.0.1:8000/admin/)
  * **Usuario:** `admin`
  * **Contraseña:** `admin12345`

### 4. Iniciar el listener MQTT (Receptor de Telemetría ESP32)
En una terminal separada:
```powershell
cd src/backend
.venv\Scripts\Activate.ps1
python manage.py run_mqtt
```

## Catálogo de Endpoints REST

| Método | Endpoint | Descripción |
| :--- | :--- | :--- |
| `GET` | `/api/health/` | Verificación de estado del backend y broker MQTT. |
| `GET` | `/api/places/` | Lista de atractivos con aforo en vivo, semáforo y clima. |
| `GET` | `/api/places/<id>/` | Detalle de un atractivo con sus alertas activas y logs recientes. |
| `GET` | `/api/places/<id>/history/` | Serie temporal de afluencia para gráficos TanStack. |
| `POST` | `/api/places/<id>/control/` | Envío de comandos remotos MQTT hacia el ESP32 (`reset_aforo`, `set_capacidad`, `forzar_barrera`). |
| `GET` | `/api/recommendations/?origin_id=&strategy=M4` | Destinos alternativos con incentivos persuasivos de Fogg ($B = MAP$). `strategy`: `M1` proximidad, `M2` cupos libres actuales, `M3` Fogg con ocupación actual, `M4` Fogg con ocupación predicha a la llegada (por defecto). |
| `POST` | `/api/telemetry/` | Ingesta HTTP alternativa de telemetría IoT. |
| `GET` | `/api/forecast/<id>/?horizon=30` | Ocupación esperada del atractivo dentro de `horizon` minutos (modelo XGBoost). |

---

## Predicción de ocupación (XGBoost)

La app `forecasting/` predice la ocupación de un recinto en `t + h` minutos. Un solo modelo cubre cualquier tiempo de traslado porque el horizonte `h` es una variable de entrada.

* **Variables:** hora, minuto del día, día de la semana, fin de semana, feriado (Perú), temperatura, humedad, ocupación actual, medias de ocupación de los últimos 15, 30 y 60 min, cambio en los últimos 15 min, capacidad, duración media de visita y horizonte.
* **Objetivo:** proporción de ocupación `O(t + h) / C` para `h` ∈ {15, 30, 45, 60, 90, 120} min.
* **Datos:** el prototipo aún no tiene historial suficiente, así que se entrena con series **sintéticas** (supuestos documentados en `forecasting/synthetic.py`) más la telemetría real de `TelemetryLog`. Conviene reentrenar cuando haya semanas de datos reales.
* **Validación:** `TimeSeriesSplit` por días (5 particiones), comparada con la línea base de persistencia (la ocupación no cambia).
* Si el modelo no está entrenado, el endpoint devuelve la ocupación actual con `source: "fallback"`.
* El recomendador (estrategia `M4`) consulta el modelo con el tiempo de traslado de cada destino como horizonte y usa los cupos libres estimados a la llegada en el componente de motivación.

```powershell
python manage.py seed_places                      # si la BD está vacía
python manage.py generate_synthetic_occupancy     # forecasting/data/synthetic_occupancy.csv
python manage.py train_occupancy_model            # forecasting/artifacts/occupancy_xgb.json + métricas
python manage.py train_occupancy_model --tune     # opcional: búsqueda de hiperparámetros
python manage.py simulate_redistribution          # simulación III-E: CSV, JSON y Fig. 4 en forecasting/artifacts/
```

Los datos, el modelo entrenado y las salidas de simulación no se suben a Git; se regeneran con estos comandos (semilla fija 42, tasa de aceptación por defecto `0.667`).

---

## Ejecución de pruebas

```powershell
cd src/backend
python manage.py test
```
Ejecuta la suite de pruebas unitarias y de integración que validan:
* Estado del servicio y health check.
* Listado y detalle de atractivos turísticos.
* Ingesta HTTP de paquetes de aforo y disparador de alertas.
* Generación de recomendaciones y cálculo del índice Fogg.
