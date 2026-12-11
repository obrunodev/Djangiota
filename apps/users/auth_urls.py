from django.urls import path

from . import views

app_name = 'auth'

urlpatterns = [
    path('login/', views.DjangiotaLoginView.as_view(), name='login'),
    path('logout/', views.DjangiotaLogoutView.as_view(), name='logout'),
    path('register/', views.register_view, name='register'),
]
