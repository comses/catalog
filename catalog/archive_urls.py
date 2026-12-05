"""The deployed archive exposes only reviewed publications and their visualizations."""

from django.urls import include, path
from django.views.decorators.http import require_safe

from catalog.core import views

archive = [
    path("", require_safe(views.public_home), name="public-home"),
    path("publications/", require_safe(views.public_search_view), name="public-search"),
    path(
        "publications/<int:pk>/", require_safe(views.PublicationDetailView.as_view()), name="public-publication-detail"
    ),
    path("visualization/", require_safe(views.public_visualization_view), name="public-visualization"),
]
urlpatterns = [path("", include((archive, "core")))]
