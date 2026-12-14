from django.urls import include, path, re_path

from store.errors import not_found_view

urlpatterns = [
    path("api/", include("store.urls")),
    # Unknown routes get the JSON error envelope even with DEBUG on.
    re_path(r"^.*$", not_found_view),
]

handler404 = "store.errors.not_found_view"
handler500 = "store.errors.server_error_view"
