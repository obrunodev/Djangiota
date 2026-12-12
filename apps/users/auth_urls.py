from django.urls import path

from . import views

app_name = 'auth'

urlpatterns = [
    path('login/', views.DjangiotaLoginView.as_view(), name='login'),
    path('logout/', views.DjangiotaLogoutView.as_view(), name='logout'),
    path('register/', views.register_view, name='register'),
    path('perfil/', views.profile_view, name='profile'),
    path('senha/', views.DjangiotaPasswordChangeView.as_view(), name='password_change'),
    path(
        'password-reset/',
        views.DjangiotaPasswordResetView.as_view(),
        name='password_reset',
    ),
    path(
        'password-reset/done/',
        views.DjangiotaPasswordResetDoneView.as_view(),
        name='password_reset_done',
    ),
    path(
        'reset/<uidb64>/<token>/',
        views.DjangiotaPasswordResetConfirmView.as_view(),
        name='password_reset_confirm',
    ),
    path(
        'reset/done/',
        views.DjangiotaPasswordResetCompleteView.as_view(),
        name='password_reset_complete',
    ),
]
