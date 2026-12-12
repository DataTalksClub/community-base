from datetime import date
from decimal import Decimal
from types import ModuleType

from django.test import SimpleTestCase, override_settings

from community_base.catalog.schema import CatalogEntry, CatalogPrice
from community_base.catalog.views import Catalog, catalog_urlpatterns

_urlconf = ModuleType("test_catalog_urls")
_urlconf.urlpatterns = catalog_urlpatterns(
    Catalog(
        name="Example community",
        description="Learn alongside other builders.",
        courses=lambda: [
            CatalogEntry(
                id="course",
                name="Example course",
                url="/courses/course",
                status="upcoming",
                starts_at=date(2027, 1, 15),
                price=CatalogPrice(Decimal("25.00"), "EUR", "month"),
                registration_url="https://signup.example/course",
            )
        ],
        events=tuple,
        template_name="unused.html",
    )
)


@override_settings(ROOT_URLCONF=_urlconf)
class PublicCatalogTests(SimpleTestCase):
    def test_feed_publishes_only_shared_fields_with_absolute_urls(self):
        response = self.client.get("/api/catalog/courses.json")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "application/json")
        self.assertEqual(
            response.json(),
            {
                "kind": "courses",
                "schema_version": 1,
                "items": [
                    {
                        "id": "course",
                        "name": "Example course",
                        "url": "http://testserver/courses/course",
                        "status": "upcoming",
                        "description": None,
                        "starts_at": "2027-01-15",
                        "ends_at": None,
                        "price": {"amount": "25.00", "currency": "EUR", "interval": "month"},
                        "format": None,
                        "registration_url": "https://signup.example/course",
                    }
                ],
            },
        )

    def test_discovery_lists_all_catalog_resources(self):
        response = self.client.get("/llms.txt")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        for path in ("/for-agents", "/api/catalog/courses.json", "/api/catalog/events.json"):
            self.assertContains(response, f"http://testserver{path}")
        response = self.client.get("/api/catalog/events.json")
        self.assertEqual(response.json(), {"kind": "events", "schema_version": 1, "items": []})
        self.assertEqual(self.client.head("/api/catalog/events.json").status_code, 200)
        self.assertEqual(self.client.post("/api/catalog/events.json").status_code, 405)
