from django.urls import path

from .views import OccupancyForecastAPIView

urlpatterns = [
    path('forecast/<int:place_id>/', OccupancyForecastAPIView.as_view(), name='api-forecast'),
]
