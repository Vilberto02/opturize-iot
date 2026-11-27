from django.contrib import admin
from django.urls import path, include

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/', include('places.urls')),
    path('api/', include('recommendations.urls')),
    path('api/', include('forecasting.urls')),
]
