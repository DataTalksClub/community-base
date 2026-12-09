from __future__ import annotations

import importlib

import pytest
from django.urls import NoReverseMatch, clear_url_caches, reverse

from community_base.mail import studio_urls

ROUTES = (
    "community_base_mail_announcements",
    "community_base_mail_announcement_compose",
    "community_base_mail_announcement_detail",
)


def _names():
    return {getattr(p, "name", None) for p in studio_urls.urlpatterns}


@pytest.fixture
def mount_with(settings):
    """Reload the Studio URLconf for a given adapter, restoring both afterwards."""

    original = settings.COMMUNITY_BASE.get("SERVICE_ANNOUNCEMENT_ADAPTER")

    def apply(adapter):
        settings.COMMUNITY_BASE["SERVICE_ANNOUNCEMENT_ADAPTER"] = adapter
        importlib.reload(studio_urls)
        clear_url_caches()

    yield apply
    settings.COMMUNITY_BASE["SERVICE_ANNOUNCEMENT_ADAPTER"] = original
    importlib.reload(studio_urls)
    clear_url_caches()


def test_routes_are_mounted_when_an_adapter_is_configured(mount_with):
    mount_with("tests.mail.test_service_announcements.FakeAnnouncementAdapter")
    assert set(ROUTES) <= _names()


def test_no_announcement_route_is_mounted_without_an_adapter(mount_with):
    mount_with(None)
    assert not set(ROUTES) & _names()
    assert "community_base_mail_deliveries" in _names()


def test_the_installed_testproject_resolves_the_list_route():
    assert reverse("community_base_mail_announcements")
    with pytest.raises(NoReverseMatch):
        reverse("community_base_mail_nonexistent")


def test_the_navigation_entry_follows_the_same_setting(settings):
    from community_base.studio.registry import _sections

    destination = next(d for d in _sections["operations"].destinations if d.key == "announcements")
    assert destination.feature_flag == "SERVICE_ANNOUNCEMENT_ADAPTER"
