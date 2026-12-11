"""
End-of-life capacity rule: arrays being phased out count only what they hold.

An array that is being retired can't take new data, so its free space is not
capacity we can use. Such an array contributes its **used** capacity to every
fleet capacity total (usable, effective usable, free, utilisation, trend,
forecast, Excel export) and nothing more: counted usable = used, no reserve is
taken off it, free = 0. Its own per-array figures (array detail, per-array
alerts) are unchanged.

An array is end-of-life ("EOL") when either:
  * eosl   it is on-prem and its EOSL date (managed_arrays.eosl_date, synced from
           DimStorageFinance) has passed, or
  * phase_out  someone switched on "Phasing out" for it in Settings -> Arrays
           (managed_arrays.phase_out), for arrays with no or a later EOSL date.

The flag per array lives on services/fleet_scope.ArrayState.eol, so every
endpoint reads one answer. Pure functions here, no database.
"""

from datetime import date, datetime
from typing import Optional, Tuple

EOSL = "eosl"
PHASE_OUT = "phase_out"
LABELS = {EOSL: "Past EOSL (on-prem)", PHASE_OUT: "Phasing out"}

# Cloud / on-prem classification by keyword over group_label, site and technology.
CSP_KEYWORDS = {
    "Azure": ("azure", "cbs azure", "msft", "microsoft"),
    "AWS":   ("aws", "amazon", "cbs aws", "ec2"),
    "GCP":   ("gcp", "google"),
    "OCI":   ("oci", "oracle cloud"),
}
ONPREM_KEYWORDS = ("on-prem", "onprem", "on prem", "datacenter", "data center", "dc", "colo")


def classify_cloud(group: Optional[str], site: Optional[str], technology: Optional[str]) -> Tuple[str, str]:
    """
    Returns (cloud_type, csp) where:
      cloud_type in {"Cloud", "On-Prem", "Unknown"}
      csp        in {"Azure", "AWS", "GCP", "OCI", "On-Prem", "Unknown", "Hybrid"}
    """
    blob = " ".join(str(x or "").lower() for x in (group, site, technology))
    for csp, kws in CSP_KEYWORDS.items():
        if any(k in blob for k in kws):
            return "Cloud", csp
    if any(k in blob for k in ONPREM_KEYWORDS):
        return "On-Prem", "On-Prem"
    # 'technology' column sometimes literally says Cloud / On-Prem / Hybrid
    if "cloud" in blob:
        return "Cloud", "Unknown"
    if "hybrid" in blob:
        return "Cloud", "Hybrid"
    return "Unknown", "Unknown"


def _as_date(v) -> Optional[date]:
    if v is None or v == "":
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def eol_reason(group, site, technology, eosl_date, phase_out, today: Optional[date] = None) -> Optional[str]:
    """PHASE_OUT, EOSL or None (not end-of-life)."""
    if phase_out:
        return PHASE_OUT
    d = _as_date(eosl_date)
    if d and d <= (today or date.today()) and classify_cloud(group, site, technology)[0] == "On-Prem":
        return EOSL
    return None


def counted_usable(total: Optional[float], used: Optional[float], eol: Optional[str]) -> float:
    """Usable capacity an array adds to fleet totals: its used capacity when EOL."""
    return float(used or 0.0) if eol else float(total or 0.0)
