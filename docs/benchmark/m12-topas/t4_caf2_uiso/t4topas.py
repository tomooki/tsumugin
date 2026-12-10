import sys
from dataclasses import replace
from pathlib import Path
from tsumugin.autorietveld import Geometry, HistogramSpec, PhaseSpec, Radiation
from tsumugin.topas import engine as eng

d = Path("docs/benchmark/testdata/m7/tofcw")
v = sys.argv[1]
H = [
    HistogramSpec(
        data_path=str(d / "11BM_NAC.fxye"),
        instrument_path=str(d / "11bm_gsas.prm"),
        radiation=Radiation.XRAY_SYNCHROTRON,
        geometry=Geometry.DEBYE_SCHERRER,
        data_format="FXYE",
        two_theta_limits=(2.5, 32.0),
        temperature=298.0,
    ),
    HistogramSpec(
        data_path=str(d / "PG3_22048.gsa"),
        instrument_path=str(d / "POWGEN_1066.instprm"),
        radiation=Radiation.NEUTRON_TOF,
        geometry=Geometry.DEBYE_SCHERRER,
        data_format="FXYE",
        two_theta_limits=(11750.0, 103794.0),
        temperature=298.0,
    ),
    HistogramSpec(
        data_path=str(d / "PG3_22049.gsa"),
        instrument_path=str(d / "POWGEN_2665.instprm"),
        radiation=Radiation.NEUTRON_TOF,
        geometry=Geometry.DEBYE_SCHERRER,
        data_format="FXYE",
        temperature=298.0,
    ),
]
P = [
    PhaseSpec(structure_path=str(d / "NAC.cif"), phase_name="NAC"),
    PhaseSpec(structure_path=str(d / "CaF2.cif"), phase_name="CaF2"),
]
if v == "no_11bm":
    H = H[1:]
elif v == "only_11bm":
    H = H[:1]
elif v == "caf2_frozen":
    P[1] = replace(P[1], free_uiso_labels=())
r = eng.run_topas_rietveld(H, P, max_cyc=10)
print(
    "TOPAS",
    v,
    "Rwp=%.2f" % r.final_rwp,
    [round(x, 2) for x in r.histogram_rwp],
    {k: round(x, 4) for k, x in r.atom_uiso.get("CaF2", {}).items()},
    "frac=%s" % {k: round(x, 4) for k, x in r.phase_fractions.items()},
    "valid=%s" % r.validity.passed,
    "rev=%s" % [s.label.split()[0] for s in r.stage_results if s.reverted],
    flush=True,
)
