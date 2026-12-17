import datetime as dt

from steamsift import calendar, steam


def test_seasonal_rollover_expires_pre_sale_data(monkeypatch):
    sale = calendar.Event("Steam Winter Sale", "sale", dt.date(2026, 12, 17), dt.date(2027, 1, 4))
    monkeypatch.setattr(calendar._cache, "get", lambda *args: [sale.to_json()])
    launch = dt.datetime(2026, 12, 17, 18, tzinfo=dt.UTC)
    assert steam.sale_ttl(7200, launch + dt.timedelta(minutes=3)) == 180
    assert steam.sale_ttl(7200, launch + dt.timedelta(minutes=43)) == 900
    assert steam.sale_ttl(7200, launch + dt.timedelta(days=1)) == 7200
    assert steam.sale_ttl(7200, launch - dt.timedelta(hours=3)) == 7200
    monkeypatch.setattr(calendar._cache, "get", lambda *args: None)
    assert steam.sale_ttl(7200, launch) == 7200
