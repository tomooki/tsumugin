"""M8: AnalysisAction / ActionProposal / ResidualFeatures の素の型 JSON シリアライズ。

MCP が ③ (Claude Code) と Action を JSON でやり取りするための往復同型シリアライズ。Action は
``{"type": <クラス名>, ...フィールド}`` へ写像し、`action_from_dict` が型でディスパッチする。
PhaseSpec/tuple は素の型へ再帰的に落とす (json.dumps allow_nan=False 安全)。

信頼性: 🔵 architecture.md §6 (MCP 3 ツールの JSON 契約)。GSAS 非依存。
"""

from __future__ import annotations

import math
from dataclasses import fields
from typing import Mapping, Sequence

from tsumugin.autorietveld import PhaseSpec
from .action import (
    AddPhase,
    AdjustBackground,
    AnalysisAction,
    ReleaseParams,
    RemovePhase,
    RestrictUiso,
    ReviseStructure,
    SetAbsorption,
    SetLimits,
    SetMixedOccupancy,
    Stop,
)
from .diagnostics import ActionProposal, ResidualFeatures


def _jsonable(value: object) -> object:
    """tuple→list を再帰適用して JSON 安全な素の型へ落とす。"""
    if isinstance(value, (tuple, list)):
        return [_jsonable(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v) for k, v in value.items()}
    return value


def _labels(value: object, key: str) -> tuple[str, ...]:
    """文字列の列をタプルへ。**文字列そのものは拒む** — ``tuple("Cu")`` は ("C", "u") に化ける。"""
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{key} は文字列の配列である必要があります: {value!r}")
    return tuple(value)


def _flag(value: object, key: str) -> bool:
    """真偽値を読む。文字列は拒む (``bool("false")`` は True)。null は False。"""
    if value is None:
        return False
    if isinstance(value, (bool, int, float)) and value in (0, 1):
        return bool(value)
    raise ValueError(f"{key} は true / false である必要があります: {value!r}")


def _finite(value: object, key: str) -> float:
    number = float(value)  # type: ignore[arg-type]
    if not math.isfinite(number):
        raise ValueError(f"{key} は有限の数である必要があります: {value!r}")
    return number


def _refuse_unknown_keys(d: Mapping[str, object], cls: type) -> None:
    """綴り違いのキーを断る (``phase_name`` と書くと黙って全相に掛かる)。"""
    allowed = {"type", *(f.name for f in fields(cls))}
    unknown = sorted(str(k) for k in d if k not in allowed)
    if unknown:
        raise ValueError(f"{cls.__name__} に不明なキー {unknown} (使えるのは {sorted(allowed)})")


def action_to_dict(action: AnalysisAction) -> dict[str, object]:
    """AnalysisAction を ``{"type": クラス名, ...}`` の素の型 dict へ写像する。"""
    name = type(action).__name__
    if isinstance(action, AdjustBackground):
        return {"type": name, "n_coeffs": action.n_coeffs}
    if isinstance(action, ReleaseParams):
        return {"type": name, "label": action.label, "flags": _jsonable(action.flags)}
    if isinstance(action, Stop):
        return {"type": name, "reason": action.reason}
    if isinstance(action, SetLimits):
        return {"type": name, "hist_id": action.hist_id, "low": action.low, "high": action.high}
    if isinstance(action, AddPhase):
        return {
            "type": name,
            "spec": action.spec.to_dict() if action.spec is not None else None,
            "element_hint": list(action.element_hint),
        }
    if isinstance(action, RemovePhase):
        return {"type": name, "name": action.name}
    if isinstance(action, ReviseStructure):
        return {"type": name, "phase": action.phase, "edits": _jsonable(action.edits)}
    if isinstance(action, SetMixedOccupancy):
        return {"type": name, "phase": action.phase, "groups": _jsonable(action.groups)}
    if isinstance(action, RestrictUiso):
        return {"type": name, "labels": list(action.labels), "phase": action.phase}
    if isinstance(action, SetAbsorption):
        return {
            "type": name,
            "hist_id": action.hist_id,
            "value": _finite(action.value, "SetAbsorption.value"),
            "refine": action.refine,
        }
    raise ValueError(f"未知の Action 型: {name}")


def action_from_dict(d: Mapping[str, object]) -> AnalysisAction:
    """action_to_dict の逆写像。``type`` でディスパッチする。"""
    t = d.get("type")
    if t == "AdjustBackground":
        return AdjustBackground(int(d["n_coeffs"]))
    if t == "ReleaseParams":
        return ReleaseParams(str(d["label"]), dict(d["flags"]))  # type: ignore[arg-type]
    if t == "Stop":
        return Stop(str(d["reason"]))
    if t == "SetLimits":
        low = d.get("low")
        high = d.get("high")
        return SetLimits(
            int(d["hist_id"]),
            float(low) if low is not None else None,
            float(high) if high is not None else None,
        )
    if t == "AddPhase":
        spec = d.get("spec")
        return AddPhase(
            spec=PhaseSpec.from_dict(spec) if spec else None,
            element_hint=tuple(str(e) for e in (d.get("element_hint") or ())),
        )
    if t == "RemovePhase":
        return RemovePhase(str(d["name"]))
    if t == "ReviseStructure":
        return ReviseStructure(str(d["phase"]), dict(d["edits"]))  # type: ignore[arg-type]
    if t == "SetMixedOccupancy":
        groups = tuple(tuple(str(a) for a in g) for g in (d.get("groups") or ()))
        return SetMixedOccupancy(str(d["phase"]), groups)
    if t == "RestrictUiso":
        _refuse_unknown_keys(d, RestrictUiso)
        # 欠落を () に倒さない — () は「1 原子も解放しない」(#189) なので ADP の凍結に化ける。
        phase = d.get("phase")
        return RestrictUiso(
            _labels(d["labels"], "RestrictUiso.labels"),
            phase=str(phase) if phase is not None else None,
        )
    if t == "SetAbsorption":
        _refuse_unknown_keys(d, SetAbsorption)
        # value / refine の欠落を既定に倒さない — 0 は「吸収なし」、false は「固定」という指示である。
        return SetAbsorption(
            read_hist_id(d["hist_id"], "SetAbsorption.hist_id"),
            _finite(d["value"], "SetAbsorption.value"),
            _flag(d["refine"], "SetAbsorption.refine"),
        )
    raise ValueError(f"未知の Action 型: {t!r}")


def proposal_to_dict(proposal: ActionProposal) -> dict[str, object]:
    """ActionProposal を素の型 dict へ写像する (MCP 露出用)。"""
    return {
        "action": action_to_dict(proposal.action),
        "rationale": proposal.rationale,
        "priority": proposal.priority,
        "evidence": _jsonable(proposal.evidence),
        "safe": proposal.safe,
    }


def proposals_payload(proposals: Sequence[ActionProposal]) -> dict[str, object]:
    """提案の列を ② の返り値 ``{"proposals": [...]}`` へ写す。

    **1 件が写せなくても残りは返す** (#217: 1 件の未対応型が全提案を消していた)。写せなかった
    提案は ``failed_proposals`` に理由付きで並べる (無いときはキーごと出さない)。
    """
    ok: list[dict[str, object]] = []
    failed: list[dict[str, object]] = []
    for p in proposals:
        try:
            ok.append(proposal_to_dict(p))
        except (ValueError, TypeError, AttributeError) as exc:
            failed.append({
                "action_type": type(p.action).__name__,
                "rationale": p.rationale,
                "safe": p.safe,
                "error": str(exc),
                "error_type": type(exc).__name__,
            })
    payload: dict[str, object] = {"proposals": ok}
    if failed:
        payload["failed_proposals"] = failed
    return payload


def _phase_atom_pairs(value: object, key: str) -> tuple[tuple[str, str], ...]:
    if not isinstance(value, (list, tuple)):
        raise ValueError(f"{key} は [相名, 原子ラベル] の配列である必要があります: {value!r}")
    pairs = tuple(_labels(v, key) for v in value)
    if any(len(p) != 2 for p in pairs):
        raise ValueError(f"{key} の各要素は [相名, 原子ラベル] の 2 つ組です: {value!r}")
    return pairs  # type: ignore[return-value]


def _integer(value: object, key: str) -> int:
    """整数を読む。端数・真偽値・文字列は断る (0.9 を 0 に切ると別のヒストグラムに掛かる)。"""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value % 1 != 0:
        raise ValueError(f"{key} は整数である必要があります: {value!r}")
    return int(value)


def read_hist_id(value: object, key: str) -> int:
    """ヒストグラム索引 (0 以上の整数) を読む。"""
    number = _integer(value, key)
    if number < 0:
        raise ValueError(f"{key} は 0 以上のヒストグラム索引です: {value!r}")
    return number


#: ResidualFeatures の各フィールドの読み方 (hist_id は必須、他は省略すると既定 = シグナルなし)。
#: 数は有限だけを受ける — NaN は「提案なし」に、inf は JSON へ化ける。
_FEATURE_READERS = {
    "hist_id": read_hist_id,
    "low_freq_bg_residual": _finite,
    "fwhm_ratio": _finite,
    "unindexed_peak_frac": _finite,
    "edge_low_snr": _flag,
    "n_background_coeffs": _integer,
    "asymmetry_residual": _finite,
    "intensity_bias": _finite,
    "bg_extrema_count": _integer,
    "diverged_uiso_labels": _labels,
    "absorption_uncertain": _flag,
    "radiation_is_tof": _flag,
    "radiation_is_neutron": _flag,
    "diverged_uiso_atoms": _phase_atom_pairs,
}


def features_from_dicts(dicts: Sequence[Mapping[str, object]]) -> tuple[ResidualFeatures, ...]:
    """残差シグネチャの dict 列を ResidualFeatures へ復元する (全フィールド)。

    知らないキーは読まない — 表に出すのは `unknown_feature_keys` を使う呼び出し側。
    """
    out = []
    for d in dicts:
        d["hist_id"]  # 必須 (無ければ KeyError)
        out.append(ResidualFeatures(**{
            key: read(d[key], key) for key, read in _FEATURE_READERS.items() if key in d
        }))
    return tuple(out)


def unknown_feature_keys(dicts: Sequence[Mapping[str, object]]) -> tuple[str, ...]:
    """残差シグネチャに紛れた、ResidualFeatures に無いキー (綴り違いの検出用)。昇順。"""
    known = {f.name for f in fields(ResidualFeatures)}
    return tuple(sorted({str(k) for d in dicts for k in d if k not in known}))
