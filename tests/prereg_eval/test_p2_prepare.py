"""P2 の事例の準備: 公開パターンの 2 列化 (ヘッダを丸ごと除く — P0 §3.2.1-5)。合成の文字列だけ。"""

from __future__ import annotations

import importlib.util
from pathlib import Path

import numpy as np
import pytest

_SCRIPT = Path(__file__).resolve().parents[2] / "docs" / "benchmark" / "fit-then-judge-p2" / "prepare_p2.py"


@pytest.fixture(scope="module")
def m():
    spec = importlib.util.spec_from_file_location("_p2_prepare", _SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_header_is_dropped_and_rows_are_sorted_with_sqrt_esd(m):
    text = "##NAMES=x\n##CELL PARAMETERS=1 2 3 90 90 90\n  20.02, 9\n20.00, 4\n\n##END=\n"
    a = m.raw_to_xye(text)
    assert a.shape == (2, 3)
    assert list(a[:, 0]) == [20.00, 20.02] and list(a[:, 1]) == [4.0, 9.0]
    assert np.allclose(a[:, 2], [2.0, 3.0])


def test_zero_intensity_gets_a_unit_esd_and_no_rows_is_an_error(m):
    a = m.raw_to_xye("10.0 0\n10.1 1\n")
    assert list(a[:, 2]) == [1.0, 1.0]
    with pytest.raises(ValueError):
        m.raw_to_xye("##only header\n")


def test_quasi_targets_are_fixed_for_all_five_cases(m):
    assert set(m.QUASI_TARGET) == {"T1", "T3-xray", "T4-11BM", "CaTeO3-030", "CaTeO3-180"}
