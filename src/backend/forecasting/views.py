from django.shortcuts import get_object_or_404
from rest_framework import status
from rest_framework.response import Response
from rest_framework.views import APIView

from places.models import TouristPlace
from .predictor import predict_occupancy


class OccupancyForecastAPIView(APIView):
    """Ocupación esperada de un recinto dentro de `horizon` minutos (por defecto 30)."""

    def get(self, request, place_id):
        place = get_object_or_404(TouristPlace, id=place_id)
        try:
            horizon = float(request.query_params.get('horizon', 30))
        except ValueError:
            return Response({'error': 'horizon debe ser un número de minutos.'}, status=status.HTTP_400_BAD_REQUEST)
        if horizon <= 0:
            return Response({'error': 'horizon debe ser mayor que 0.'}, status=status.HTTP_400_BAD_REQUEST)
        return Response(predict_occupancy(place, horizon))
