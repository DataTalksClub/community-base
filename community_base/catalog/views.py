from collections.abc import Callable, Iterable
from dataclasses import dataclass
from itertools import islice

from django.http import HttpRequest, HttpResponse, JsonResponse
from django.shortcuts import render
from django.urls import URLPattern, path, reverse
from django.views.decorators.http import require_safe

from .schema import CatalogEntry

EntrySource = Callable[[], Iterable[CatalogEntry]]


@dataclass(frozen=True)
class Catalog:
    name: str
    description: str
    courses: EntrySource
    events: EntrySource
    template_name: str
    upcoming_events: EntrySource = tuple


def catalog_urlpatterns(catalog: Catalog) -> list[URLPattern]:
    """Mount the public catalog with site-owned data providers and page shell."""

    def links(request: HttpRequest) -> dict[str, str]:
        return {
            kind: request.build_absolute_uri(reverse(f"public_catalog_{kind}"))
            for kind in ("guide", "courses", "events")
        }

    @require_safe
    def guide(request: HttpRequest) -> HttpResponse:
        urls = links(request)
        return render(
            request,
            catalog.template_name,
            {
                "catalog_links": urls,
                "catalog_courses": list(catalog.courses()),
                "catalog_events": list(islice(catalog.upcoming_events(), 4)),
                "canonical_url": urls["guide"],
            },
        )

    @require_safe
    def llms(request: HttpRequest) -> HttpResponse:
        urls = links(request)
        return HttpResponse(
            f"# {catalog.name}\n\n"
            f"> {catalog.description}\n\n"
            "## Catalog\n\n"
            f"- [Community and registration guide]({urls['guide']})\n"
            f"- [Courses JSON]({urls['courses']})\n"
            f"- [Events JSON]({urls['events']})\n",
            content_type="text/plain; charset=utf-8",
        )

    def feed(kind: str, source: EntrySource) -> Callable[[HttpRequest], JsonResponse]:
        @require_safe
        def view(request: HttpRequest) -> JsonResponse:
            entries = []
            for item in source():
                entry = item.as_json()
                entry["url"] = request.build_absolute_uri(item.url)
                if item.registration_url:
                    entry["registration_url"] = request.build_absolute_uri(item.registration_url)
                entries.append(entry)
            return JsonResponse({"schema_version": 1, "kind": kind, "items": entries})

        return view

    return [
        path("for-agents", guide, name="public_catalog_guide"),
        path("llms.txt", llms, name="public_catalog_llms"),
        path(
            "api/catalog/courses.json",
            feed("courses", catalog.courses),
            name="public_catalog_courses",
        ),
        path(
            "api/catalog/events.json", feed("events", catalog.events), name="public_catalog_events"
        ),
    ]
