"""段列の後の最終検査 (2026-12-22) — 純関数。

段階解放が終わった解を**そのまま出版値にしない**ための検査。TopasAId の Rietveld 規則
(github.com/johnsoevans/topasaid, R24/R31/R39/R40/R51/R77) を決定論の手続きにしたもの:

======================  ================================================================
検査                    何をするか
======================  ================================================================
偽極小の検査 (R39)      ピーク形状の項を狭い値へ戻して解き直し、Rwp が下がればそちらを採る
棄却段の再試験 (R40)    途中で「悪化」して戻した段を、モデルが揃った後にもう一度試す
格子の移動 (R24)        出発格子から長さ 1% / 角度 1° を超えて動いた相を警告する
到達可能な Rwp (R31)    構造を反射ごとの自由な強度に替えて合わせ、構造の足りない分を測る
占有率と ADP の相関     精密化した占有率と beq の相関行列の要素を見て、強ければ警告する (R77)
======================  ================================================================

精密化を伴う 2 つは engine が段として回し、受理判定も段と同じ (`stagepolicy.decide_stage`)。
**何も見つからなくても「検査した」ことを結果に残す** (`AutoRietveldResult.final_checks`) — 書かないと
「検査して問題なし」と「検査していない」を読み手が区別できない。
"""

from __future__ import annotations

import re
from typing import Mapping, Sequence

from ..autorietveld.model import RefinementStage, StageResult
from .flags import SHARED_UISO
from .instrument import released_tchz_names
from .inp import TopasDocument

__all__ = [
    "CELL_ANGLE_DRIFT_DEG",
    "CELL_LENGTH_DRIFT",
    "FALSE_MINIMUM_LABEL",
    "OCCUPANCY_ADP_CORRELATION",
    "RETEST_PREFIX",
    "cell_drift_warnings",
    "occupancy_adp_correlations",
    "reset_peak_shape",
    "retest_stages",
    "size_strain_warnings",
]

FALSE_MINIMUM_LABEL = "F1 偽極小の検査"
RETEST_PREFIX = "F2 再試験: "

#: ピーク形状のリセット値 (実験室の分解能)。幅² [度²] の u,v,w と幅 [度] の x,y。**狭い側**から始める
#: — 広い側からだと、隣の反射をまとめて 1 本で説明する偽の極小へ戻りやすい。
_RESET = {"u": 1e-4, "v": 1e-4, "w": 5e-3, "x": 1e-2, "y": 1e-4}
#: 放射光は幅が約 1/10 (幅² は 1/100)。実験室の値から始めると数百ステップ分も広い。
_FINE_WIDTH = 0.1
#: サイズ [nm] は「広がり無し」、歪みは下限の近くへ戻す。
_RESET_SIZE_NM = 9999.0
_RESET_STRAIN = 1e-3

#: 出発格子からの移動の警告 (長さは相対、角度は度)。誤りとは限らない (温度差・固溶) ので警告のみ。
CELL_LENGTH_DRIFT = 0.01
CELL_ANGLE_DRIFT_DEG = 1.0

#: これより大きい結晶子サイズは広がりとして見えない [nm]。
INSENSITIVE_SIZE_NM = 500.0

#: ``topas.inc`` の ``Strain_L`` が張る下限。ここに居る値は「歪みが無い」でなく「見えない」。
_STRAIN_FLOOR = 1e-4

#: 占有率と ADP の相関を報告する下限 (|相関| の %)。
OCCUPANCY_ADP_CORRELATION = 80


def retest_stages(
    stages: Sequence[RefinementStage], results: Sequence[StageResult]
) -> tuple[RefinementStage, ...]:
    """悪化・失敗で戻した段のうち、**その後に別の段が受理された**ものを再試験の段にする。

    ``results`` は ``stages`` より長くてよい (後ろに続く偽極小の検査の行も「その後の受理」に数える —
    ピーク形状が偽の極小にいたせいで ADP が決まらなかった場合を拾う)。
    後に何も受理されていなければ文書は戻した時点と同じ = 同じ計算を繰り返すだけなので出さない。
    全原子共有の ADP (`SHARED_UISO`) と ``freeze_others`` の段は、後の段が解いた自由度を**減らす**
    手続きなので再試験しない。
    """
    accepted = [i for i, r in enumerate(results) if not r.reverted and not r.is_noop]
    last = accepted[-1] if accepted else -1
    return tuple(
        RefinementStage(
            label=f"{RETEST_PREFIX}{stage.label}",
            # 最終検査は全域で行う (範囲を狭めた段の判定をそのまま繰り返さない)。
            flags={k: v for k, v in stage.flags.items() if k != "restrict_d_min"},
            note="途中で戻した段を、残りのモデルが揃った後にもう一度試す",
        )
        for i, (stage, result) in enumerate(zip(stages, results))
        if result.reverted and i < last
        and stage.flags.get("uiso") != SHARED_UISO and "freeze_others" not in stage.flags
    )


def reset_peak_shape(
    doc: TopasDocument, *, fine_histograms: "frozenset[int]" = frozenset()
) -> "tuple[TopasDocument, tuple[str, ...]]":
    """**解放中の**ピーク形状の項を狭い値へ戻した文書と、戻した項の名前 (昇順) を返す。

    構造・格子・ゼロ点・背景は受理した値のまま。固定した項 (実測の装置分解能・系列で固定した
    サイズ) は戻さない — 解き直しても動かないので、違うモデルの検査になってしまう。TOF の幅は
    ``d`` の式で書かれていて同じリセット値を持たないので対象外。

    :param fine_histograms: 放射光のヒストグラム番号 (幅が約 1/10)
    """
    values: dict[str, float] = {}
    for index, hist in enumerate(doc.histograms):
        if hist.is_tof:
            continue
        scale = _FINE_WIDTH if index in fine_histograms else 1.0
        for terms in hist.phase_terms.values():
            for name, key in released_tchz_names(terms.peak_type or ""):
                values[name] = _RESET[key] * (scale**2 if key in "uvw" else scale)
            for param, start in (
                (terms.size_lorentzian, _RESET_SIZE_NM), (terms.strain_lorentzian, _RESET_STRAIN)
            ):
                if param is not None and param.refine and param.name:
                    values[param.name] = start
    if not values:
        return doc, ()
    return (
        doc.with_updates(carried_values={**doc.carried_values, **values}), tuple(sorted(values))
    )


def cell_drift_warnings(
    start: "Mapping[str, Sequence[float]]", refined: "Mapping[str, Sequence[float]]"
) -> tuple[str, ...]:
    """出発格子から大きく動いた相の警告 (合否は変えない)。"""
    warnings = []
    for name, before in start.items():
        after = refined.get(name)
        if after is None or len(after) < 6 or len(before) < 6:
            continue
        moved = [
            f"{axis} {100 * (b / a - 1):+.2f}%"
            for axis, a, b in zip("abc", before[:3], after[:3])
            if a > 0 and abs(b / a - 1) > CELL_LENGTH_DRIFT
        ] + [
            f"{axis} {b - a:+.2f}°"
            for axis, a, b in zip("αβγ", before[3:6], after[3:6])
            if abs(b - a) > CELL_ANGLE_DRIFT_DEG
        ]
        if moved:
            warnings.append(
                f"{name}: 格子が出発値から大きく動きました ({', '.join(moved)})。温度・組成の差で"
                "説明できるか、別の相・誤った指数付けでないかを確かめてください"
            )
    return tuple(warnings)


def size_strain_warnings(doc: TopasDocument) -> tuple[str, ...]:
    """精密化したサイズ/歪みの値を**そのまま物理量と読めない**ときの警告。

    - 装置分解能を実測で与えていない: TCHZ は試料のデータに合わせた幅なので、サイズは
      「その幅を超えた分」でしかない
    - サイズが `INSENSITIVE_SIZE_NM` 超・歪みが下限: 広がりが検出限界以下。値は決まっていない
    """
    warnings = []
    for index, hist in enumerate(doc.histograms):
        for phase_name, terms in hist.phase_terms.items():
            size, strain = (
                (param, float(doc.carried_values.get(param.name, param.value)))
                if param is not None and param.refine and param.name else None
                for param in (terms.size_lorentzian, terms.strain_lorentzian)
            )
            where = f"{phase_name} (ヒストグラム {index})"
            both = [
                key.upper() for _, key in released_tchz_names(terms.peak_type or "")
                if (key == "x" and strain) or (key == "y" and size)
            ]
            if both:
                warnings.append(
                    f"{where}: サイズ/歪みと同じ角度依存の TCHZ {', '.join(both)} (TOPAS の記号) を"
                    "同時に解きました。和しか決まらないので、個々の値は引用できません "
                    "(size_strain を profile_lorentzian の後の別の段に分けてください)"
                )
            if (size or strain) and not hist.fixed_profile:
                warnings.append(
                    f"{where}: 装置分解能 (instrument_profile) を与えずにサイズ/歪みを解きました。"
                    "値は試料に合わせた TCHZ を超えた分だけで、結晶子サイズ・微小歪みとして引用できません"
                )
            if size and size[1] > INSENSITIVE_SIZE_NM:
                warnings.append(
                    f"{where}: 結晶子サイズ {size[1]:.0f} nm は粉末回折の感度の外です "
                    f"(> {INSENSITIVE_SIZE_NM:.0f} nm)。「サイズ広がりは見えない」とだけ読んでください"
                )
            if strain and strain[1] <= 1.01 * _STRAIN_FLOOR:
                warnings.append(f"{where}: 微小歪みが下限に張り付きました — 歪み広がりは見えていません")
    return tuple(warnings)


_OCCUPANCY_NAME = re.compile(r"_occ(?:eq|sum)?(?:_g\d+(?:_\d+)?)?$")
_ADP_NAME = re.compile(r"_beq(?:_g\d+|_all)?$")


def occupancy_adp_correlations(
    pairs: "Sequence[tuple[str, str, int]]", *, threshold: int = OCCUPANCY_ADP_CORRELATION
) -> "tuple[tuple[str, str, int], ...]":
    """相関の対から (占有率, beq) の強いものだけを取り出す (``(占有率名, beq 名, %)``)。"""
    found = []
    for a, b, value in pairs:
        if abs(value) < threshold:
            continue
        if _OCCUPANCY_NAME.search(a) and _ADP_NAME.search(b):
            found.append((a, b, value))
        elif _OCCUPANCY_NAME.search(b) and _ADP_NAME.search(a):
            found.append((b, a, value))
    return tuple(found)
