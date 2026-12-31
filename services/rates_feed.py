"""Live commodity rates feed with safe seasonal baseline fallback."""
import os
import json
from datetime import datetime, timezone

BASELINE_RATES = {
    "cement_opc_50kg": 400,
    "tmt_steel_fe500d_per_kg": 69,
    "river_sand_per_cft": 78,
    "aggregate_20mm_per_cft": 85,
    "red_bricks_per_unit": 9.5,
    "aac_block_per_unit": 62,
    "labour_per_sqft": 750,
}

def get_live_commodity_rates() -> dict:
    """Returns live API feed if configured via COMMODITY_API_URL, else calibrated baseline."""
    url = os.getenv("COMMODITY_API_URL", "").strip()
    source = "calibrated_baseline"
    rates = dict(BASELINE_RATES)
    if url:
        try:
            import urllib.request
            with urllib.request.urlopen(url, timeout=4) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if isinstance(data, dict):
                    for k in BASELINE_RATES:
                        if k in data:
                            rates[k] = float(data[k])
                    source = "live_feed"
        except Exception:
            source = "calibrated_baseline_fallback"
    return {
        "source": source,
        "updated_at": datetime.now(timezone.utc).isoformat(),
        "currency": "INR",
        "rates": rates,
    }
