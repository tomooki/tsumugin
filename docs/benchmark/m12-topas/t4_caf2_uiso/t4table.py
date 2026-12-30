import json
import sys
from pathlib import Path

from GSASII import GSASIIscriptable as G2sc

out = Path(sys.argv[1])
for js in sorted(out.glob("*.json")):
    d = json.loads(js.read_text())
    wr = []
    try:
        gpx = G2sc.G2Project(gpxfile=d["gpx"])
        wr = ["%s=%.2f" % (h.name.split()[1][:9], h.get_wR()) for h in gpx.histograms()]
        absv = ["%.4g" % h.data["Sample Parameters"]["Absorption"][0] for h in gpx.histograms()]
    except Exception as e:  # noqa
        absv = [repr(e)]
    u = d["atom_uiso"].get("CaF2", {})
    rev = [s["label"].split()[0] for s in d["stages"] if s["reverted"]]
    print(
        "RESULT %-17s Rwp=%6.2f CA1=%+.4f F2=%+.4f fr=%.4f valid=%s %s abs=%s rev=%s"
        % (
            d["variant"],
            d["final_rwp"],
            u.get("CA1", float("nan")),
            u.get("F2", float("nan")),
            d["phase_fractions"].get("CaF2", float("nan")),
            d["validity_passed"],
            wr,
            absv,
            rev,
        )
    )
