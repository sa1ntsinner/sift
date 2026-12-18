"""Real ITAD log, request/cache, verdict and objective-score contracts."""
import datetime as dt
import re
import json
import time
from dataclasses import asdict, replace
from pathlib import Path

import pytest
import requests

from steamsift import db, itad, net
from steamsift.cli import _rec_to_dict
from steamsift.itad import Bundle, History, parse_bundles, parse_history
from steamsift.query import Query, parse
from steamsift.recommender import Rec, Verdict, verdict
from steamsift.steam import Item

FIXTURES = Path(__file__).parent / "fixtures"
TODAY = dt.date(2026, 10, 24)
NOW = dt.datetime(2026, 10, 24, tzinfo=dt.timezone.utc)


def fixture(name):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def change(days, cut, regular=1000):
    return {"timestamp": (TODAY - dt.timedelta(days=days)).isoformat(), "shop": {"id": 61},
            "deal": {"cut": cut, "regular": {"amountInt": regular}}}


@pytest.mark.parametrize("name,tier,sales,low,gap", [
    ("re2", "frequent", 19, 80, 43),
    ("bioshock", "frequent", 18, 75, 42),
    ("stardew", "regular", 11, 50, 68),
    ("bg3", "frequent", 18, 30, 38),
    ("disco", "frequent", 21, 90, 36),
])
def test_recorded_history(name, tier, sales, low, gap):
    log = fixture(f"itad_history_{name}.json")
    today = max(dt.datetime.fromisoformat(r["timestamp"]).date() for r in log)
    h = parse_history(log, today)
    assert (h.tier, h.sales_2y, h.low_2y_cut, h.gap_days) == (tier, sales, low, gap)
    assert h.covered_days > 1000
    assert h.low_1y_cut <= h.low_2y_cut <= h.best_cut
    assert h.points == sorted(h.points, key=lambda p: p[0])
    assert all(0 <= (today - dt.date.fromisoformat(day)).days <= 730 for day, _ in h.points)
    assert h == parse_history(list(reversed(log)), today)


def test_open_sales_and_cut_changes_are_one_event():
    rows = [change(900, 0), change(700, 50), change(690, 60), change(680, 0),
            change(500, 40), change(490, 0), change(10, 70), change(1, 80)]
    h = parse_history(rows, TODAY, store_low_cut=90)
    assert (h.sales_2y, h.gap_days, h.typical_cut, h.since_last_days) == (2, 200, 50, 490)
    assert (h.best_cut, h.low_1y_cut, h.low_2y_cut) == (90, 80, 80)
    assert h.tier == "rare"
    closed = parse_history(rows + [change(0, 0)], TODAY)
    assert (closed.sales_2y, closed.typical_cut, closed.since_last_days) == (3, 60, 0)
    assert closed.gap_days == 345


def test_window_lows_carry_forward_without_counting_old_start():
    h = parse_history([change(900, 0), change(800, 85), change(600, 0),
                       change(400, 70), change(300, 0)], TODAY)
    assert (h.low_2y_cut, h.low_1y_cut, h.sales_2y) == (85, 70, 1)
    assert h.points[0] == ((TODAY - dt.timedelta(days=730)).isoformat(), 85)
    assert parse_history([change(900, 0)], TODAY).low_2y_cut == 0


def test_log_that_misses_the_running_sale_is_not_trusted():
    # Resident Evil 6, 2026-10-31: ITAD's log stopped in January 2024 at full price, Steam has it at −75% now.
    rows = [change(1000, 75, 2999), change(990, 0, 2999), change(970, 83, 2999), change(960, 0, 2999)]
    h = parse_history(rows, TODAY, store_low_cut=83, store_low_cents=509, regular_cents=2999)
    assert (h.last_cut, h.last_day) == (0, (TODAY - dt.timedelta(days=960)).isoformat())
    assert h.tier == "rare" and verdict(75, h, today=TODAY).kind != "hot"
    assert itad.trusted(h, 75, TODAY) is None and verdict(75, None, today=TODAY) == Verdict()
    # trusted as long as the log is recent, the game is not on sale, even if the last entry was a discount
    assert itad.trusted(h, 0, TODAY) is h
    fresh = parse_history([change(900, 0), change(200, 0, 1200)], TODAY)
    assert itad.trusted(fresh, 50, TODAY) is fresh
    running = parse_history([change(900, 0), change(400, 60)], TODAY)
    assert itad.trusted(running, 60, TODAY) is None
    assert itad.trusted(None, 50, TODAY) is None and itad.trusted(History(80), 50, TODAY) == History(80)


def test_low_2y_reason_never_shows_zero_percent():
    # decided in cents: the log's 2-year low cut is 0 (full price all window), today's −75% is the 2-year low
    h = History(83, low_2y_cut=0, low_cents=509, low_2y_cents=2999, regular_cents=2999,
                covered_days=730, sales_2y=3, gap_days=200)
    assert verdict(75, h, today=TODAY) == Verdict("great", "low_2y", 75)


def test_raises_fake_discount_and_ignored_bad_rows():
    h = parse_history([change(900, 0), change(80, 0, 1200), change(30, 10, 1400)], TODAY)
    assert h.raised_days == 30 and h.raised_from == 1200
    assert h.fake_discount(10) and not h.fake_discount(0)     # $12.60 after a raise from $12: the old price back
    assert not h.fake_discount(50)                            # $7 is below the old $12: a real sale
    assert History(80, raised_days=5).fake_discount(50)       # old base unknown: any cut after a raise is suspect
    assert not replace(h, raised_days=61).fake_discount(50)
    assert replace(h, raised_days=60).fake_discount(1)
    assert replace(h, raised_days=0).fake_discount(1)
    assert not parse_history([change(900, 0), change(121, 50, 2000)], TODAY).fake_discount(50)
    assert parse_history([{}, {"timestamp": "bad", "deal": {}},
                          dict(change(1, 99), shop={"id": 6})], TODAY) == History()


def test_history_methods_and_tier_boundaries():
    assert not History(80).is_atl(79)
    assert History(80).is_atl(80)
    assert History(90, low_2y_cut=70).is_2y_low(70)
    assert not History(90, low_2y_cut=70).is_2y_low(69)
    assert not History().is_2y_low(0)
    assert History(80).tier == "unknown"
    assert History(80, covered_days=364, sales_2y=2, gap_days=20).tier == "unknown"
    assert History(80, covered_days=365, gap_days=45).tier == "frequent"
    assert History(80, covered_days=539, sales_2y=2).tier == "regular"
    assert History(80, covered_days=540, sales_2y=2).tier == "rare"
    assert History(80, covered_days=730, sales_2y=12).tier == "frequent"
    assert History(80).rarity(50) == 0.4
    assert History(80).rarity(80) == pytest.approx(0.6)


@pytest.mark.parametrize("cut,h,extra,expected", [
    (80, History(80, raised_days=2), {}, Verdict("nope", "fake", 2)),
    (80, History(80), {}, Verdict("ok", "atl_unknown", 80)),               # no log: can't call it rare
    (80, History(80, sales_2y=3, gap_days=200, covered_days=730), {}, Verdict("ok", "atl_unknown", 80)),
    (80, History(80, sales_2y=19, gap_days=43, covered_days=730), {}, Verdict("ok", "returns", 43)),
    (80, History(80, sales_2y=14, covered_days=730), {}, Verdict("ok", "returns", 52)),
    (70, History(90, low_2y_cut=70), {}, Verdict("ok", "low_2y", 70)),
    (60, History(90, typical_cut=60, sales_2y=2, covered_days=730), {}, Verdict("nope", "cheaper_before", 75)),
    (75, History(90, covered_days=400), {}, Verdict("nope", "cheaper_before", 60)),     # $25 vs $10
    (75, History(80, covered_days=400), {}, Verdict("meh", "cheaper_before", 20)),      # $25 vs $20
    (89, History(90, typical_cut=70, covered_days=400), {}, Verdict("ok", "typical", 70)),
    (89, History(90, covered_days=400), {}, Verdict("ok", "typical", 90)),
    (50, None, {}, Verdict()),
    (0, History(90), {}, Verdict()),
    (50, History(), {}, Verdict()),
])
def test_every_verdict_rule(cut, h, extra, expected):
    assert verdict(cut, h, today=TODAY, **extra) == expected


def test_prices_not_percentages_decide_when_the_base_price_moved():
    # was $10 at −50% ($5); now the base price is $15, at −60% that is $6: deeper cut, higher price
    h = History(50, low_cents=500, regular_cents=1500, covered_days=730, sales_2y=6, gap_days=100)
    assert not h.is_atl(60) and h.cheaper_pct(60) == 17
    assert verdict(60, h, today=TODAY) == Verdict("meh", "cheaper_before", 17)
    assert h.is_atl(67)                                       # $4.95 beats the old $5
    # the base price went down from $20 to $10: −50% now ($5) equals the old −75% record
    down = History(75, low_cents=500, regular_cents=1000, covered_days=730, sales_2y=3, gap_days=200)
    assert down.is_atl(50) and verdict(50, down, today=TODAY).kind == "ok"
    # within a dollar of the record: not worth waiting for
    close = History(90, low_cents=199, regular_cents=1999, covered_days=730, sales_2y=8, gap_days=80)
    assert verdict(88, close, today=TODAY) == Verdict("ok", "typical", 90)     # $2.40 vs $1.99


def test_verdict_precedence_bundle_and_sale_boundaries():
    h = History(60, covered_days=730, sales_2y=15, low_2y_cut=55, typical_cut=55)
    b = Bundle("Active", "Humble", "url", 300, "USD", "2099-01-01T00:00:00+00:00")
    args = {"bundle": b, "price_cents": 500, "currency": "USD", "today": TODAY}
    assert verdict(50, h, **args) == Verdict("great", "bundle", 300)
    assert verdict(60, h, **args).reason == "returns"          # frequent record price: comes back
    assert verdict(50, replace(h, raised_days=1), **args).reason == "fake"
    no_bundle = dict(args, bundle=None)
    assert verdict(50, h, **no_bundle).reason == "cheaper_before"
    assert verdict(50, h, **dict(args, currency="EUR")).reason == "cheaper_before"
    assert verdict(50, h, **dict(args, price_cents=300)).reason == "cheaper_before"
    expired = replace(b, expiry_iso="2000-01-01T00:00:00+00:00")
    assert verdict(50, h, **dict(args, bundle=expired)).reason == "cheaper_before"


def bundle_entry(expiry="2027-01-01T00:00:00Z", publish="2026-01-01T00:00:00Z"):
    return {"title": "Bundle", "page": {"name": "Humble"}, "url": "https://example.com", "expiry": expiry,
            "publish": publish, "tiers": [
                {"price": {"amountInt": 100, "currency": "USD"}, "games": [{"id": "other"}]},
                {"price": {"amountInt": 300, "currency": "USD"}, "games": [{"id": "gid"}]},
                {"price": {"amountInt": 400, "currency": "USD"}, "games": [{"id": "gid"}]}]}


def test_bundle_tier_and_activity_filtering():
    assert parse_bundles([bundle_entry()], "gid", NOW).price_cents == 300
    assert parse_bundles([bundle_entry(expiry=None)], "gid", NOW)
    assert not parse_bundles([bundle_entry(expiry=None, publish="2020-01-01T00:00:00Z")], "gid", NOW)
    assert not parse_bundles([bundle_entry(expiry=NOW.isoformat())], "gid", NOW)
    assert not parse_bundles([bundle_entry(publish="2027-01-01T00:00:00Z")], "gid", NOW)
    assert not parse_bundles([bundle_entry()], "absent", NOW)
    ids = fixture("itad_ids.json")
    for name, aid in [("re2", 883710), ("bioshock", 7670), ("stardew", 413150), ("bg3", 1086940), ("disco", 632470)]:
        assert parse_bundles(fixture(f"itad_bundles_{name}.json"), ids[str(aid)],
                             dt.datetime(2100, 1, 1, tzinfo=dt.timezone.utc)) is None


@pytest.fixture
def api(monkeypatch):
    monkeypatch.setattr(itad, "_key", lambda: "test-key")
    for c in db.Cache.all:
        c._data, c._dirty = {}, set()
    for aid, gid in fixture("itad_ids.json").items():
        itad._id_cache.set(int(aid), gid)
    monkeypatch.setattr(itad, "price_history", lambda *args: [])


def test_fetch_split_prices_cache_incremental_merge_and_failure(api, monkeypatch):
    monkeypatch.setattr(f"{__name__}.TODAY", dt.date.today())
    calls = []
    log = [change(900, 0), change(50, 60), change(40, 0)]

    def request(url, params=None, payload=None, **kwargs):
        calls.append((url, params, payload))
        if "prices/v3" in url:
            return fixture("itad_prices_v3.json")
        assert "history/v2" in url
        return log

    monkeypatch.setattr(itad, "request_json", request)
    ids = [883710, 7670]
    result = itad.history(ids, deep=[883710])
    assert result[883710].covered_days == 900
    assert result[7670].covered_days == 0 and result[7670].tier == "unknown"
    assert result[7670].best_cut > 0
    assert len(calls) == 2
    since = calls[-1][1]["since"]
    assert re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ", since)   # ITAD answers 400 to fractional seconds
    assert (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(since)).days >= 1095
    itad.history(ids, deep=[883710])
    assert len(calls) == 2
    itad._hist_cache._data = {}
    itad.history(ids, deep=[883710])
    assert len(calls) == 2  # with the sale's start unknown the raw log is good for a few days
    itad._hist_cache._data = {}
    cached = itad._log_cache.get(883710)
    cached["fetched"] = time.time() - itad.QUIET_REFRESH - 3600
    log = [log[-1], change(1, 75)]
    itad.history(ids, deep=[883710])
    assert calls[-1][1]["since"] == itad._timestamp(change(40, 0)["timestamp"]).astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    assert len(itad._log_cache.get(883710)["log"]) == 4
    itad._hist_cache._data = {}
    itad._log_cache.get(883710)["fetched"] = 0
    monkeypatch.setattr(itad, "request_json", lambda *a, **kw: None)
    assert itad.history(ids, deep=[883710])[883710].covered_days == 900


def test_discounted_games_beyond_the_shortlist_get_logs_a_few_per_run(api, monkeypatch):
    # most HOT prices hide among games outside the top of the list: without a log they read "little data"
    asked = []

    def request(url, params=None, payload=None, **kwargs):
        if "prices/v3" in url:
            return fixture("itad_prices_v3.json")
        asked.append(params["id"])
        return [change(900, 0), change(50, 60), change(40, 0)]

    monkeypatch.setattr(itad, "request_json", request)
    monkeypatch.setattr(itad, "NEW_LOGS", 1)
    ids = [883710, 7670]
    result = itad.history(ids, deep=[], cuts={883710: 50, 7670: 0})
    assert result[883710].covered_days > 365                    # on sale: its log was fetched
    assert result[7670].covered_days == 0 and len(asked) == 1   # full price: not worth a call
    itad._hist_cache._data = {}
    assert itad.history(ids, deep=[], cuts={883710: 50})[883710].covered_days > 365    # cached log: no call
    assert len(asked) == 1
    monkeypatch.setattr(itad, "NEW_LOGS", 0)
    assert itad.history([7670], deep=[], cuts={7670: 40})[7670].covered_days == 0       # over the run's budget


def test_no_key_empty_paths_and_local_fallback(api, monkeypatch):
    monkeypatch.setattr(itad, "request_json", lambda *args, **kw: None)
    monkeypatch.setattr(itad, "price_history", lambda *args: [(change(900, 0)["timestamp"], 1000, 1000, 0),
                                                               (change(1, 60)["timestamp"], 400, 1000, 60)])
    assert itad.history([883710])[883710].best_cut == 60
    assert itad.bundles([883710]) == {}
    assert itad.history([]) == {}
    monkeypatch.setattr(itad, "_key", lambda: "")
    assert itad.history([883710]) == itad.bundles([883710]) == {}


def test_bundles_fetch_and_cache(api, monkeypatch):
    gid = fixture("itad_ids.json")["883710"]
    entry = bundle_entry(expiry="2099-01-01T00:00:00Z")
    for tier in entry["tiers"][1:]:
        tier["games"] = [{"id": gid}]
    calls = []

    def request(url, **kwargs):
        calls.append(url)
        return {"prices": [], "bundles": [entry]}      # one overview call answers for every game asked

    monkeypatch.setattr(itad, "request_json", request)
    assert itad.bundles([883710])[883710].price_cents == 300
    assert itad.bundles([883710])[883710].shop == "Humble"
    assert len(calls) == 1


@pytest.mark.parametrize("after", ["2", "Sat, 24 Oct 2099 00:00:00 GMT", "invalid"])
def test_429_retry_after_once(api, monkeypatch, after):
    calls, waits = [], []

    def request(*args, **kwargs):
        calls.append(1)
        response = requests.Response()
        response.status_code = 429
        response.headers["Retry-After"] = after
        return response

    monkeypatch.setattr(net.SESSION, "get", request)
    monkeypatch.setattr(net.time, "sleep", waits.append)
    monkeypatch.setattr(net, "_hold", {})
    assert itad._request("https://example.com") is None
    if after == "2" or after == "invalid":                  # short wait: sleep once, retry once
        assert len(calls) == 2 and waits == [2 if after == "2" else 1.0]
    else:                                                   # a long hold: no sleeping, the host is skipped
        assert len(calls) == 1 and waits == []
        assert itad._request("https://example.com/again") is None and len(calls) == 1


def test_deal_score_verdict_json_buy_filter_and_aliases():
    r = Rec(Item(1, "Test", cut=50, final_cents=500), 0, 0.8, 0, "", False,
            hist=History(80, covered_days=400), affinity=0.4)
    r.rescore()
    depth = 0.5 * (0.5 ** 0.9) + 0.5 * (50 / 80) ** 1.5
    assert r.deal_score == round(100 * (0.45 * depth + 0.2 * 0.5 + 0.25 * 0.8), 1)
    assert r.score == round(0.75 * r.deal_score + 0.25 * 40, 1)
    base = r.deal_score
    r.hist.raised_days = 10
    r.rescore()
    assert r.deal_score == pytest.approx(base * 0.6, abs=0.1)
    assert _rec_to_dict(r)["verdict"] == asdict(r.verdict)
    assert _rec_to_dict(r)["history"]["covered_days"] == 400
    assert Query(buy=True, min_cut=0, max_price=0).apply([r]) == []
    r.item.cut = 80
    r.is_wish = True
    r.hist = parse_history(sale_runs((250, 7, 50)), TODAY)
    r.rescore()
    assert parse("--buy").buy
    assert Query(buy=True, min_cut=0, max_price=0).apply([r]) == [r]
    for old in ["score", "atl", "rarity", "deal_value"]:
        assert parse(f"--sort {old}").sort == "deal"
    assert parse("--sort taste").sort == "match"
    assert parse("--sort discount").sort == "cut"


def test_engine_passes_full_ids_and_shortlist_and_attaches_bundle(monkeypatch):
    from helpers import item, make_ctx, offline_digest, racing_fan
    from steamsift import config, engine
    monkeypatch.setattr(config.cfg, "country", "US")
    lib, meta = racing_fan()
    offline_digest(monkeypatch)
    items = {30: item(30, "Deep", cut=50, price=500), 31: item(31, "Shallow", cut=50, price=500)}
    ctx = make_ctx(lib, meta, candidates=items)
    recs = [ctx.rec(it, False) for it in items.values()]
    seen = []
    b = Bundle("Active", "Humble", "url", 100, "USD", "2099-01-01T00:00:00Z")

    def history(ids, deep=None, cuts=None, deals=None):
        seen.append((ids, deep))
        assert cuts == {30: 50, 31: 50}
        return {30: History(90, covered_days=730, sales_2y=15), 31: History(90)}

    def bundles(ids):
        assert ids == [30]
        return {30: b}

    monkeypatch.setattr(itad, "history", history)
    monkeypatch.setattr(itad, "bundles", bundles)
    engine.enrich(recs, ctx, deep=[recs[0]])
    assert seen == [([30, 31], [30])]
    assert recs[0].extras["bundle3p"] is b
    assert "bundle3p" not in recs[1].extras
    assert recs[0].verdict == Verdict("great", "bundle", 100)
    assert recs[1].hist.tier == "unknown"


def test_request_recovers_after_429_and_exceptions_are_safe(api, monkeypatch):
    calls, waits = [], []

    def get(*args, **kwargs):
        response = requests.Response()
        response.status_code = 429 if not calls else 200
        response.headers["Retry-After"] = "3"
        response._content = b"[]"
        calls.append(1)
        return response

    monkeypatch.setattr(net.SESSION, "get", get)
    monkeypatch.setattr(net.time, "sleep", waits.append)
    monkeypatch.setattr(net, "_hold", {})
    assert itad._request("https://example.com") == []
    assert len(calls) == 2 and waits == [3]

    def broken(*args, **kwargs):
        raise requests.ConnectionError("offline")

    monkeypatch.setattr(itad, "request_json", broken)
    assert itad.history([883710])[883710] == History()
    assert itad.bundles([883710]) == {}


def sale_runs(*runs, regular=1000):
    """runs: (days_ago_start, length_days, cut) → an ITAD log, oldest first."""
    rows = [change(900, 0, regular)]
    for ago, length, cut in sorted(runs, reverse=True):
        rows += [change(ago, cut, regular), change(ago - length, 0, regular)]
    return rows


def test_frequency_counts_sales_at_this_price_not_any_sale():
    # −50% nineteen times, −80% once: today's −80% is a price seen once in two years, not "every 43 days"
    log = sale_runs(*[(30 + 35 * k, 7, 50) for k in range(19)], (400, 7, 80))
    h = parse_history(log, TODAY)
    assert h.tier == "frequent"                                   # the old rule called this a returning record
    assert h.times_at(h.now_cents(80)) == 1
    assert verdict(80, h, today=TODAY) == Verdict("hot", "rare_low", 400)
    # −50% again: its usual sale price. −80% was 60% cheaper once, but a one-off low is no reason to wait
    assert verdict(50, h, today=TODAY) == Verdict("ok", "usual", 60)
    assert verdict(30, h, today=TODAY) == Verdict("meh", "usual_cheaper", 29)   # $7 vs the usual $5


def test_price_that_returns_is_ok_with_its_own_rhythm():
    log = sale_runs(*[(20 + 60 * k, 10, 75) for k in range(8)], (50, 5, 40))
    h = parse_history(log, TODAY)
    assert h.times_at(h.now_cents(75)) == 8
    assert verdict(75, h, today=TODAY) == Verdict("ok", "returns", 60)


def test_first_time_this_low_in_two_years_and_old_records_do_not_count():
    # sold for $0.50 six years ago (storeLow); in two years the best was −75% ($2.50), once
    log = sale_runs((300, 10, 75), (100, 10, 50))
    h = parse_history(log, TODAY, store_low_cut=95, store_low_cents=50)
    # its sales this year: $2.50 and $5 → usual $3.75
    assert verdict(75, h, today=TODAY) == Verdict("great", "rare_low", 300)       # $2.50, last seen 300 days ago
    assert verdict(80, h, today=TODAY) == Verdict("great", "low_2y", 80)          # beats every price in two years
    assert verdict(72, h, today=TODAY) == Verdict("ok", "below_usual", 25)      # $2.80: under the usual $3.75
    assert verdict(65, h, today=TODAY) == Verdict("ok", "usual", 29)            # $3.50: about the usual price
    assert verdict(50, h, today=TODAY) == Verdict("meh", "usual_cheaper", 25)   # $5 vs the usual $3.75
    assert verdict(20, h, today=TODAY) == Verdict("nope", "usual_cheaper", 53)  # $8 vs the usual $3.75


def test_a_new_low_one_step_under_the_usual_price_is_no_rush():
    # on sale every 2 months at $5; today $4: a new low, but a step down that is often beaten
    h = parse_history(sale_runs(*[(20 + 60 * k, 10, 50) for k in range(8)]), TODAY)
    assert h.usual_cents(TODAY) == 500
    assert verdict(60, h, today=TODAY) == Verdict("great", "step", 20)
    assert verdict(70, h, today=TODAY).kind == "hot"                           # $3 = 60% of usual: a real drop


def test_a_record_that_never_came_back_is_the_record():
    h = parse_history(sale_runs((300, 10, 50), (100, 10, 50)), TODAY, store_low_cut=90, store_low_cents=100)
    assert verdict(90, h, today=TODAY) == Verdict("hot", "deep_low", 80)


def test_exceptional_prices_can_reach_beyond_taste():
    from steamsift.recommender import by_players
    item = Item(1, "Game", cut=85, review_pct=72, review_count=1000)
    h = parse_history(sale_runs((300, 7, 80), (40, 7, 80)), TODAY)
    deep = verdict(85, h, today=TODAY)
    assert deep == Verdict("hot", "deep_low", 25)
    assert by_players(deep, item, taste=10) == deep
    assert by_players(deep, replace(item, review_pct=69), taste=10).kind == "ok"
    assert by_players(deep, replace(item, review_count=999), taste=10).kind == "great"
    assert verdict(84, h, today=TODAY).kind == "great"
    almost = replace(h, runs=[(day, 199) for day, _ in h.runs])
    assert verdict(85, almost, today=TODAY).kind == "great"  # 199 to 150 rounds up to 25%
    assert verdict(85, replace(h, covered_days=90), today=TODAY).kind == "great"
    assert verdict(85, replace(h, low_cents=100), today=TODAY).kind != "hot"


def test_rare_return_counts_similar_prices_only():
    from steamsift.recommender import by_players
    item = Item(1, "Game", cut=90, review_pct=89, review_count=5000)
    sales = [(180, 7, 90), (90, 7, 50), (25, 7, 50)]
    h = parse_history(sale_runs(*sales), TODAY)
    rare = verdict(90, h, today=TODAY)
    assert rare == Verdict("hot", "rare_low", 180)
    assert by_players(rare, item, taste=10) == rare
    for runs in [[(179, 7, 90)], [*sales, (320, 7, 89)]]:
        repeated = parse_history(sale_runs(*runs), TODAY)
        assert verdict(90, repeated, today=TODAY).kind != "hot"


def test_local_repeat_overrides_deep_low():
    h = parse_history(sale_runs((100, 7, 80)), TODAY)
    item = Item(1, "Game", cut=90, review_pct=81, review_count=5000)
    row = Rec(item, 0, 0, 0, "", False, hist=h)
    row.rescore()
    assert row.verdict.kind == "hot"
    row.extras["regional"] = "regional_repeat"
    row.rescore()
    assert row.verdict == Verdict("ok", "regional_repeat")


def test_sparse_local_observations_limit_urgency(monkeypatch):
    from helpers import item, make_ctx, offline_digest, racing_fan
    from steamsift import engine
    offline_digest(monkeypatch)
    ctx = make_ctx(*racing_fan())
    row = ctx.rec(item(30, "Deep", cut=90, price=100), True)
    history = parse_history(sale_runs((100, 7, 80)), TODAY)
    monkeypatch.setattr(itad, "history", lambda *args, **kwargs: {30: history})
    for days, price, kind in [(40, 100, "great"), (10, 100, "hot"), (40, 150, "hot"), (181, 100, "hot")]:
        day = (dt.date.today() - dt.timedelta(days=days)).isoformat()
        monkeypatch.setattr(engine, "price_history", lambda *_: [(day, price, 1000, 90)])
        engine.enrich([row], ctx)
        assert row.verdict.kind == kind


def test_a_price_that_creeps_down_every_month_is_no_rush():
    # GTFO, 2026-10: every sale a few percent below the last; today's record is 3.6% under last month's
    log = sale_runs((90, 7, 70), (60, 7, 71), (30, 7, 72))
    h = parse_history(log, TODAY)
    assert verdict(73, h, today=TODAY) == Verdict("ok", "returns", 30)
    assert verdict(85, h, today=TODAY).kind == "hot"                    # $1.50 vs $2.80: a different price


def test_hot_needs_a_real_cut_and_a_game_players_rate():
    from steamsift.recommender import by_players
    from steamsift.steam import Item
    h = parse_history(sale_runs((300, 10, 50), (100, 10, 50)), TODAY)
    assert verdict(30, History(30, sales_2y=3, gap_days=200, covered_days=730), today=TODAY) \
        == Verdict("ok", "atl_unknown", 30)                                   # a record at −30%: no rush
    hot = verdict(80, h, today=TODAY)
    assert hot.kind == "hot"
    game = lambda pct, n: Item(1, "Game", review_pct=pct, review_count=n)
    assert by_players(hot, game(91, 5000)) == hot                               # rated and played
    assert by_players(hot, game(97, 400)) == hot                                # a small gem
    assert by_players(hot, game(91, 150)) == Verdict("great", "niche", 150)     # few have played it
    assert by_players(hot, game(75, 9000)) == Verdict("great", "liked_less", 75)
    assert by_players(hot, game(60, 9000)) == Verdict("ok", "mixed", 60)        # mixed: OK however cheap
    assert by_players(Verdict("great", "returns", 30), game(55, 900)) == Verdict("ok", "mixed", 55)
    assert by_players(hot, game(60, 9000), wish=True) == hot                    # your wishlist: your call
    assert by_players(hot, game(None, 0)).kind == "great"
    assert by_players(hot, game(95, 5000), taste=50).kind == "great"


# ----------------------------------------------------------------------------- the whole sale, the call budget

def feed_row(gid, cut, price, regular, low=None, kind="game", started="2026-10-20T10:00:00+01:00"):
    return {"id": gid, "type": kind, "deal": {
        "cut": cut, "price": {"amountInt": price}, "regular": {"amountInt": regular},
        "storeLow": {"amountInt": low} if low else None, "timestamp": started}}


def test_feed_lists_discounted_games_with_their_steam_low_and_sale_start(api, monkeypatch):
    calls = []

    def request(url, params=None, payload=None, **kwargs):
        calls.append(url.rsplit("/", 2)[-2])
        if "deals/v2" in url:
            if params["offset"]:
                return {"list": []}
            return {"list": [feed_row("g1", 75, 500, 2000, 400), feed_row("g2", 50, 1000, 2000, kind="dlc"),
                             feed_row("g3", 20, 800, 1000, 800), {"id": "broken"}]}
        assert "lookup/shop" in url and payload == ["g1", "g3"]
        return {"g1": ["sub/9", "app/11", "app/12"], "g3": []}

    monkeypatch.setattr(itad, "request_json", request)
    deals = itad.feed()
    assert set(deals) == {11, 12}       # DLC is not a game; no Steam app: out; ITAD files several apps as one game
    d = deals[11]
    assert (d.gid, d.rank, d.cut, d.price, d.regular, d.store_low) == ("g1", 1, 75, 500, 2000, 400)
    assert d.started == itad._timestamp("2026-10-20T10:00:00+01:00").timestamp()
    assert itad._id_cache.get(11) == "g1"                       # the way back is known too: no second lookup
    before = len(calls)
    assert set(itad.feed()) == {11, 12} and len(calls) == before    # kept: no more calls


def test_feed_gives_steam_lows_without_a_prices_call(api, monkeypatch):
    asked = []

    def request(url, params=None, payload=None, **kwargs):
        asked.append(url)
        return [change(900, 0), change(50, 60), change(40, 0)]

    monkeypatch.setattr(itad, "request_json", request)
    deal = itad.Deal(883710, fixture("itad_ids.json")["883710"], 1, 60, 400, 1000, 300, time.time() - 3600)
    itad._prices_cache.set(883710, {"best": 50, "low": 800, "regular": 1600})
    h = itad.history([883710], deep=[], cuts={883710: 60}, deals={883710: deal})[883710]
    assert (h.low_cents, h.regular_cents, h.best_cut) == (300, 1000, 70)
    assert all("prices/v3" not in url for url in asked) and len(asked) == 1     # only the price log


def test_a_log_fetched_after_the_sale_began_is_complete(api, monkeypatch):
    asked = []
    monkeypatch.setattr(itad, "request_json", lambda url, **kw: asked.append(url) or [change(900, 0), change(50, 60)])
    gid = fixture("itad_ids.json")["883710"]
    now = time.time()

    def run(started, fetched):
        itad._hist_cache._data = {}
        itad._prices_cache._data = {}
        itad._log_cache.set(883710, {"log": [change(900, 0), change(50, 60), change(40, 0)], "fetched": fetched})
        asked.clear()
        deal = itad.Deal(883710, gid, 1, 60, 400, 1000, 300, started)
        itad.history([883710], deep=[883710], cuts={883710: 60}, deals={883710: deal})
        return len(asked)

    assert run(started=now - 20 * 86400, fetched=now - 10 * 86400) == 0     # ten days old, but nothing is missing
    assert run(started=now - 86400, fetched=now - 2 * 86400) == 0           # no sale fits into the day between
    # fetched before this sale began: the deals list says when it began and at what price, so nothing is asked
    assert run(started=now - 86400, fetched=now - 10 * 86400) == 0
    h = itad._from_cached(itad._hist_cache.get(883710))
    assert h.points[-1][1] == 60 and h.low_2y_cents == 400 and len(h.runs) == 1     # the old sale, then this one
    assert 883710 not in itad.unfinished


def test_a_carried_log_closes_the_sale_it_ended_on():
    now = time.time()
    def ago(days, cut):
        stamp = dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)
        return {"timestamp": stamp.isoformat(), "shop": {"id": 61}, "deal": {"cut": cut, "regular": {"amountInt": 1000}}}
    deal = itad.Deal(1, "g", 1, 75, 250, 1000, 250, now - 86400)
    on_sale = [ago(400, 0), ago(60, 50)]                               # fetched while the last sale ran
    rows = itad._carried(on_sale, deal)
    assert [r["deal"]["cut"] for r in rows] == [0, 50, 0, 75]                # that sale ended, then this one began
    h = itad.parse_history(rows, dt.date.today())
    assert h.sales_2y == 1 and h.low_2y_cents == 250 and h.points[-1][1] == 75
    short = itad._carried([ago(400, 0), ago(5, 50)], deal)             # five days ago: the same sale, deeper
    assert [r["deal"]["cut"] for r in short] == [0, 50, 75]
    assert itad._carried([ago(400, 0), ago(0, 75)], deal) is None      # the log already has today's price
    assert itad._carried(on_sale, None) is None
    assert itad._carried([ago(900, 75)], deal) is None


def test_call_budget_stops_before_the_rate_limit_and_keeps_old_logs(api, monkeypatch):
    calls = []
    monkeypatch.setattr(itad, "request_json", lambda url, **kw: calls.append(url) or [change(900, 0), change(50, 60)])
    itad._limit_cache.set("calls", {"calls": 3, "known": True})
    for n in range(5):
        itad._request(f"https://example.com/{n}")
    assert len(calls) == 3 and itad.budget_left() == 0
    # out of calls: an old log still gives a history, and the game is remembered as unfinished
    itad._prices_cache.set(883710, {"best": 60, "low": 400, "regular": 1000})
    itad._log_cache.set(883710, {"log": [change(900, 0), change(50, 60), change(40, 0)], "fetched": 0})
    h = itad.history([883710], deep=[883710], cuts={883710: 60}, deals={})[883710]      # not in the deals list
    assert h.covered_days >= 900 and len(calls) == 3
    assert itad.unfinished == {883710} and itad._hist_cache.get(883710) is None


def test_call_budget_grows_while_itad_answers_and_remembers_the_first_429(api, monkeypatch):
    answers = []
    monkeypatch.setattr(itad, "request_json", lambda url, **kw: answers.append(url) or [])
    monkeypatch.setattr(itad, "BUDGET", 4)
    monkeypatch.setattr(itad, "BUDGET_MAX", 16)
    for n in range(40):
        itad._request(f"https://example.com/{n}")
    assert len(answers) == 16 and itad._limit() == (16, False)       # 4 -> 8 -> 16, then the ceiling

    # the key's real limit shows as a 429: that many calls, less a margin, is the budget from now on
    itad._calls.clear()
    itad._limit_cache._data = {}
    monkeypatch.setattr(itad, "BUDGET", 100)
    monkeypatch.setattr(itad, "BUDGET_MAX", 900)
    held = []

    def limited(url, **kw):
        if len(itad._calls) > 120:
            held.append(1)
            net._hold["example.com"] = time.time() + 200
            return None
        return []

    monkeypatch.setattr(itad, "request_json", limited)
    for n in range(300):
        itad._request(f"https://example.com/{n}")
    assert held == [1] and itad._limit() == (111, True)
    net._hold.clear()
    itad._calls.clear()
    for n in range(300):
        itad._request(f"https://example.com/{n}")
    assert held == [1]                                              # never hit again


def test_next_sale_follows_the_rhythm_the_cooldown_and_steam_wide_sales():
    today = dt.date(2026, 11, 9)
    day = lambda n: today + dt.timedelta(days=n)                            # noqa: E731
    off = History(50, gap_days=45, since_last_days=26, runs=[[day(-40).isoformat(), 500]],
                  points=[(day(-40).isoformat(), 50), (day(-26).isoformat(), 0)])
    assert off.next_sale(today) == (day(5), "")                             # its own rhythm: 45 days after the last start
    assert off.next_sale(today, sales=[(day(3), "Steam Autumn Sale"), (day(40), "Steam Winter Sale")]) == \
        (day(3), "Steam Autumn Sale")                                       # a Steam-wide sale that comes first
    assert off.next_sale(today, sales=[(day(30), "Steam Winter Sale")]) == (day(5), "")
    late = History(50, gap_days=30, since_last_days=45, runs=[[day(-60).isoformat(), 500]],
                   points=[(day(-60).isoformat(), 50), (day(-45).isoformat(), 0)])
    assert late.next_sale(today) == (today, "")                             # overdue: any day now
    on = History(50, gap_days=20, points=[(day(-60).isoformat(), 0), (day(-5).isoformat(), 50)])
    assert on.next_sale(today, ends=day(9)) == (day(37), "")                # never within 28 days of this sale's end
    assert History(50).next_sale(today) == (None, "")                       # no log, no calendar: no date


def test_heat_orders_deals_inside_one_verdict():
    from steamsift.recommender import heat
    day = dt.date.today()
    ago = lambda n: (day - dt.timedelta(days=n)).isoformat()                       # noqa: E731
    base = dict(covered_days=900, regular_cents=4000, sales_2y=8, gap_days=45)
    # the same −75% today ($10): a price that is here every six weeks, and one never seen (its sales stop at $20)
    usual = History(75, low_2y_cents=1000, runs=[[ago(n), 1000] for n in (400, 310, 220, 130, 45)], **base)
    rare = History(75, low_2y_cents=1000, runs=[[ago(n), 2000] for n in (400, 310, 220, 130, 45)], **base)
    above = History(75, low_2y_cents=500, runs=[[ago(n), 500] for n in (400, 310, 220, 130, 45)], **base)
    assert heat(75, rare, day) > 0.1 > heat(75, usual, day) > heat(75, above, day)
    assert heat(75, History(75), day) == 0.0 and heat(0, rare, day) == 0.0         # no year of prices: no opinion


def test_old_logs_are_refreshed_in_quiet_moments(api, monkeypatch):
    asked = []
    monkeypatch.setattr(itad, "request_json", lambda url, **kw: asked.append(url) or [])
    now = dt.datetime.now(dt.timezone.utc)

    def log(sale_days_ago):
        return {"fetched": 0, "log": [
            {"timestamp": (now - dt.timedelta(days=sale_days_ago + 14)).isoformat(), "shop": {"id": 61},
             "deal": {"cut": 50, "regular": {"amountInt": 1000}}},
            {"timestamp": (now - dt.timedelta(days=sale_days_ago)).isoformat(), "shop": {"id": 61},
             "deal": {"cut": 0, "regular": {"amountInt": 1000}}}]}
    itad._id_cache.set(1, "gid-1"), itad._id_cache.set(2, "gid-2"), itad._id_cache.set(3, "gid-3")
    itad._log_cache.set(1, log(40))         # a month old, on sale lately: refresh
    itad._log_cache.set(2, log(40))         # fresh: leave
    itad._log_cache.set(3, log(300))        # no sale for most of a year: let it run out
    aged = time.time() - 30 * 86400
    for key in ("1", "3"):
        itad._log_cache._data[key] = (aged, itad._log_cache._data[key][1])
    assert itad.keep_warm() == 1
    assert len(asked) == 1 and itad._log_cache._data["1"][0] > aged       # one call, and the log is fresh again
    assert itad._log_cache._data["3"][0] == aged

def test_sparse_and_recent_sales():
    h = parse_history(sale_runs((250, 7, 75)), TODAY)
    assert verdict(75, h, today=TODAY).kind == "hot"
    h = parse_history(sale_runs((50, 7, 75)), TODAY)
    assert verdict(75, h, today=TODAY).kind == "ok"


def test_regional_repeat_requires_a_break():
    from steamsift.engine import regional_evidence
    rows = [("2026-12-01", 599, 3999, 85), ("2026-12-16", 3999, 3999, 0)]
    assert regional_evidence(rows, 599, dt.date(2026, 12, 17)) == "regional_repeat"
    assert not regional_evidence(rows[:1], 599, dt.date(2026, 12, 17))
    assert not regional_evidence(rows, 399, dt.date(2026, 12, 17))
    assert regional_evidence(rows + [("2026-12-17", 599, 3999, 85)], 599, dt.date(2027, 1, 20)) == "regional_repeat"
