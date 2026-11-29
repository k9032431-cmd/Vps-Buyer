"""Hetzner's current API: availability per location in server_types[].locations[] (the 'deprecated' field and
datacenter type lists are gone) — retired or not-sold types are not offered."""
from bot.providers.hetzner import HetznerClient


def test_hetzner_locations():
    sold = HetznerClient._sold_in
    t = {"locations": [{"id": 1, "name": "fsn1", "deprecation": None},
                       {"id": 2, "name": "nbg1", "deprecation": {"announced": "2025-01-01T00:00:00Z",
                                                                  "unavailable_after": "2025-12-31T00:00:00Z"}},
                       {"id": 3, "name": "hel1", "deprecation": {"announced": "2026-01-01T00:00:00Z",
                                                                  "unavailable_after": "2099-01-01T00:00:00Z"}},
                       {"id": 4, "name": "ash", "available": False}]}
    assert sold(t, "fsn1") is True
    assert sold(t, "nbg1") is False, "retired there"
    assert sold(t, "hel1") is True, "announced, still orderable"
    assert sold(t, "ash") is False and sold(t, "sin") is False, "not sold / not listed"
    assert sold({"prices": []}, "fsn1") is None, "old API shape: decided elsewhere"


if __name__ == "__main__":
    test_hetzner_locations()
    print("OK")


def test_flavors_per_location():
    import asyncio
    c = HetznerClient("t")
    price = {"location": "fsn1", "price_hourly": {"gross": "0.0060"}, "price_monthly": {"gross": "3.79"}}
    types = [
        {"id": 1, "name": "cx22", "cores": 2, "memory": 4.0, "disk": 40, "prices": [price],
         "locations": [{"name": "fsn1", "deprecation": {"unavailable_after": "2025-12-31T00:00:00Z"}}]},
        {"id": 9, "name": "cx23", "cores": 2, "memory": 4.0, "disk": 40, "prices": [price],
         "locations": [{"name": "fsn1", "deprecation": None}]}]

    async def fake_all(path, key, params=None):
        assert path == "/server_types", "the old datacenters API is not needed"
        return types
    c._all = fake_all
    assert [f.id for f in asyncio.run(c.list_flavors("fsn1"))] == ["cx23"], "retired cx22 not offered"


if __name__ == "__main__":
    test_flavors_per_location()
    print("OK")
