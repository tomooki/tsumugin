"""精密化成果物 (.gpx / TOPAS プロジェクト) の保存先解決・命名・索引 (stdlib-only leaf)。

**規定 (2026-08-20)**: **全解析で成果物を保存する**。単発の `run_auto_rietveld` だけでなく、
系列解析 (`insitu` 逐次 / `insitu.anchor` 双方向)・棄却された相追加トライアル・マルチスタートの
各開始点・レシピ探索の各候補・モデル比較の各バリアントまで、**実際に GSAS/TOPAS を回した単位
ごとに 1 つ**残す。理由は「保存しなかった精密化は検算できない」— Rwp と ledger だけでは
無言失敗 (段が no-op) も相分率 ~0 の棄却理由も追えず、MEM (`mem_density`) や
`mem_rietveld_iterate` は精密化済み gpx そのものを入力に要求する。

置き場所の既定は**観測データ隣接** ``<data_dir>/tsumugin_gpx/<run_id>/``。上書きは環境変数
``TSUMUGIN_GPX_DIR`` (``none`` で保存無効化)、さらに強い上書きは呼び出し側の明示指定
(``gpx_dir`` 引数)。**明示指定は env の ``none`` にも勝つ** — 頼まれた保存を環境変数で黙って
捨てない。成果物のパスそのものを名指しする ``keep`` (`plan_output`) は ``save=False`` を含む
**すべての opt-out に勝つ** (opt-out が止めるのは既定保存だけ)。

本モジュールは**置き場所と名前だけ**を決める。精密化の物理には一切影響しない
(NFR-102: 保存先が変わっても結果はビット同一)。文脈 (`GpxContext`) は成果物に人が読める名前を
付けるためだけの側路であり、無くても保存は行われる (名前がデータ名になるだけ)。
"""

from __future__ import annotations

import contextlib
import contextvars
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

#: 保存先の根を上書きする環境変数。``none`` (大文字小文字問わず) で保存を無効化する。
ENV_VAR = "TSUMUGIN_GPX_DIR"

#: ``TSUMUGIN_GPX_DIR`` に与えると保存を無効化する値 (`topas.availability` の ``=none`` と同流儀)。
DISABLED = "none"

#: データ隣接に作るディレクトリ名。
DEFAULT_DIR_NAME = "tsumugin_gpx"

#: 索引ファイル名 (JSON Lines・追記専用)。
MANIFEST_NAME = "manifest.jsonl"

#: ラベルの最大長 (Windows の 260 文字パス制限に対する余裕を残す)。
MAX_LABEL = 60

#: 退避理由を**結果の警告**として載せる行の接頭辞 (全入口で共通)。③ の手順書はこの形を
#: 名指しして「成果物は一時領域にある」と読ませるので、入口ごとに書き分けない (設計 §5)。
FALLBACK_WARNING_PREFIX = "成果物の保存先: "

_UNSAFE = re.compile(r"[^A-Za-z0-9._-]+")


def sanitize_label(text: str) -> str:
    """任意の文字列 (相名/候補名/区間名) をパス安全なファイル名断片へ畳む。

    相名は CIF/Materials Project 由来で ``/`` や空白を含みうる。パス区切りを含む文字列で
    ファイル名を組むと**別ディレクトリへ書く**ため、英数と ``._-`` 以外は ``-`` に潰す。
    空になったら ``unnamed`` (名無しのファイルを作らない)。
    """
    cleaned = _UNSAFE.sub("-", str(text)).strip("-.")
    if not cleaned:
        return "unnamed"
    return cleaned[:MAX_LABEL]


def unique_path(directory: "str | Path", stem: str, suffix: str) -> Path:
    """``directory/<stem><suffix>`` を返す。既にあれば ``-1``, ``-2``… を付ける (上書きしない)。

    ``stem`` は相名など任意の文字列なので `sanitize_label` でパス安全にする。GSAS 経路
    (`autorietveld.engine`) と TOPAS 経路 (`topas.result_export`) の書き出しが共有する — 同じ相を
    両エンジンで書き出すと同じ名前になる。
    """
    return next(
        candidate for candidate in candidate_paths(directory, stem, suffix)
        if not candidate.exists()
    )


def candidate_paths(directory: "str | Path", stem: str, suffix: str) -> "Iterator[Path]":
    """名前の候補 ``<stem><suffix>``, ``<stem>-1<suffix>``, ``<stem>-2<suffix>`` … (無限列)。

    ``stem`` は `sanitize_label` でパス安全にする。上書きしない名前の付け方 (`unique_path` /
    `claim_unique_path` / TOPAS の成果物の中の CIF) が共有する唯一の規則 — 両エンジンで同じ相が
    同じ名前になる。
    """
    base = Path(directory)
    safe = sanitize_label(stem)
    yield base / f"{safe}{suffix}"
    n = 1
    while True:
        yield base / f"{safe}-{n}{suffix}"
        n += 1


def claim_unique_path(directory: "str | Path", stem: str, suffix: str) -> Path:
    """`unique_path` と同じ名前の付け方で、名前を**原子的に確保**して返す (空のファイルを作る)。

    「空いているか見てから書く」は、同じ置き場所へ並行して書く書き手 (マルチスタートの並列実行が
    共有する ``export_cif_dir``) が同じ名前を選び互いに上書きする。名前ごとにファイルの排他作成
    (``x``) を試し、取られていれば (壊れたシンボリックリンクのように ``exists()`` が偽でも作成が
    失敗する名前も含めて) 次の番号へ進む。呼び出し側は確保したファイルを中身で置き換える
    (失敗したら確保した空のファイルを消す)。
    """
    refused = 0
    for candidate in candidate_paths(directory, stem, suffix):
        try:
            with open(candidate, "x", encoding="utf-8"):
                return candidate
        except FileExistsError:
            continue
        except PermissionError:
            # Windows: 削除待ち (別のプロセスが開いたまま消された) の名前も作れない — 次の番号へ。
            #   ただし置き場所そのものに書けないなら全ての名前で同じになるので、際限なく回らない。
            refused += 1
            if refused >= _CLAIM_PERMISSION_LIMIT:
                raise
    raise AssertionError("unreachable")  # candidate_paths は無限列


#: `claim_unique_path` が PermissionError の名前を飛ばす上限 (書けない置き場所で回り続けない)。
_CLAIM_PERMISSION_LIMIT = 64


def _move_to_claimed(tmp: "str | Path", directory: "str | Path", stem: str, suffix: str) -> Path:
    """書き終えた ``tmp`` を、上書きしない名前 (`claim_unique_path`) へ移して返す。

    **中身を書き終えてから名前を確保する** — 先に確保すると、書いている間 (と、その間にプロセスが
    殺されたとき) 正規の名前に空のファイルが残る。移動に失敗したら確保した空のファイルを消す。
    `publish_written` の後半。
    """
    candidate = claim_unique_path(directory, stem, suffix)
    try:
        replace_with_retry(Path(tmp), candidate)
    except BaseException:
        unlink_quietly(candidate)  # 掴まれていて消せなくても、元の (移動の) 例外を上げる
        raise
    return candidate


def unlink_quietly(path: "str | Path") -> None:
    """ファイルを消す。無い・消せない (Windows で掴まれている等) なら何もしない — 後始末の失敗で
    本来の処理 (精密化・書き出しの例外) を覆い隠さない。"""
    try:
        Path(path).unlink(missing_ok=True)
    except OSError:
        pass


def _tmp_name(directory: Path, suffix: str) -> Path:
    """書き手ごとに一意な一時ファイル名。**短く**する (長い相名を入れると Windows の MAX_PATH を
    深い run ディレクトリで超え、最終の名前なら収まるのに書き出しが失敗する)。"""
    import uuid

    return directory / f".t{uuid.uuid4().hex[:12]}{suffix}.partial"


def publish_to(write: "Callable[[Path], object]", target: "str | Path") -> Path:
    """``write(一時パス)`` で書き、**名前の決まった** ``target`` へ置き換える (上書きする)。

    成果物の中の CIF のように名前が相で決まり、回し直しで上書きしたい書き出し用。一時名は書き手
    ごとに一意 (umask に従う普通のファイル)、移動は `replace_with_retry`、失敗したら一時ファイルを
    消して例外を上げる — `publish_written` と同じ手順で、違いは名前の決め方だけ。
    """
    target = Path(target)
    tmp = _tmp_name(target.parent, target.suffix)
    try:
        write(tmp)
        replace_with_retry(tmp, target)
    except BaseException:
        unlink_quietly(tmp)
        raise
    return target


def replace_with_retry(source: Path, target: Path, attempts: int = 5) -> None:
    """``source`` を ``target`` へ移す。Windows でウイルス対策・索引付けが作ったばかりの ``target``
    を一瞬開いている間の ``PermissionError`` は、少し待って試し直す (書き終えたファイルを失わない)。"""
    for attempt in range(attempts):
        try:
            source.replace(target)
            return
        except PermissionError:
            if attempt == attempts - 1:
                raise
            time.sleep(0.05 * (attempt + 1))


def publish_written(
    write: "Callable[[Path], object]", directory: "str | Path", stem: str, suffix: str
) -> Path:
    """``write(一時パス)`` で書き、上書きしない名前を原子的に確保して移して返す (両エンジンの
    ``export_cif_dir`` の書き出しが共有する唯一の手順)。

    一時名は書き手ごとに一意 (並行する fit と取り合わない)。``tempfile.mkstemp`` は使わない —
    作るファイルが 0600 になり、移した後の CIF を同じ計算機の他の利用者・別のユーザーで動く
    下流が読めなくなる (普通に作れば umask に従う)。失敗したら一時ファイルを消して例外を上げる
    (呼び出し側が ledger に残す)。
    """
    tmp = _tmp_name(Path(directory), suffix)
    try:
        write(tmp)
        return _move_to_claimed(tmp, directory, stem, suffix)
    except BaseException:
        unlink_quietly(tmp)
        raise


@dataclass(frozen=True)
class GpxContext:
    """成果物の**置き場所と名前**だけを運ぶ文脈 (物理には影響しない)。

    :param run_dir: 解決済みの run ディレクトリ。空文字なら `plan_artifact` 時に解決する
    :param role: 役割 (``single``/``frame``/``trial``/``forward``/``backward``/``anchor``/
        ``multistart``/``candidate``/``model``)。ファイル名に出る
    :param index: フレーム番号や開始点番号 (ファイル名の ``f0180`` 部)
    :param label: 候補相名・区間名・レシピ名など (ファイル名の末尾)
    :param enabled: False なら**既定保存**をしない (opt-out)。明示 ``keep`` は止めない
        (`plan_output`)
    """

    run_dir: str = ""
    role: str = "single"
    index: int | None = None
    label: str = ""
    enabled: bool = True

    def child(self, *, role: str, index: int | None = None, label: str = "") -> "GpxContext":
        """同じ run ディレクトリで役割/番号/ラベルだけ差し替えた文脈を返す (非破壊)。"""
        return GpxContext(
            run_dir=self.run_dir, role=role, index=index, label=label, enabled=self.enabled
        )

    def stem(self, *, data_stem: str) -> str:
        """この文脈での成果物ファイル名 (拡張子なし) を返す。

        役割が既定 (``single``) かつ番号もラベルも無いときだけデータ名を使う — 単発解析で
        ``f0000_single.gpx`` のような無情報な名前にしないため。
        """
        parts: list[str] = []
        if self.index is not None:
            parts.append(f"f{int(self.index):04d}")
        if self.role and self.role != "single":
            parts.append(sanitize_label(self.role))
        if self.label:
            parts.append(sanitize_label(self.label))
        if not parts:
            return sanitize_label(data_stem)
        return "_".join(parts)


@dataclass(frozen=True)
class ArtifactPlan:
    """1 成果物の保存計画。

    :param path: 保存先パス。**None は「保存しない」** (無効化されている)
    :param run_dir: 属する run ディレクトリ (保存しないときは "")
    :param fallback_reason: データ隣接に書けず temp へ退避した理由 (退避していなければ "")
    """

    path: str | None
    run_dir: str
    fallback_reason: str = ""


@dataclass(frozen=True)
class ManifestEntry:
    """索引 1 行 (= 成果物 1 つ)。

    「全部保存する」は「後から**探せる**」までが要件なので、ファイル名だけでなく
    どのデータ・どの相集合・どの適合度の精密化かを 1 行で残す。
    """

    path: str
    role: str
    label: str
    index: int | None
    data_paths: tuple[str, ...]
    phases: tuple[str, ...]
    rwp: float | None
    gof: float | None
    backend: str = "gsasii"
    extra: Mapping[str, object] = field(default_factory=dict)

    def to_json(self) -> dict[str, object]:
        """JSON Lines 1 行分の dict (非有限値は null へ; ``allow_nan=False`` 安全)。"""
        out: dict[str, object] = {
            "created": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "path": self.path,
            "role": self.role,
            "label": self.label,
            "index": self.index,
            "data_paths": list(self.data_paths),
            "phases": list(self.phases),
            "rwp": _finite(self.rwp),
            "gof": _finite(self.gof),
            "backend": self.backend,
        }
        out.update(dict(self.extra))
        return out


def _finite(value: float | None) -> float | None:
    """有限な float だけを通す (inf/NaN は null)。"""
    if value is None:
        return None
    v = float(value)
    return v if math.isfinite(v) else None


# ---------------------------------------------------------------------------
# 保存先の解決
# ---------------------------------------------------------------------------


def _root_dir(data_path: str, explicit_dir: str | None) -> str | None:
    """成果物の根ディレクトリを決める。None = 保存無効。"""
    if explicit_dir:
        return os.path.abspath(explicit_dir)
    env = os.environ.get(ENV_VAR, "").strip()
    if env:
        if env.lower() == DISABLED:
            return None
        return os.path.abspath(env)
    text = str(data_path).strip()
    if not text:
        # 【空パスは CWD 直下】: `os.path.dirname(os.path.abspath(""))` は **CWD の親**を返すので、
        #   そのまま使うとプロジェクトの外側に成果物ディレクトリを作ってしまう (誰も見に行かない
        #   場所へ黙って書く)。データが分からないときはせめて CWD 直下に置く。
        return os.path.join(os.getcwd(), DEFAULT_DIR_NAME)
    return os.path.join(os.path.dirname(os.path.abspath(text)), DEFAULT_DIR_NAME)


def resolve_run_dir(
    data_path: str,
    *,
    explicit_dir: str | None = None,
    run_id: str | None = None,
    now: str | None = None,
) -> tuple[str | None, str]:
    """1 回の解析 (系列なら系列全体) の run ディレクトリを作って返す。

    :param data_path: 観測データのパス (既定の根をこの隣に作る)
    :param explicit_dir: 呼び出し側の明示指定 (env より強い)
    :param run_id: run ディレクトリ名の明示指定 (既定は ``run-<日時>``)
    :param now: 日時文字列の注入 (テスト用)
    :returns: ``(run ディレクトリ, 退避理由)``。run ディレクトリの **None は保存無効**
        (``TSUMUGIN_GPX_DIR=none``)。退避理由は根に書けず一時領域へ退避したときだけ非空。
        **理由を返さない呼び方は無い** (旧 ``report_fallback=False`` 既定はパスだけを返して理由を
        捨てていたので撤去した — 捨てる形は `tests/test_gpx_fallback_surfaced.py` が src で止める)
    """
    root = _root_dir(data_path, explicit_dir)
    if root is None:
        return None, ""

    stamp = now or time.strftime("%Y%m%d-%H%M%S")
    base = run_id or f"run-{stamp}"
    reason = ""
    try:
        path = _make_unique_dir(root, base)
    except OSError as exc:
        # 【黙って諦めない】: データが読み取り専用の共有ディスクにあるだけで 750 フレームの
        #   系列を落とすのは受け入れられない。一方「規定で保存する」と言った以上、保存しない
        #   のも裏切りなので temp へ退避し、理由を呼び出し側 (ledger/警告) へ返す。
        reason = f"{type(exc).__name__}: {exc} ({root} へ書けないため一時領域へ退避)"
        path = tempfile.mkdtemp(prefix="tsumugin-gpx-")
    return path, reason


def fallback_warning(reason: str) -> str:
    """退避理由を結果の警告 1 行にする (``成果物の保存先: <理由>``; 全入口で同じ形)。"""
    return f"{FALLBACK_WARNING_PREFIX}{reason}"


def is_fallback_warning(line: str) -> bool:
    """警告の行が `fallback_warning` の作った退避理由か (入れ子の警告から拾い上げるため)。"""
    return line.startswith(FALLBACK_WARNING_PREFIX)


def _make_unique_dir(root: str, base: str) -> str:
    """``<root>/<base>`` を作る。既にあれば ``-2``, ``-3`` … と衝突を避ける (P2: 上書きしない)。"""
    for n in range(1, 1000):
        name = base if n == 1 else f"{base}-{n}"
        path = os.path.join(root, name)
        try:
            os.makedirs(path, exist_ok=False)
            return path
        except FileExistsError:
            continue
    raise OSError(f"run ディレクトリ名が枯渇しました: {root}/{base}")


def _unique_file(run_dir: str, stem: str, ext: str) -> str:
    """``<run_dir>/<stem><ext>`` を返す。既存なら ``-2``… (P2: 保存済み成果物を消さない)。"""
    for n in range(1, 1000):
        name = f"{stem}{ext}" if n == 1 else f"{stem}-{n}{ext}"
        path = os.path.join(run_dir, name)
        if not os.path.exists(path):
            return path
    raise OSError(f"成果物名が枯渇しました: {run_dir}/{stem}{ext}")


def plan_artifact(
    data_paths: Sequence[str],
    context: GpxContext | None,
    *,
    ext: str = ".gpx",
    explicit_dir: str | None = None,
    now: str | None = None,
) -> ArtifactPlan:
    """成果物 1 つの保存先を決める (ディレクトリは作るがファイルは作らない)。

    :param data_paths: 観測データのパス列 (先頭が既定の置き場所とファイル名の元になる)
    :param context: 文脈。None なら ambient (`gpx_context`) を見て、それも無ければ既定で
        新しい run ディレクトリを作る
    :param ext: 拡張子。TOPAS のプロジェクト**ディレクトリ**は ``""``
    :param explicit_dir: 呼び出し側の明示 run **根** (env より強い)。⚠ **文脈が既に run
        ディレクトリを持っているときはそちらを使う** — `explicit_dir` は「根をどこにするか」の
        指定であり、実行中の run ディレクトリはその実行の入口で 1 度だけ決まる。探索/収束確認は
        `group_context(gpx_dir=…)` で根から run を解決した上で同じ ``gpx_dir`` を
        `run_auto_rietveld` へも透過するので、ここで後者を優先すると**候補ごとに run が割れて**
        1 実行の成果物が散らばる。
    :param now: 日時文字列の注入 (テスト用)
    """
    ctx = context if context is not None else active_context()
    if not _saves_by_default(ctx, explicit_dir):
        return ArtifactPlan(path=None, run_dir="")

    first = str(data_paths[0]) if data_paths else ""
    reason = ""
    run_dir = ctx.run_dir if (ctx is not None and ctx.run_dir) else ""
    if not run_dir:
        run_dir, reason = resolve_run_dir(first, explicit_dir=explicit_dir, now=now)
        if run_dir is None:
            return ArtifactPlan(path=None, run_dir="")
    else:
        try:
            os.makedirs(run_dir, exist_ok=True)
        except OSError as exc:
            # 【途中で書けなくなっても解析を落とさない】: 系列の run ディレクトリは入口で作って
            #   あるが、実行中に消される/権限が変わることはある。保存を諦めた**理由**を返し、
            #   呼び出し側が ledger に残せるようにする (黙って保存しないのは規定の裏切り)。
            return ArtifactPlan(
                path=None,
                run_dir="",
                fallback_reason=f"{type(exc).__name__}: {exc} ({run_dir} へ書けません)",
            )

    stem_source = os.path.splitext(os.path.basename(first))[0] if first else "refined"
    ctx = ctx if ctx is not None else GpxContext()
    return ArtifactPlan(
        path=_unique_file(run_dir, ctx.stem(data_stem=stem_source), ext),
        run_dir=run_dir,
        fallback_reason=reason,
    )


def plan_output(
    data_paths: Sequence[str],
    *,
    keep: str | None = None,
    gpx_dir: str | None = None,
    save: bool = True,
    ext: str = ".gpx",
    context: GpxContext | None = None,
    now: str | None = None,
) -> ArtifactPlan:
    """**両エンジン共通の保存方針** — 明示パス > 無効化 > 既定保存。

    優先順位 (上が強い)。**この関数が正本** — エンジン側の docstring/コメントはこれに従う:

    1. ``keep`` … そのパスへ保存する。**どの opt-out にも勝つ** (``save=False`` /
       ``TSUMUGIN_GPX_DIR=none`` / 無効文脈)。索引は書かない — 置き場所の取り決めが
       呼び出し側にあるため ``run_dir`` を名乗らない
    2. ``save=False`` (と env ``none``・無効文脈) … **既定保存**をしない (明示 opt-out)
    3. ``gpx_dir`` / ambient 文脈 / ``TSUMUGIN_GPX_DIR`` / データ隣接 … 既定で保存する

    【なぜ keep が opt-out に勝つか (2026-10-09 決定)】: opt-out が止めるのは**既定保存**
    (置き場所を tsumugin が決める保存; NFR-108 の「opt-out を要するが既定は保存」の opt-out)
    であって、呼び出し側がパスを名指しした保存ではない。以前は ``save=False`` を先に見て
    いたため ``keep_project=<dir>, save_gpx=False`` が <dir> に何も残さず例外も出さなかった
    (= 頼まれた保存を黙って捨てた; 明示 ``gpx_dir`` が env ``none`` に勝つのと同じ原則に反する)。
    ``keep`` は単独でも既定保存を**置き換える** (2 つ目の成果物は作らない) ので、併用は矛盾
    ではなく「このパスにだけ残す」の一意な意味を持つ — ValueError で拒む利点は無く、しかも
    本関数は精密化を回し終えた**後**に呼ばれるので、ここで投げると結果ごと失う。
    ⚠ 一方 ``gpx_dir`` は保存の依頼ではなく**既定保存の置き場所の指定**なので、
    ``save=False`` と併用すると使われない (既定保存そのものが無いため)。

    :param data_paths: 観測データのパス列 (先頭が既定の置き場所と名前の元)
    :param keep: 明示パス (``run_auto_rietveld(keep_gpx=)`` / ``run_topas_rietveld(keep_project=)``)。
        ``save`` の値に関わらず保存する
    :param gpx_dir: 既定保存の run ディレクトリの根 (env より強い。``save=False`` では使われない)
    :param save: False で既定保存を無効化 (``keep`` は止めない)
    :param ext: ``.gpx`` / TOPAS プロジェクトディレクトリは ``""``
    :param context: 文脈 (None なら ambient を見る)
    """
    if keep:
        return ArtifactPlan(path=str(keep), run_dir="")
    # 【保存しないの判定は `would_save` と共有】: 精密化の前に同じ問いを引く呼び出し側 (TOPAS の
    #   計算パターン) と食い違わないよう、「保存しない」はここでも `would_save` で決める。
    if not would_save(keep=keep, gpx_dir=gpx_dir, save=save, context=context):
        return ArtifactPlan(path=None, run_dir="")
    return plan_artifact(data_paths, context, ext=ext, explicit_dir=gpx_dir, now=now)


def would_save(
    *,
    keep: str | None = None,
    gpx_dir: str | None = None,
    save: bool = True,
    context: GpxContext | None = None,
) -> bool:
    """`plan_output` が保存先を返すか (**ディレクトリを作らない**純粋な問い合わせ)。

    精密化の**前**に「成果物を残しうるか」を知りたい呼び出し側 (TOPAS の計算パターン, #294 —
    保存しない解析で段ごとの出力を書かせない) のための判定。既定保存の判定は `plan_artifact` と
    同じ `_saves_by_default` を通る (写しを持たない; 一致は `tests/test_gpxstore_would_save.py`)。``plan_output`` を前倒しで呼ぶと
    run ディレクトリを精密化の間ずっと確保したままになるので、決定そのものは後で呼ぶ。
    ``plan_output`` も「保存しない」をこの関数で決めるので、ここが偽なら必ず保存しない
    (逆向き — ここが真で後段の ``plan_artifact`` が保存を諦める — は I/O が無駄になるだけ)。
    """
    if keep:
        return True
    if not save:
        return False
    return _saves_by_default(context if context is not None else active_context(), gpx_dir)


def _saves_by_default(ctx: "GpxContext | None", explicit_dir: "str | None") -> bool:
    """既定保存をするか (`plan_artifact` と `would_save` が共有する唯一の判定)。

    無効の文脈 → しない。文脈が run ディレクトリを持つ → する。それ以外は根が決まるか
    (``TSUMUGIN_GPX_DIR=none`` なら決まらない — 明示の ``explicit_dir`` が env に勝つ)。
    """
    if ctx is not None and not ctx.enabled:
        return False
    if ctx is not None and ctx.run_dir:
        return True
    return _root_dir("data", explicit_dir) is not None


#: 成果物 **1 つ**のパスを名指しする engine 引数 (`run_auto_rietveld` / `run_topas_rietveld`)。
KEEP_KEYS = ("keep_gpx", "keep_project")


def reject_single_keep(run_kwargs: Mapping[str, object], *, entry: str) -> None:
    """**N 回精密化する入口** (探索/マルチスタート/モデル比較/標準経路) で単一パスの ``keep_*`` を拒む。

    ``keep_*`` は成果物 1 つのパスで、`plan_output` では**どの opt-out にも勝つ**。各候補へ
    透過すると N 回の精密化が同じパスへ上書きされ (マルチスタートは別プロセスが同時に書く)、
    候補ごとの成果物 (NFR-108) は 1 つも残らない — 頼まれた保存も規定の保存も黙って壊れる。
    精密化を 1 回も回さないうちに止めるので結果は失われない。置き場所の指定は ``gpx_dir``。

    :raises ValueError: ``run_kwargs`` に空でない ``keep_gpx`` / ``keep_project`` があるとき
    """
    given = [k for k in KEEP_KEYS if run_kwargs.get(k)]
    if given:
        raise ValueError(
            f"{entry} は 1 回の解析で複数回精密化するため、成果物 1 つのパス "
            f"({', '.join(given)}) は渡せません (全候補が同じパスへ上書きされ、候補ごとの"
            "成果物が残らない)。置き場所は gpx_dir で指定してください。"
        )


def series_context(
    data_path: str, *, gpx_dir: str | None = None, save: bool = True, now: str | None = None
) -> "tuple[GpxContext, str]":
    """**系列解析**が全フレームで共有する文脈を作る (run ディレクトリは 1 つ)。

    フレームごとに run ディレクトリが分かれると 754 個できて探せないので、系列の入口で
    1 度だけ解決する。``save=False`` / ``TSUMUGIN_GPX_DIR=none`` では ``enabled=False`` の
    文脈を返す (None ではなく) — 下流が「既定保存しない」を一貫して読めるようにするため。

    :returns: ``(文脈, 退避理由)``。退避理由が非空なら呼び出し側が ledger/警告に載せること。
        **理由は解決した呼び出し側でしか分からない** (エンジンは解決済みの文脈を受け取るだけで
        退避を記録しない)。``ctx, _reason = …`` で捨てる形は `tests/test_gpx_fallback_surfaced.py`
        が src 全体で止める (設計 §5)
    """
    if not save:
        return GpxContext(enabled=False), ""
    if not str(data_path).strip() and not gpx_dir:
        # 【空入力で run ディレクトリを作らない】: フレーム 0 個の系列 (退化入力) で CWD に
        #   空ディレクトリを撒くのは、保存規定の趣旨 (後から探せる) に対してノイズにしかならない。
        #   ただし**明示 ``gpx_dir`` があるなら置き場所は決まっている**ので保存する
        #   (頼まれた保存をデータパスの欠落で黙って捨てない)。
        return GpxContext(enabled=False), ""
    run_dir, reason = resolve_run_dir(data_path, explicit_dir=gpx_dir, now=now)
    if run_dir is None:
        return GpxContext(enabled=False), ""
    return GpxContext(run_dir=run_dir), reason


def group_context(
    data_path: str, *, gpx_dir: str | None = None, save: bool = True
) -> "tuple[GpxContext, str]":
    """**1 回の解析の中で N 回精密化する経路** (探索/マルチスタート/モデル比較) の親文脈。

    ambient 文脈が既にあれば**それを使う** (系列の中で探索を回したときに run ディレクトリが
    増殖しないため)。無ければ `series_context` で新しく 1 つ作る。

    :returns: ``(親文脈, 退避理由)``。ambient を使ったときの理由は ``""`` — 退避はそれを解決した
        外側の入口が記録済み (入れ子で 2 度書かない)。理由を捨てない規律は `series_context` と同じ
    """
    if not save:
        # 【明示 opt-out は ambient より強い】: ambient をそのまま返すと、呼び出し側が
        #   「保存しない」と言ったのに文脈が enabled のままになり、文脈を読む下流
        #   (注入 runner 等) が保存してしまう。
        return GpxContext(enabled=False), ""
    current = active_context()
    if current is not None:
        return current, ""
    return series_context(data_path, gpx_dir=gpx_dir, save=save)


# ---------------------------------------------------------------------------
# 索引 (manifest.jsonl) — 追記専用 (P2)
# ---------------------------------------------------------------------------


def record_artifact(run_dir: str, entry: ManifestEntry) -> None:
    """索引に 1 行追記する (追記専用・失敗しても解析は止めない)。

    索引は**便宜**であり真実の源ではない (真実は ledger と結果オブジェクト)。書けなくても
    精密化そのものは成立しているので、ここで例外を飛ばして解析を落とさない。

    ⚠ マルチスタートの並列実行では**複数プロセスが同じ索引に追記する**。1 行を 1 回の
    ``write`` で書くので実務上は壊れないが、行が混ざった場合も `read_manifest` が
    その行だけ飛ばす (索引が欠けても成果物そのものは残っている)。
    """
    if not run_dir:
        return
    try:
        os.makedirs(run_dir, exist_ok=True)
        line = json.dumps(entry.to_json(), ensure_ascii=False, allow_nan=False)
        with open(os.path.join(run_dir, MANIFEST_NAME), "a", encoding="utf-8") as fh:
            fh.write(line + "\n")
    except (OSError, TypeError, ValueError):
        return


def read_manifest(run_dir: str) -> list[dict]:
    """索引を読む (無ければ空リスト・壊れた行は飛ばす)。"""
    path = os.path.join(str(run_dir), MANIFEST_NAME)
    if not os.path.isfile(path):
        return []
    out: list[dict] = []
    with open(path, encoding="utf-8") as fh:
        for line in fh:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                out.append(obj)
    return out


# ---------------------------------------------------------------------------
# ambient 文脈 (命名の側路)
# ---------------------------------------------------------------------------

_ACTIVE: contextvars.ContextVar["GpxContext | None"] = contextvars.ContextVar(
    "tsumugin_gpx_context", default=None
)


def active_context() -> GpxContext | None:
    """現在の ambient 文脈 (無ければ None)。"""
    return _ACTIVE.get()


@contextlib.contextmanager
def gpx_context(context: GpxContext | None) -> Iterator[GpxContext | None]:
    """ambient 文脈を差し替える (``with`` を抜けたら元に戻る)。

    **なぜ側路なのか**: 系列エンジンは ``Runner`` プロトコル (frame, phases, initial_cells[,
    initial_fractions]) で任意の runner を呼ぶ。ここへ「成果物の名前」を渡すために第 5 引数を
    足すと、素の 3 引数 runner が黙って壊れる (FR-318 で同じ罠を避けた経緯: 目標組成は
    ``FrameSpec`` に載せた)。名前は**物理でない**ので入力仕様には載せず、ambient 文脈で運ぶ。
    文脈を読まない runner (テスト用スタブ・カスタム実装) は素通りするだけで壊れない。

    ⚠ **ContextVar はスレッドを越えない** (新しいスレッドは空の文脈で始まる) — 精密化を
    別スレッドへ投げる経路 (`workbench.jobs`) では ambient が届かず、名前がデータ名に
    縮退する (**保存自体は行われる**)。別プロセスも同様なので、マルチスタートは明示
    ``gpx_context`` 引数で運んでいる。名前まで運びたい新経路は同じく明示的に渡すこと。
    """
    token = _ACTIVE.set(context)
    try:
        yield context
    finally:
        _ACTIVE.reset(token)


def child_context(*, role: str, index: int | None = None, label: str = "") -> GpxContext | None:
    """ambient 文脈から派生した子文脈 (ambient が無ければ None)。"""
    parent = active_context()
    if parent is None:
        return None
    return parent.child(role=role, index=index, label=label)


__all__ = [
    "ArtifactPlan",
    "DEFAULT_DIR_NAME",
    "DISABLED",
    "ENV_VAR",
    "FALLBACK_WARNING_PREFIX",
    "GpxContext",
    "KEEP_KEYS",
    "MANIFEST_NAME",
    "ManifestEntry",
    "active_context",
    "child_context",
    "fallback_warning",
    "gpx_context",
    "group_context",
    "is_fallback_warning",
    "plan_artifact",
    "plan_output",
    "read_manifest",
    "record_artifact",
    "reject_single_keep",
    "resolve_run_dir",
    "sanitize_label",
    "series_context",
    "unlink_quietly",
    "candidate_paths",
    "claim_unique_path",
    "publish_to",
    "publish_written",
    "replace_with_retry",
    "unique_path",
    "would_save",
]
