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

    @property
    def ticket_type(self) -> str | None:
        return {"lot_qr": "qr", "lot_barcode": "barcode"}.get(self.action)

    @property
    def auto_renewal(self) -> bool:
        return self.action == "lot_auto_on"

    def public(self) -> dict:
        """Keep provider parameters server-side, including ticket and transaction identifiers."""
        return {
            "title": self.title,
            "label": self.label,
            "terms": self.terms,
            "amount": self.amount,
            "recurring": self.recurring,
            "terms_url": self.terms_url,
            **({"ticket_type": self.ticket_type} if self.ticket_type else {}),
            **({"auto_renewal": True} if self.auto_renewal else {}),
        }


@dataclass(frozen=True, slots=True)
class Item:
    title: str
    detail: str
    offers: tuple[Offer, ...] = ()
