"""Offline tests of the optional public tariff source."""

import asyncio

import aiohttp
import pytest
from aioresponses import aioresponses

from custom_components.cello import catalog


def _row(label: str, value: str = "") -> str:
    price = f'<div class="left-side"><div class="price">{value}</div></div>' if value else ""
    return f'<div class="row-this"><div class="right-side"><img alt="">{label}</div>{price}</div>'


_GROUP = f"""
<div class="zone-group">
  <div class="name d-flex"> מרכז &amp; חוף
    <div class="name-st"><span>ימי חול</span><span>יום שישי</span></div>
  </div>
  <div class="time">שעת התחלה:   07:30</div>
  <div class="time">שעת סיום: 17:00</div>
  {_row("תעריף לשעה", "<span>₪</span> 5.30")}
  {_row("תעריף לשעה", "<span>₪</span> 0.00")}
  {_row("60 דקות חניה בחינם (יומי)")}
  {_row("זמן חניה מקסימלי", "03:00 שעות")}
</div>
"""
_CITY = '<div data-city="בני עי"ש"><div class="q"><span>בני עי"ש</span></div>'
_PAGE = f"{_CITY}{_GROUP}</div>"


def test_preserves_schedules_rates_and_visible_names():
    second = _GROUP.replace("07:30", "09:00").replace(_row("זמן חניה מקסימלי", "03:00 שעות"), "")
    html = f'{_CITY}{_GROUP}{second}</div><div data-city="עיר אחרת">{_GROUP}</div>'
    result = catalog.parse_catalog(html)
    first, later = result['בני עי"ש']["מרכז & חוף"]
    assert first == {
        "days": ["ימי חול", "יום שישי"],
        "start": "07:30",
        "end": "17:00",
        "rates": [
            {"label": "תעריף לשעה", "value": "₪ 5.30"},
            {"label": "תעריף לשעה", "value": "₪ 0.00"},
        ],
        "max_duration": "03:00",
        "notes": ["60 דקות חניה בחינם (יומי)"],
    }
    assert later["start"] == "09:00"
    assert later["max_duration"] is None
    assert result["עיר אחרת"]["מרכז & חוף"] == [first]


@pytest.mark.parametrize(
    "html", ["<p>Not a catalog</p>", _PAGE[:-6], _PAGE.replace("07:30", "57:30"), _PAGE + _CITY]
)
def test_reject_incomplete_data(html):
    with pytest.raises(catalog.CatalogError):
        catalog.parse_catalog(html)


async def test_share_concurrent_requests_and_expire_cache(monkeypatch):
    with aioresponses() as requests:
        requests.get(catalog.CATALOG_URL, body=_PAGE)
        requests.get(catalog.CATALOG_URL, body=_PAGE.replace("07:30", "09:00"))
        async with aiohttp.ClientSession() as session:
            monkeypatch.setattr(catalog, "monotonic", lambda: 0)
            a, b = await asyncio.gather(catalog.fetch_catalog(session), catalog.fetch_catalog(session))
            assert a == b == catalog.parse_catalog(_PAGE)
            monkeypatch.setattr(catalog, "monotonic", lambda: 6 * 3600)
            updated = await catalog.fetch_catalog(session)
            assert updated['בני עי"ש']["מרכז & חוף"][0]["start"] == "09:00"


async def test_no_cache_for_failures_and_reject_oversized_body(monkeypatch):
    monkeypatch.setattr(catalog, "_MAX_BYTES", len(_PAGE.encode()))
    with aioresponses() as requests:
        requests.get(catalog.CATALOG_URL, status=503)
        requests.get(catalog.CATALOG_URL, exception=TimeoutError())
        requests.get(catalog.CATALOG_URL, body=_PAGE + " ")
        requests.get(catalog.CATALOG_URL, body=_PAGE)
        async with aiohttp.ClientSession() as session:
            for error in ("503", "Could not fetch", "too large"):
                with pytest.raises(catalog.CatalogError, match=error):
                    await catalog.fetch_catalog(session)
            assert await catalog.fetch_catalog(session) == catalog.parse_catalog(_PAGE)
