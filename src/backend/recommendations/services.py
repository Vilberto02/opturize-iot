import math
from datetime import timedelta

from django.conf import settings
from django.utils import timezone

from places.models import TouristPlace
from forecasting.predictor import predict_occupancy

# Estrategias de ordenamiento evaluadas en el artículo (Tabla III).
#   M1: proximidad al origen.        M2: proporción de cupos libres actual.
#   M3: Fogg con ocupación actual.   M4: Fogg con ocupación predicha a la llegada (propuesto).
STRATEGIES = ('M1', 'M2', 'M3', 'M4')
DEFAULT_STRATEGY = 'M4'


def motivation_score(free_slots, capacity):
    """Componente M: crece con la proporción de cupos libres (0.5 a 1.0)."""
    return min(1.0, 0.5 + (free_slots / max(1, capacity)) * 0.5)


def is_open_at_arrival(arrival_dt, opening_hours=None):
    """True si el recinto estará abierto cuando llegue el turista (horario común del prototipo)."""
    open_h, close_h = opening_hours or settings.OPTURIZE_OPENING_HOURS
    minute = arrival_dt.hour * 60 + arrival_dt.minute
    return open_h * 60 <= minute < close_h * 60


def calculate_distance_km(lat1, lon1, lat2, lon2):
    """Cálculo de distancia geodésica mediante fórmula del semiverseno (Haversine)."""
    if None in (lat1, lon1, lat2, lon2):
        return 5.0 # Distancia por defecto en km si no hay GPS configurado
    
    R = 6371.0 # Radio medio de la Tierra en km
    dlat = math.radians(float(lat2) - float(lat1))
    dlon = math.radians(float(lon2) - float(lon1))
    a = (math.sin(dlat / 2) ** 2 +
         math.cos(math.radians(float(lat1))) * math.cos(math.radians(float(lat2))) * math.sin(dlon / 2) ** 2)
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return round(R * c, 2)


def get_fogg_recommendations(origin_place_id=None, strategy=DEFAULT_STRATEGY, now=None):
    """
    Genera recomendaciones persuasivas hacia destinos alternativos
    cuando los destinos principales están moderados o saturados.

    `strategy` define el orden de la lista (ver STRATEGIES). Por defecto se usa M4,
    que estima los cupos libres del destino para el momento de llegada del turista.
    """
    now = timezone.localtime(now) if now is not None else timezone.localtime()
    enforce_hours = getattr(settings, 'OPTURIZE_ENFORCE_OPENING_HOURS', True)
    if strategy not in STRATEGIES:
        raise ValueError(f"Estrategia desconocida: {strategy}")
    saturated_places = []
    if origin_place_id:
        p = TouristPlace.objects.filter(id=origin_place_id).first()
        if p:
            saturated_places = [p]
    else:
        # Detectar todos los destinos con aforo en alerta o saturados (>= 70%)
        saturated_places = list(TouristPlace.objects.filter(traffic_state__in=['AMARILLO', 'ROJO']))

    # Si ninguno está saturado, tomar el que tenga mayor ocupación para demostrar el motor
    if not saturated_places:
        highest = TouristPlace.objects.all().order_by('-current_occupancy').first()
        if highest:
            saturated_places = [highest]

    # Destinos candidatos para descongestión: M1 solo evalúa distancia sin usar
    # la ocupación del destino (Tabla III); M2-M4 filtran candidatos en verde (< 70%).
    if strategy == 'M1':
        alternatives = TouristPlace.objects.exclude(id__in=[p.id for p in saturated_places])
    else:
        alternatives = TouristPlace.objects.filter(traffic_state='VERDE')
        if not alternatives.exists():
            # Respaldo: destinos alternativos que no estén llenos (nunca un recinto en ROJO).
            alternatives = TouristPlace.objects.filter(is_alternative_destination=True).exclude(traffic_state='ROJO')

    recommendations = []

    for sat in saturated_places:
        for alt in alternatives:
            if sat.id == alt.id:
                continue

            distance_km = calculate_distance_km(sat.latitude, sat.longitude, alt.latitude, alt.longitude)
            estimated_transit_min = max(5, int(distance_km * 4)) # Estimación de tránsito en Lima (~15 km/h promedio)

            # Filtrado: se excluyen los recintos que estarán cerrados a la llegada del turista.
            if enforce_hours and not is_open_at_arrival(now + timedelta(minutes=estimated_transit_min)):
                continue

            # Componente M (Motivación): Mayor si el alternativo tiene mucho espacio libre y mensaje atractivo
            free_slots = max(0, alt.max_capacity - alt.current_occupancy)
            # Ocupación esperada cuando el turista llegue (modelo XGBoost; persistencia si no hay modelo)
            forecast = predict_occupancy(alt, estimated_transit_min)
            free_slots_arrival = max(0, alt.max_capacity - forecast['predicted_occupancy'])
            # Filtrado (M4): se excluyen los destinos con saturación proyectada a la llegada (Ô_i >= C_i).
            if strategy == 'M4' and free_slots_arrival <= 0:
                continue
            motivation_now = motivation_score(free_slots, alt.max_capacity)
            motivation_arrival = motivation_score(free_slots_arrival, alt.max_capacity)
            
            # Componente A (Habilidad / Facilidad): Inversamente proporcional a la distancia/tiempo
            ability_score = max(0.2, min(1.0, 1.0 - (estimated_transit_min / 60.0)))

            # Componente P (Disparador / Trigger): Muy alto si el origen está ROJO, medio si está AMARILLO
            trigger_priority = "ALTO" if sat.traffic_state == 'ROJO' else "MEDIO"

            # Score combinado Fogg B = M * A (M3 con la ocupación actual, M4 con la predicha)
            fogg_now = round(motivation_now * ability_score, 2)
            fogg_arrival = round(motivation_arrival * ability_score, 2)
            fogg_index = fogg_now if strategy == 'M3' else fogg_arrival

            motivation_msg = alt.fogg_motivation_text or f"Descubre la historia viva en {alt.district}. ¡Sin esperas ni colas!"
            ability_msg = f"A tan solo {distance_km} km ({estimated_transit_min} minutos en transporte) desde tu ubicación."
            
            if sat.traffic_state == 'ROJO':
                trigger_msg = f"{sat.name} ha completado su aforo máximo. ¡Elige {alt.name} y accede inmediatamente!"
            else:
                trigger_msg = f"Afluencia alta en {sat.name} ({sat.occupancy_percentage}%). Recomendamos visitar {alt.name} para un recorrido tranquilo."

            # Mensajes compactos para la tarjeta; los textos completos siguen disponibles para el banner.
            motivation_short = alt.fogg_motivation_short.strip() or f"Descubre una alternativa en {alt.district}."
            ability_short = f"A {distance_km:.2f} km · {estimated_transit_min} min en transporte desde el origen."
            if alt.traffic_state == 'VERDE' and free_slots > 0:
                capacity_label = 'cupo libre' if free_slots == 1 else 'cupos libres'
                if sat.traffic_state == 'ROJO':
                    trigger_short = f"Evita la saturación del origen: el destino tiene {free_slots} {capacity_label}."
                else:
                    trigger_short = f"El destino tiene {free_slots} {capacity_label} para una visita más tranquila."
            else:
                trigger_short = "Revisa el aforo del destino antes de iniciar el recorrido."
            arrival_label = 'cupo libre' if free_slots_arrival == 1 else 'cupos libres'
            arrival_short = f"Se estiman {free_slots_arrival} {arrival_label} a tu llegada ({estimated_transit_min} min)."

            recommendations.append({
                "origin_place": {
                    "id": sat.id,
                    "name": sat.name,
                    "current_occupancy": sat.current_occupancy,
                    "max_capacity": sat.max_capacity,
                    "occupancy_percentage": sat.occupancy_percentage,
                    "traffic_state": sat.traffic_state
                },
                "recommended_place": {
                    "id": alt.id,
                    "name": alt.name,
                    "district": alt.district,
                    "category": alt.get_category_display(),
                    "current_occupancy": alt.current_occupancy,
                    "max_capacity": alt.max_capacity,
                    "occupancy_percentage": alt.occupancy_percentage,
                    "traffic_state": alt.traffic_state,
                    "available_capacity": free_slots
                },
                "forecast": {
                    "horizon_min": forecast['horizon_min'],
                    "predicted_occupancy_at_arrival": forecast['predicted_occupancy'],
                    "predicted_available_capacity": free_slots_arrival,
                    "source": forecast['source'],
                },
                "strategy": strategy,
                "_rank": {
                    'M1': -distance_km,
                    'M2': free_slots / max(1, alt.max_capacity),
                    'M3': fogg_now,
                    'M4': fogg_arrival,
                }[strategy],
                "fogg_model": {
                    "fogg_score": fogg_index,
                    "trigger_priority": trigger_priority,
                    "motivation": motivation_msg,
                    "ability": ability_msg,
                    "trigger": trigger_msg,
                    "motivation_short": motivation_short,
                    "ability_short": ability_short,
                    "trigger_short": trigger_short,
                    "arrival_short": arrival_short,
                    "distance_km": distance_km,
                    "estimated_transit_minutes": estimated_transit_min,
                    "cta_button": "Trazar Ruta y Explorar"
                }
            })

    # Ordenar según la estrategia, de mayor a menor
    recommendations.sort(key=lambda x: x['_rank'], reverse=True)
    for item in recommendations:
        del item['_rank']
    return recommendations
