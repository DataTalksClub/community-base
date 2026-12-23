"""URLs for self-service profile name correction and certificate reissue."""

from django.urls import path

from community_base.coursework import certificate_reissue_views

urlpatterns = [
    path(
        "name-correction/",
        certificate_reissue_views.name_correction_view,
        name="coursework_name_correction",
    ),
    path(
        "name-correction/retry/",
        certificate_reissue_views.retry_certificate_reissue_view,
        name="coursework_name_correction_retry",
    ),
]
