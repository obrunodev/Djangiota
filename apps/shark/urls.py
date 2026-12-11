from django.urls import path

from . import views

app_name = 'shark'

urlpatterns = [
    path('briefing/', views.shark_briefing, name='briefing'),
    path('dismiss/', views.shark_dismiss, name='dismiss'),
]
