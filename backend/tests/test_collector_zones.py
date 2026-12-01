"""
Collector routing (app/collectors/zones.py): which collector polls which array.

    cd backend && python tests/test_collector_zones.py
"""

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

from app.core.config import get_settings  # noqa: E402
from app.collectors import zones  # noqa: E402
from app.schemas.array import ArrayConfig  # noqa: E402

HOME = ArrayConfig(name="09rw", vendor="hpe")                                  # no zone = home
AZ = ArrayConfig(name="32w9", vendor="hpe", collector_zone="azure")
AZ_CASE = ArrayConfig(name="cbs", vendor="pure", collector_zone=" Azure ")
AWS = ArrayConfig(name="x", vendor="pure", collector_zone="aws")


def as_collector(zone, home=None):
    os.environ["COLLECTOR_ZONE"] = zone
    if home is None:
        os.environ.pop("COLLECTOR_HOME_ZONE", None)
    else:
        os.environ["COLLECTOR_HOME_ZONE"] = home
    get_settings.cache_clear()


def polled(*arrays):
    return [a.name for a in arrays if zones.in_my_zone(a)]


def test_unset_zone_polls_everything_and_runs_fleet_jobs():
    as_collector("")
    assert polled(HOME, AZ, AZ_CASE, AWS) == ["09rw", "32w9", "cbs", "x"]
    assert zones.runs_fleet_jobs()


def test_aws_home_collector():
    as_collector("aws")
    assert polled(HOME, AZ, AZ_CASE, AWS) == ["09rw", "x"]
    assert zones.runs_fleet_jobs()


def test_azure_satellite():
    as_collector("azure")
    assert polled(HOME, AZ, AZ_CASE, AWS) == ["32w9", "cbs"]
    assert not zones.runs_fleet_jobs()


def test_every_array_has_exactly_one_collector():
    arrays = [HOME, AZ, AZ_CASE, AWS]
    owners = {}
    for z in ("aws", "azure"):
        as_collector(z)
        for a in arrays:
            if zones.in_my_zone(a):
                owners.setdefault(a.name, []).append(z)
    assert all(len(v) == 1 for v in owners.values()) and len(owners) == len(arrays)


def test_custom_home_zone():
    as_collector("azure", home="azure")
    assert polled(HOME, AZ, AWS) == ["09rw", "32w9"] and zones.runs_fleet_jobs()


if __name__ == "__main__":
    n = 0
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
            n += 1
    as_collector("")
    print(f"{n} collector-zone tests passed")
