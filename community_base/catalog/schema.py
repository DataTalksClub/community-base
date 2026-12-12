from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from typing import Literal

PriceInterval = Literal["month", "year"]
CatalogDate = date | datetime | str  # Strings preserve published ISO 8601 precision.


@dataclass(frozen=True)
class CatalogPrice:
    amount: Decimal
    currency: str | None = None
    interval: PriceInterval | None = None

    def as_json(self) -> dict[str, str | None]:
        return {
            "amount": str(self.amount),
            "currency": self.currency,
            "interval": self.interval,
        }


@dataclass(frozen=True)
class CatalogEntry:
    id: str
    name: str
    url: str
    status: str
    description: str | None = None
    starts_at: CatalogDate | None = None
    ends_at: CatalogDate | None = None
    price: CatalogPrice | None = None
    format: str | None = None
    registration_url: str | None = None

    @property
    def status_label(self) -> str:
        return {
            "active": "In progress",
            "live_running": "Live cohort running",
            "upcoming_announced": "Upcoming cohort",
            "between": "Between live cohorts",
            "self_paced_only": "Self-paced",
            "open_dated": "Registration open",
            "open_undated": "Registration open, date to be announced",
            "self_paced": "Self-paced",
        }.get(self.status, self.status.replace("_", " ").capitalize())

    def as_json(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "description": self.description,
            "url": self.url,
            "status": self.status,
            "starts_at": self.starts_at.isoformat()
            if isinstance(self.starts_at, date)
            else self.starts_at,
            "ends_at": self.ends_at.isoformat() if isinstance(self.ends_at, date) else self.ends_at,
            "price": self.price.as_json() if self.price else None,
            "format": self.format,
            "registration_url": self.registration_url,
        }
