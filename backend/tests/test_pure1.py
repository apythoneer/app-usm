"""
Pure1 licensing (app/services/pure1.py) and its lifecycle items
(app/api/v1/lifecycle._pure1_items). No network and no database: the Pure1
responses are small hand-written copies of the real shapes, and read_all is stubbed.

    cd backend && python tests/test_pure1.py
"""

import collector_stubs  # noqa: F401  (sys.path, LOG_DIR, pyodbc stand-in)
from collector_stubs import run_tests

from datetime import date, datetime, timezone

from app.services import pure1

TIB = 1024 ** 4


def ms(y, m, d):
    return int(datetime(y, m, d, 12, tzinfo=timezone.utc).timestamp() * 1000)


SUBS = [
    {"id": "s1", "name": "00142660", "service": "Evergreen//One", "status": "under contract",
     "start_date": ms(2025, 1, 30), "expiration_date": ms(2028, 1, 29), "subscription_term": 36},
    {"id": None, "name": "00173880", "service": "Evergreen//Forever", "status": "under contract",
     "start_date": ms(2022, 4, 15), "expiration_date": ms(2026, 12, 28), "subscription_term": 56},
]
LICS = [
    {"id": "l1", "name": "AWS", "service_tier": "//Block - Performance",
     "start_date": ms(2026, 2, 7), "expiration_date": ms(2027, 2, 6),
     "reservation": {"data": 400 * TIB, "unit": "B"}, "usage": {"data": 1180 * TIB, "unit": "B"},
     "average_on_demand": {"data": 660 * TIB}, "pre_ratio": {"data": 7.1, "unit": ""},
     "subscription": {"name": "00179285"},
     "resources": [{"name": "cbs-a", "resource_type": "arrays"}, {"name": "x", "resource_type": "other"}]},
]
ASSETS = [
    {"name": "CBS-A", "array": {"model": "CBS-V50AR1", "version": "6.12",
                                "space": {"capacity": {"data": 100.0}, "total_used": {"data": 40.0}}},
     "license": {"name": "AWS"}, "subscription": {"name": "00179285"},
     "activation_date": ms(2026, 2, 7), "end_of_life_date": None},
]
CONTRACTS = [
    {"resource": {"name": "cbs-a"}, "start_date": ms(2026, 2, 7), "end_date": ms(2027, 2, 6)},
    {"resource": {"name": "cbs-a"}, "start_date": ms(2025, 2, 7), "end_date": ms(2026, 2, 6)},  # older one
    {"resource": {"name": "xl-1"}, "start_date": ms(2022, 4, 15), "end_date": ms(2026, 2, 5)},  # no asset
]


def test_pem_from_one_line():
    body = "MII" + "A" * 200
    pem = pure1.pem_from_one_line(body[:100] + "\n " + body[100:])
    lines = pem.strip().splitlines()
    assert lines[0] == "-----BEGIN PRIVATE KEY-----" and lines[-1] == "-----END PRIVATE KEY-----"
    assert "".join(lines[1:-1]) == body and all(len(x) <= 64 for x in lines[1:-1])
    for bad in ("", "-----BEGIN PRIVATE KEY-----\nMII..."):
        try:
            pure1.pem_from_one_line(bad)
            raise AssertionError("should have refused " + repr(bad[:20]))
        except ValueError:
            pass


def test_ms_date_and_metric_value():
    assert pure1.ms_date(ms(2028, 1, 29)) == date(2028, 1, 29)
    assert pure1.ms_date(None) is None and pure1.ms_date("x") is None
    assert pure1.metric_value({"data": 5, "unit": "B"}) == 5.0
    assert pure1.metric_value(None) is None and pure1.metric_value({"data": None}) is None


def test_subscription_and_license_rows():
    subs = pure1.subscription_rows(SUBS)
    assert subs[1]["id"] == "00173880"            # no id: falls back to the name
    assert subs[0]["expiration_date"] == date(2028, 1, 29) and subs[0]["term_months"] == 36
    lic = pure1.license_rows(LICS)[0]
    assert lic["reserved_bytes"] == 400 * TIB and lic["effective_used_bytes"] == 1180 * TIB
    assert lic["subscription_name"] == "00179285" and lic["array_count"] == 1
    assert lic["data_reduction"] == 7.1 and lic["expiration_date"] == date(2027, 2, 6)


def test_asset_rows_join_support_and_orbits_names():
    rows = {r["name"]: r for r in pure1.asset_rows(ASSETS, CONTRACTS, ["cbs-a", "xl-1", "other"])}
    a = rows["CBS-A"]
    assert a["array_name"] == "cbs-a"                                   # case-insensitive match
    assert a["support_end"] == date(2027, 2, 6)                         # the longest contract wins
    assert a["capacity_bytes"] == 100.0 and a["license_name"] == "AWS"
    x = rows["xl-1"]                                                    # contract without an asset
    assert x["array_name"] == "xl-1" and x["subscription_name"] is None and x["support_end"] == date(2026, 2, 5)
    rows = pure1.asset_rows(ASSETS, [], [])
    assert rows[0]["array_name"] is None and rows[0]["support_end"] is None


def test_lifecycle_items_dedupe_and_horizon():
    from app.api.v1 import lifecycle
    subs = pure1.subscription_rows(SUBS + [{"id": "s3", "name": "00179285", "service": "Evergreen//One",
                                            "expiration_date": ms(2027, 2, 6)}])
    # cbs-b: a Cloud Block Store array on the active subscription whose only contract
    # predates it; the subscription covers it, so no expired support item.
    cbs_b = {"name": "cbs-b", "array": {"model": "CBS-V20MP2R2"}, "subscription": {"name": "00179285"}}
    contracts = CONTRACTS + [{"resource": {"name": "cbs-b"}, "start_date": ms(2023, 1, 1), "end_date": ms(2025, 2, 1)}]
    data = {"pure1_subscriptions": subs, "pure1_licenses": pure1.license_rows(LICS),
            "pure1_assets": pure1.asset_rows(ASSETS + [cbs_b], contracts, ["cbs-a", "cbs-b", "xl-1"])}
    saved = pure1.read_all
    pure1.read_all = lambda: data
    try:
        now = datetime(2026, 12, 15, tzinfo=timezone.utc)
        sources = {}
        items = lifecycle._pure1_items(now, {"cbs-a": "cbs-a", "xl-1": "xl-1"}, sources)
    finally:
        pure1.read_all = saved
    assert sources == {"pure1": "ok"}
    by_item = {(i["kind"], i["system"]): i for i in items}
    lic = by_item[("license", "Pure1 licence AWS (00179285)")]
    assert lic["days_left"] == 53 and lic["level"] == "warning"
    assert "400 TiB reserved, 1,180 TiB effective used (295%)" in lic["detail"]
    # 00179285 has a licence row, so no separate subscription item; 00142660 ends in 2028 (outside 90 days)
    assert not any(k == ("license", "Pure1 subscription 00179285") for k in by_item)
    assert not any("00142660" in s for _, s in by_item)
    forever = by_item[("license", "Pure1 subscription 00173880")]
    assert forever["level"] == "critical" and forever["days_left"] == 13
    # cbs-a's support ends with its subscription: not repeated; xl-1 (no subscription) is listed
    assert ("support", "cbs-a") not in by_item
    assert ("support", "cbs-b") not in by_item                          # covered by its subscription
    xl = by_item[("support", "xl-1")]
    assert xl["level"] == "expired" and xl["array_name"] == "xl-1"


def test_lifecycle_items_empty_before_first_run():
    from app.api.v1 import lifecycle
    saved = pure1.read_all
    pure1.read_all = lambda: {"pure1_subscriptions": [], "pure1_licenses": [], "pure1_assets": []}
    try:
        sources = {}
        assert lifecycle._pure1_items(datetime.now(timezone.utc), {}, sources) == [] and sources == {}
    finally:
        pure1.read_all = saved


def test_run_sync_off_by_default():
    assert pure1.settings.pure1_enabled is False
    assert pure1.run_sync() == {"enabled": False}


if __name__ == "__main__":
    run_tests(dict(globals()), "pure1")
