from django.urls import path

from community_base.mail import announcement_views, catalog_studio, studio

urlpatterns = [
    path(
        "announcements/",
        announcement_views.announcement_list,
        name="community_base_mail_announcements",
    ),
    path(
        "announcements/compose/<str:scope_type>/<str:scope_id>/",
        announcement_views.announcement_compose,
        name="community_base_mail_announcement_compose",
    ),
    path(
        "announcements/<uuid:announcement_id>/",
        announcement_views.announcement_detail,
        name="community_base_mail_announcement_detail",
    ),
    path(
        "mail/templates/",
        catalog_studio.template_list,
        name="community_base_mail_templates",
    ),
    path(
        "mail/templates/<str:template_key>/",
        catalog_studio.template_detail,
        name="community_base_mail_template",
    ),
    path("mail/", studio.deliveries_list, name="community_base_mail_deliveries"),
    path(
        "mail/<uuid:delivery_id>/",
        studio.delivery_detail,
        name="community_base_mail_delivery",
    ),
]
