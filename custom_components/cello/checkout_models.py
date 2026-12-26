"""Displayable terms and a private, provider-specific operation for a single vehicle."""

from dataclasses import dataclass, field


@dataclass(frozen=True, slots=True)
class Offer:
    action: str
    label: str
    title: str
    terms: str
    amount: float | None
    payload: dict = field(repr=False)
    recurring: str = ""
    terms_url: str = ""

    def public(self) -> dict:
        """Keep provider parameters server-side, including ticket and transaction identifiers."""
        return {
            "title": self.title,
            "label": self.label,
            "terms": self.terms,
            "amount": self.amount,
            "recurring": self.recurring,
            "terms_url": self.terms_url,
        }


@dataclass(frozen=True, slots=True)
class Item:
    title: str
    detail: str
    offers: tuple[Offer, ...] = ()
