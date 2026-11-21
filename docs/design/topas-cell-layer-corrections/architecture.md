# 設計: TOPAS 経路に電池 operando セルの層補正 (吸収・位置) を足す

**作成日**: 2026-11-03 / ブランチ: `claude/topas-battery-operando-corrections-b5d8d5`
**関連**: #249 (TOPAS operando 経路) / #54 (`absorber_layers`, GSAS の固定吸収層) / FR-318 (電気化学制約) /
M12 (`docs/design/m12-topas-backend/architecture.md`)
**参照資料**: Bruker 配布 `Battery_Operando.zip` (チュートリアル PDF・TOPAS V7 プロジェクト 10 本・
`layermacros.inc`・実データ 2 系統)。式の出所は Rowles & Buckley (2017) *J. Appl. Cryst.* **50**, 240–251
(`layermacros.inc` のコメントが式番号を引いている)。

**【信頼性レベル凡例】**: 🔵 実測・資料に依拠 / 🟡 妥当な推測 (T0 で実測して確定する) / 🔴 根拠なし推測

---

## 1. 背景と問題 🔵

電池の operando セルは、**複数の相が厚み方向の別々の層にいる**試料である。セルを透過で測る
(Bruker 参照構成: Mo 管・ビームはセル面に垂直、θ = 0° 固定の TwoTheta スキャン) と、

| 層 (ビーム上流 → 下流, パウチ) | 厚み | 相 |
|---|---|---|
| Cu 集電体 | 10 µm | Cu |
| 負極 | 46 µm | 黒鉛 / LixC12 / LiC12 / LiC6 |
| セパレータ | 20 µm | (非晶質ハンプ = 背景ピーク) |
| 正極 | 139 µm | NMC622 |
| Al 集電体 | 15 µm | Al |

各相のピークは**その層の位置**に応じて 2θ がずれ (層ごとに違う試料変位)、**その層より下流の層を
通る**ぶん角度依存の吸収を受ける。LRCS (Be 窓) セルでは Be 窓・セパレータ (0.5–0.67 mm) が加わり、
正極と負極が 0.67 mm 離れる。

現行の tsumugin はこれを表現できない:

- 試料変位は**ヒストグラムに 1 つ** (TOPAS は `displacement` 段でゼロ点 ze だけを解放する —
  `topas/flags.py` 冒頭)。相ごとに違うずれは格子定数へ流れ込む。
- 吸収は**ヒストグラムに 1 つ** (`absorption` 段 = 円筒 µR、反射は拒否) か、データ側の補正
  (`absorber_layers`, #54, GSAS のみ。全相に同じ係数) しかない。
  TOPAS 経路は `absorber_layers` を `HISTOGRAM_SPEC_FIELDS` で **refused** にしている。

Bruker のプロジェクトに記録された Rwp が補正の効きを示している (いずれも Bruker 側の記録値で、
われわれの実測ではない — §7 で再現する):

| プロジェクト | 補正あり | 補正なし / 変位なし |
|---|---|---|
| パウチ Mo 透過 (index 70) | **6.58%** | 13.63% (no corrections) |
| LRCS Mo 透過 | **6.54%** | 18.36% (no displacement) |
| LRCS Cu 反射 | **5.46%** | 8.77% (no displacement) |

補正なしでは Rwp が 2–3 倍になる。**位置補正が支配的**で (LRCS Mo は変位を外しただけで 18%)、
これは「正極と負極の格子定数が互いに逆向きの系統誤差を持つ」ことを意味する。operando の主要な
出力 (NMC の c 軸・黒鉛の段階構造の格子) がそのまま汚れる。

---

## 2. 参照資料から読み取った事実 🔵

### 2.1 Bruker プロジェクトの組み立て

- 層の厚み `t_*` (mm)・線減衰係数 `mu_*` (1/cm) は xdd 直下の `prm` (すべて `!` で固定)。
- 位置は**入射面の変位 1 つだけ**を精密化し (`sd_Be_Entry` / `sd_Cu`, 箱 ±5 mm)、他の層の位置は
  厚みの累積から**式で従属**させる:
  - 透過 (Mo): `sd_Cu = sd_Be_Entry - t_Be`, `sd_Graphite = sd_Cu - t_Cu`, … (下流ほど**小さく**)
  - 反射 (Cu): `sd_Al = sd_Be_Top + t_Be_Top`, `sd_NMC = sd_Al + t_Al`, … (深いほど**大きく**)
- 各相の `str` に、その相がいる層の補正を書く (GUI Text):
  - 透過: `Asymmetric_Transmission_Specimen_Displacement(, 90, sd_<層>)` +
    `Asymmetric_Transmission_Absorption_Correction(, 90, mu_<層>, t_<層>)` (ω = 90°)。
    µ の小さい黒鉛相は位置補正のみ。
  - 反射: 上に載る層ごとに `Symmetric_Reflection_Intensity_Correction_for_layers` (埋没層の減衰) +
    自層の `Symmetric_Reflection_Thin_Specimen_Intensity_Correction` + `Specimen_Displacement(sd_<層>)`。
- 同じ物質が 2 つの層にいるときは**相を複製**する (`Aluminum` = 正極集電体 / `Aluminum_Pouch` = 外装)。
- ゼロ点 `Zero_Error` も**同時に**精密化している (−0.011° / −0.026°)。変位とゼロ点は角度依存が
  違う (透過 ∝ sin2θ・反射 ∝ cosθ 対 定数) ので、2θ 範囲が広ければ両立する。
- 系列 (324 フレームの multi-range) では `sd_Cu` が**全フレームで同一値** (1.0216197) — 変位は
  系列の共有量。厚み・µ は固定。チュートリアルは代表フレームで決めた PO・背景・ゼロ点・
  集電体の微細構造を固定してから系列を回す手順を取る (= #276 の「系列で固定する量」と同じ形)。
- Mo 透過の参照構成では**強度補正 (前置/後置層の減衰・自層吸収) を使っていない**。
  プロファイル畳み込み (式 36) は TOPAS が自動で規格化するので強度に効かない。チュートリアルも
  「厚い層・広い 2θ 範囲では前置/後置層の吸収が必要になりうる」と書くにとどまる。

### 2.2 式 (Rowles & Buckley 2017) 🔵 (式番号は `layermacros.inc` のコメントに依拠)

記号: R = 回折計半径 Rs [mm]、s = 層の入射面の変位 [mm] (試料面の法線方向)、t = 層厚 [mm]、
µ = 線減衰係数 [1/mm] (1/cm の値 ÷ 10)、ω = 入射ビームと試料面のなす角、β = 180° − 2θ − ω
(回折ビームと試料面のなす角)。Bruker の透過構成は ω = 90° なので sin β = cos 2θ。

| 項 | 透過 (非対称, 一般の ω) | 対称反射 |
|---|---|---|
| 位置 Δ2θ [rad] | (s/R)·sin2θ / sinω (式 39) | −2(s/R)·cosθ (TOPAS `Specimen_Displacement`) 🟡符号 |
| 前置層 (自層より上流/上) の減衰 | exp(−µᵢtᵢ / sinω) (式 25) | exp(−2µᵢtᵢ / sinθ) (式 7) |
| 後置層 (自層より下流) の減衰 | exp(−µᵢtᵢ / sinβ) (式 26) | — |
| 自層の強度 | ∫₀ᵗ exp(−µz/sinω − µ(t−z)/sinβ) dz 🟡 (下記) | 1 − exp(−2µt/sinθ) (式 6) |
| 自層のプロファイル | 切断指数の畳み込み、ε ∈ [−(t/R)·sin2θ/sinω, 0] (式 36) | v1 は対象外 (参照も未使用) |

- **自層強度 (透過)** は `layermacros.inc` に非対称の形が無い (対称透過の式 24 だけ)。上の積分は
  深さ z での入射路 z/sinω・出射路 (t−z)/sinβ からの導出で、ω = 90° − θ (対称透過) で式 24 に
  定数倍を除いて一致することを T2 のテストで確かめる 🟡。
- **符号の規約** (Bruker ファイルの累積の向きと幾何から): 透過の s > 0 は**線源側** (上流へずれると
  見かけの 2θ が増える: φ ≈ 2θ + (s/R)sin2θ)、反射の s > 0 は**試料の内側** (TOPAS
  `Specimen_Displacement` の規約)。どちらも T0 で tc.exe の挙動に釘付けする。

### 2.3 参照資料の扱い

- `layermacros.inc` は Bruker がチュートリアルに同梱した第三者のマクロで、ライセンス表記が無い。
  **リポジトリへ取り込まず**、論文の式から自前で展開する (テストの参照実装としてのみローカルで使う)。
- 加えて M12 の既知の制約 (`topas/flags.py` `_apply_absorption` の docstring): **名前を受け取る
  マクロに `=name;` を渡すと `Error loading sstring_in` で落ちる**。共有 `prm` を参照させたい
  本件ではマクロを呼べず、どのみち展開形を書くしかない。
- チュートリアル PDF は "Bruker Confidential" 表記。手順の要約と数値だけを使い、本文は転載しない。

---

## 3. 方針 🔵

**「層の積み重ね」をヒストグラムの属性として宣言し、各相を層に置く。** 位置補正は自由度 1
(入射面の変位) で全相に張り、吸収補正は厚み・µ を既知の固定値として式だけで与える。

採らなかった案:

- **相ごとに独立な変位を解放する** — 自由度が相の数だけ増え、格子定数と完全に縮退する
  (ある相のピーク位置のずれを変位と格子のどちらが担うか決まらない)。層の幾何で従属させるのが
  Bruker 手順の核心であり、これが格子を救う。
- **データ側で補正する (#54 の形)** — 吸収は相ごとに違うのでデータ 1 本に掛ける係数が存在しない。
  位置補正もデータ側では表現できない。
- **`layermacros.inc` を `#include` する** — §2.3 のとおり共有 prm を渡せず、配布物にも依存する。

---

## 4. データモデル

### 4.1 新しい値オブジェクト (`autorietveld/cell_layers.py`, 中立層)

```python
@dataclass(frozen=True)
class CellLayer:
    name: str                       # "Cu", "anode", "separator", ... (INP の prm 名に使う; 一意)
    thickness_mm: float             # 単位をフィールド名に入れる (AbsorberLayer は cm — 混用事故を防ぐ)
    phases: tuple[str, ...] = ()    # この層にいる相 (PhaseSpec.name)。空 = 純吸収体 (窓・外装・電解液)
    # --- µ の基底: 次のどれか 1 つ (§4.4)。何も無い場合は「相があれば緻密体 (充填率 1)」
    #     例外は material + packing_fraction の組 (多孔質の樹脂・セパレータ) だけ
    areal_loading_mg_cm2: float | None = None  # 目付量 (集電体を除く塗工層の全質量 / 面積)。電極の推奨
    packing_fraction: float | None = None      # 充填率 (0, 1]。目付量が無いとき。1.0 の明示 = 緻密と宣言 (警告を黙らせる)
    material: str | None = None                # 相を持たない層のプリセット名 ("kapton", "be", ...)
    mu_cm: float | None = None                 # 実効線減衰係数 [1/cm] の直接指定 (逃げ道・参照との突き合わせ)
    pore_fill: str | None = None               # 空隙を満たす物質のプリセット名 (operando では通常 "lp30")。
                                               # mu_cm とは併用不可 (直接指定は充填物込みの値とみなす)
    additives: tuple[tuple[str, float], ...] = ()  # 非晶質の添加物 (化学式, 質量分率)。JSON では {"C": 0.05, "C2H2F2": 0.05}
                                                   # frozen で hashable にするため tuple (dict 既定値の共有も避ける)

@dataclass(frozen=True)
class CellLayerStack:
    # 光学系 (透過/反射) は持たない — `HistogramSpec.geometry` をそのまま使う (二重の真実源を作らない)
    layers: tuple[CellLayer, ...]   # ビーム入射側 (透過) / 表面側 (反射) から順に
    radius_mm: float                # 回折計の半径 R (必須・既定値なし; §5.3 の実装時の決定)
    incidence_deg: float = 90.0     # ω。透過のみ。Bruker 参照構成は 90
    entry_displacement_mm: float = 0.0   # 先頭層の入射面の変位 s₀ の出発値
    refine_displacement: bool = True     # False = この値で固定 (系列で固定する量)
    terms: frozenset[str] = DEFAULT_TERMS
    # {"displacement", "profile", "self_intensity", "pre_layers", "post_layers"} の部分集合
```

`HistogramSpec` に `cell_layers: CellLayerStack | None = None` を**末尾追加**する
(`to_dict`/`from_dict` 往復、null = 既定 — `_config_spec.spec_value` の規則)。

**層の位置は保存しない**: s_k = s₀ ∓ Σ_{j<k} t_j は厚みの累積から常に導出する (透過は −、反射は +)。
厚みと位置を別々に持つと食い違いうる。

### 4.2 既定の項 (`DEFAULT_TERMS`) — 案 A に決定 🔵

物理的に完全なのは 5 項すべてだが、Bruker の Mo 透過参照は `displacement` + `profile` だけを使う。

- 案 A (推奨): **既定は 5 項すべて**。強度補正を落とすと相分率 (scale) が層の位置で偏る —
  後置層の減衰 exp(−µt/cos2θ) は高角ほど効き、NMC (µt ≈ 1.9 @ 139 µm, 緻密体 µ) では無視できない。
  FR-318 (scale × 胞体積で充放電量を拘束) の入力も同じ scale である。Bruker 参照との突き合わせは
  `terms={"displacement","profile"}` を明示して行う。
- 案 B: 既定を Bruker 参照に合わせ、強度項は opt-in。

claim-oriented 原則 (「既定は反証可能なときだけ持てる」) からは A。ただし多孔質電極の実効 µ を
誤ると強度項自体が誤るので、A を採るなら §4.4 の µ の解決と §4.3 の検査が前提になる。

### 4.3 入口の検査 (精密化の前に止める)

`HistogramSpec` を TOPAS へ渡す前 (`topas.instrument.check_histogram_specs_supported` の隣) で:

| 条件 | 扱い | 理由 |
|---|---|---|
| ある相がどの層にも属さない | `TopasInputError` | 黙って無補正になり、その相だけ格子が系統的にずれる |
| ある相が 2 つの層に属する | 同上 (相を複製せよ、と案内) | 1 相 1 位置。Bruker も `Aluminum_Pouch` と複製している |
| 層の `phases` に存在しない相名 | 同上 | 綴り違いの無言 no-op (#235 の教訓) |
| 層名の重複 / 厚み ≤ 0 / µ < 0 | 同上 | prm 名の衝突・非物理 |
| µ の基底 (`areal_loading_mg_cm2`・`packing_fraction`・`material`・`mu_cm`) を 2 つ以上指定 (`material` + `packing_fraction` の組だけは可) / 充填率が (0, 1] の外 / 添加物の質量分率の和 ≥ 1 | 同上 | どれが効いたか分からない・非物理 |
| `pore_fill` を `mu_cm` と併用 / 未知のプリセット名 / 目付量から出した固体の体積分率が 1 を超える | 同上 | 充填物の二重計上・綴り違い・目付量か厚みの入力誤り |
| 相を持たず `material` も `mu_cm` も無い層 | 同上 (指定すべき欄を案内) | 組成が決まらない。既定値を置かない |
| 未知の `material` 名 | 同上 (プリセット一覧を案内) | 綴り違いの無言 no-op |
| 多相の層で相ごとの µ/ρ か結晶密度が 10% 超食い違う (`mu_cm` 指定時を除く) | 同上 (`mu_cm` か相の複製を案内) | §4.4 の「相の平均」が成り立たない |
| `cell_layers` と `absorber_layers` の併用 | 同上 | 同じ窓を 2 度吸収させる |
| `cell_layers` と `absorption` 段 (円筒 µR) の併用 | `UnsupportedStageFlagError` | 吸収モデルの二重化 |
| TOF ヒストグラム | 同上 | 角度分散の式 |
| 透過で、データの 2θ_max ≥ 180° − ω − 5° (ω = 90° なら 85°) かつ `post_layers`・`self_intensity`・`profile` のどれかを使う | `TopasInputError` (2θ 範囲を切るか ω を案内) | sin β = sin(180° − 2θ − ω) → 0 で 1/sin β が発散し、それより高角では負になる (NaN・符号反転した scale_pks) |
| 反射で `profile` 項 | 同上 | v1 未実装 (§9) |

GSAS 経路は `cell_layers` を `UnsupportedHistogramSpecError` で拒否する (`background_peaks` /
`fixed_zero_deg` と同じ扱い)。GSAS-II には相ごとの試料変位が無い。

`HISTOGRAM_SPEC_FIELDS["cell_layers"] = ("honored", ...)` を足す (足さないと
`tests/topas/test_histogram_spec_fields.py` が落ちる — 意図どおり)。

### 4.4 µ の解決 (利用者に手計算させない) 🔵 方針確定 / 🟡 数値は T0・T2 で確認

**計算はエンジンが持つ** (LLM・ラッパーには持たせない)。同じ入力から同じ µ が出ること (再現性) と、
数値を誤りやすい箇所を決定的な純関数に閉じ込めるため。③ の役目は実験ノートから目付量・厚みを拾って
欄に入れるところまで。

電極層には相が割り当てられているので、**組成と結晶密度は相の構造 (対称展開後の胞内容 × 占有率、胞体積)
から決まる**。波長はヒストグラムが持つ。利用者しか知らないのは「どれだけ詰まっているか」だけである。

純関数 `resolve_layer_mu(layer, phases, wavelength_A) -> ResolvedMu(mu_cm, source)`
(`autorietveld/cell_layers.py`) が、層ごとに次の優先なしの排他規則で解く (2 つ以上は §4.3 で拒否。
例外は `material` + `packing_fraction` の組だけ):

| 指定 | µ_eff [1/cm] | 用途 |
|---|---|---|
| `areal_loading_mg_cm2 = L` | (µ/ρ)_mix × (L / 1000) / (t_mm / 10) | 電極 (推奨)。秤量で必ず持っている数字 |
| `packing_fraction = f` | f × µ_dense(相) | 電極で目付量が無いとき。添加物は無視 (明記) |
| `material = name` (+ 任意で `packing_fraction`) | プリセット表の (組成, 密度) から。充填率があれば掛ける | 窓・外装・セパレータ・電解液 |
| `mu_cm` | そのまま | 逃げ道・Bruker 値との突き合わせ |
| 何も無く相がある | µ_dense(相) (充填率 1) | 集電体の箔 (Al・Cu) — 緻密なので既定が正しい |

- (µ/ρ)_mix = (1 − Σw_add) · (µ/ρ)_相 + Σ w_i (µ/ρ)_i。添加物の化学式は `periodictable.formula` で解く。
- **空隙の充填物** (`pore_fill`): operando セルの電極・セパレータの空隙は電解液 (LiPF6 系は P・F を含む) で満ちている。
  固体の体積分率を φ とすると µ_eff = µ_固体 + (1 − φ)·µ_fill。φ は充填率の経路では f、目付量の経路では
  (L/1000) / (ρ_mix · t_cm) (ρ_mix は相の結晶密度と添加物の密度の質量加重調和平均)。φ > 1 は §4.3 で拒否。
  電解液を別の層として書くのは、相のいない独立した層 (LRCS のセパレータ外の液溜まりなど) のときだけ。
- **多相の層** (負極の黒鉛 / LixC12 / LiC6 など): 相の質量分率は未知で、しかも充放電で変わる。
  相ごとの (µ/ρ) は同じホストのリチウム化状態なので近い — **(µ/ρ) と結晶密度 ρ の両方で相ごとの差が
  10% 以内なら、それぞれの相の単純平均を使い (順序に依らない)、µ_dense = 平均(µ/ρ) × 平均(ρ) とする。
  どちらかが超えたら拒否**する (§4.3)。黙った既定にしないための反証可能な条件。
- **電極の充填率に既定値を置かない**: 「何も無く相がある」= 充填率 1 は箔には正しいが多孔質電極には誤り
  (NMC 緻密体 135 /cm に対し充填率 ~0.6 で実効 ~80)。そこで**相があって µ の与え方が未指定で、厚みが
  30 µm を超える層**は「多孔質電極なら目付量か充填率を」と `warnings` に出す。箔は 10–20 µm、電極は 40 µm 以上
  なので厚みで分けられる (µt で分けると Cu 箔 µt ≈ 0.44 が誤って引っかかる)。閾値は T2 で確かめる 🟡。
  厚くて緻密な結晶層 (LRCS の Be 窓など、数百 µm で Be が回折する) は **`packing_fraction=1.0` を明示**して
  緻密と宣言すれば警告は出ない。明示を求めるのは、宣言の無い厚い層を黙って緻密扱いしないため。
- **operando 中の µ の変化** (Li 量で組成が変わる): 変位と同じく代表フレームで解いて系列で固定する (§6.3)。
- プリセット表 `CELL_MATERIALS` (v1): `kapton` (C22H10N2O5, 1.42)、`be` (Be, 1.85)、`pe` (C2H4, 0.94)、
  `pp` (C3H6, 0.90)、`lp30` (LiPF6 1 M in EC/DMC 1:1 相当の組成, 1.29) 🟡。各値に出典を付ける。
  パウチの Al ラミネートは多層なので表に入れず、Al 相 + 樹脂層に分けて書く (Bruker の `Aluminum_Pouch` と同じ)。
- **吸収の物理**: 既存の `mu_from_composition` は光電吸収 (f'') だけを数える。Mo 線の軽元素 (Be・C・樹脂) では
  非干渉性散乱を落とすぶん µ を過小に見積もる可能性がある。これらの層は µt が 0.01–0.1 程度なので強度への
  影響は小さいはずだが、T2 で Bruker 記録値と比べて確かめる (§7.1-4) 🟡。

---

## 5. TOPAS INP への写像 (`topas/cell_layers.py`, 純関数)

### 5.1 宣言 (xdd ごと、トップレベルの共有 `prm`)

```
prm !cl_h0_t_Cu 0.010          ' 厚み [mm] (固定)
prm !cl_h0_mu_Cu 438           ' µ [1/cm] (固定)
...
prm cl_h0_sd 1.0 min -2 max 2  ' 入射面の変位 s₀ [mm]。refine_displacement=False なら !
prm cl_h0_sd_anode = cl_h0_sd - cl_h0_t_Cu;          ' 従属 (式)
prm cl_h0_sd_cathode = cl_h0_sd_anode - cl_h0_t_anode - cl_h0_t_separator;
```

- **全部に名前を付ける** — 無名の `@` は `topas.carry` が次段へ値を持ち越せない (#218)。
- 箱は当初 ±2 mm (Rowles マクロの箱。Bruker は ±5) だったが、**#295 で透過は |s₀| ≤ max((10/280)·R·sinω, 2) mm (R = 280 で ω = 90° なら ±10 mm; 精密化は旧 ±2 mm と出発値 ±2 mm の包絡) / 反射 ±2 mm に
  分けた**。
  実データの透過 operando セルで窓の Al 箔が回折計中心から +3.4〜+3.7 mm 上流にあり (窓と電極の間に電解液の
  スペースがあるセルでは普通)、最上流の層から積み重ねを書けなかった。透過のずれは正弦定理で厳密に
  sinΔ = (s/R)·sin2θ/sinω なので、1 次式との差は x³/6 (x = s/(R sinω))。
  誤差は比 s/(R sinω) だけで決まるので s₀ の箱を ±max((10/280)·R·sinω, 2) mm にする (5e-4° 未満をテストで
  ω = 15–90°・R = 140/280/500 mm について固定。2 mm の床が効く斜入射・小半径は除く)。**s₀ だけに掛ける** —
  積み重ねの位置 (相のある層の面) で測る案も試したが、フレームの相集合や代表フレームの層の書き方で箱が
  変わり、同じ固定 s₀ がフレームによって通ったり弾かれたりした。下流の層は層厚の和だけ離れるが誤差は x³ で
  効くので、箱を 1 割越えても 1.33 倍 (7e-4° 未満; R = 280 mm・ω = 90° の 1 割 = 1 mm)。反射は #295 以前と同じく s₀ に ±2 mm。
  **精密化は旧 ±2 mm と出発値 ±2 mm の包絡に絞る** (`DISPLACEMENT_REFINE_WINDOW_MM`): s₀ は全相共通の格子の
  ずれとほぼ縮退するので、箱を広げたことで自由精密化の s₀ が ±10 mm まで漂って格子誤差を吸わないように
  (出発値 0 なら旧 ±2 mm と同一・反射の範囲も #295 以前と同一)。

### 5.2 各相の `str` (`PhaseHistogramTerms.extras`, `_phase_extras` で 1 行ずつ冪等に)

相 p が層 k にいるとき:

```
th2_offset = (cl_h0_sd_k / Rs) (Sin(2 Th) / Sin(90 Deg)) Rad;                       ' displacement
scale_pks = Exp(-(cl_h0_mu_Cu/10) cl_h0_t_Cu / Sin(90 Deg));                    ' cl:h0:pre_layers:Cu
scale_pks = Exp(-(cl_h0_mu_Al/10) cl_h0_t_Al / Sin((180 - 2 Th Rad - 90) Deg)); ' cl:h0:post_layers:Al
scale_pks = <自層の積分の閉形式>;                                                     ' self_intensity
user_defined_convolution = Exp(...); min = <−(t/R)·sin2θ/sinω を Rad で>; max 0      ' profile
```

- **行ごとに一意な目印を付ける**: `_phase_extras` (`topas/flags.py`) は目印を含む既存行を消してから 1 行足すので、
  `scale_pks` や `cl_h0_` のような共通の部分文字列を目印にすると、前置層が 2 つある相 (NMC: Cu と負極) で
  後の行が前の行を黙って消す。目印は行末のコメント `' cl:h{i}:{term}:{layer}` とし、
  `_phase_extras` へはこの文字列全体を渡す。T3 で「前置層 2 つの相に 2 行とも残る」ことと、
  同じ段を 2 度当てても行数が変わらないことをテストする。
- 展開形は Rowles マクロの中身を共有 prm 参照に置き換えたもの。自層強度の閉形式は x = µt(1/sinω − 1/sinβ)
  が 0 に近い (低角・対称に近い) とき 0/0 になるので `If(Abs(x) < 1e-6, 極限, 一般形)` で書く 🟡。
- ω は固定値なので数値で埋め込む (prm にしない)。精密化対象にするなら別 Issue。

### 5.3 T0 の実測 (tc.exe, 2026-11-03) 🔵

Cu (Fm-3m)・Mo Kα1 の合成 INP を計算のみ (`iters 0`) で回し、`Out_X_Ycalc` のピーク重心・面積を比べた。

1. `str` 内の `th2_offset` は xdd 直下の `th2_offset = ze0;` と**加算**される (ze 0.1 → +0.100°、str 0.05 →
   +0.050°、両方 → +0.150°)。
2. 同じ `str` 内の複数の `scale_pks` は**乗算**される (0.5 × 0.5 → 面積 0.25 倍、`Cos(Th)` × 0.5 も積)。
   選択配向の `PO_Spherical_Harmonics` も中身は `scale_pks = sh;` なので同じ規則に乗る。
3. `Th` 依存の `min` を持つ `user_defined_convolution` は `str` 内で通る (重心が低角へ 0.008° 動く)。
4. 式中の共有 prm の名前参照は通る (`prm cl_h0_sd_k = cl_h0_sd - 0.25;` を `th2_offset` の式から参照して
   +0.0505°、式 39 の予測 +0.0514°)。従属 prm は `.out` に**値なし**で書き戻されるので、持ち越し
   (`topas.carry`) にも解放パラメータ数 (`n_params`) にも入らない (背景 6 + scale + s₀ = 8 を実測)。
5. 正の `th2_offset` はピークを高角へ動かす。透過の s > 0 (線源側) → 高角で、Rowles 式 39 の規約どおり。
6. 参照の `multi start.INP` は GUI プロジェクトの断片 (xdd 行が無い) で単独では回せないので、代わりに同じ合成
   INP で `#include "layermacros.inc"` + マクロ呼び出し (変位・プロファイル・後置層) と本機能の展開形を比べ、
   **ycalc が完全一致** (最大相対差 0.0) することを確かめた。

**半径 R は `Rs` ではなく数値で埋める** (実装時の決定): `Rs` は `Simple_Axial_Model` (`axial_conv`) も使うので、
書き換えると層補正と無関係な非対称の意味まで変わる。そのため `CellLayerStack.radius_mm` (必須・既定値なし)
を足した — 半径を誤ると変位がそのまま格子へ流れるので、黙った既定 (TOPAS の Rs = 217.5) を使わない。

---

## 5.4 実装で確定・変更したこと (2026-11-03, T1–T5) 🔵

設計から変えた点と、実装で初めて決まった点。

- **µ は全減衰** (光電吸収 + 干渉性 + 非干渉性散乱; `atomic_cross_section_cm2`)。既存の
  `mu_from_composition` (f'' だけ) は Mo Kα の Al で 9.5%・NMC で 10% 過小で、§7.1-4 の 5% を満たさない。
  散乱を足すと Cu 442.6 (Bruker 438 / TOPAS 443.8)・Al 13.51 (13.7 / 14.2)・黒鉛 1.30 (1.3)・Be 0.50 (0.46)。
  干渉性は Waasmaier–Kirfel の f₀ を角度積分、非干渉性は Klein–Nishina × S ≈ Z − f₀²/Z (粗い近似)。
- **NMC は Bruker の固定値 135 ではなく TOPAS の `Phase_LAC_1_on_cm` 130.0 と比べる**。135 は同じプロジェクトで
  TOPAS が構造から計算した値より 4% 大きく、構造から出せない (丸めか別の出典)。本実装は 124.3 (−4.4%)。
- **強度係数の規格化**: θ に依らない定数で割り、透過の自層は層内の平均減衰 (µ → 0・t → 0 で 1)、反射の自層は
  式 6 を 2µt で割ったもの (µ → 0 で薄膜の照射体積 1/sinθ)。§7.1-1 の「t → 0 で 0」は式 6・24 の規格化での話で、
  定数倍は scale と縮退するので当てはまりは同じ。規格化を揃えると相の scale が「面積あたりの相の量」になり、
  相分率と FR-318 の入力が層の厚みで偏らない。式 24 との一致は照射面積 1/sinω を掛けて定数 2µt で確かめた。
- **値の検査は構築時の `ValueError`** (§4.3 の表のうち相の一覧に依らないもの): 層名・厚み・µ の基底の排他・
  充填率・添加物・未知のプリセット・層名の重複・相の 2 層所属・項の名前・ω・s₀ の箱。往復 spec の
  `from_dict` も同じ検査を通る。相の一覧・光学系・放射源に依る検査は `topas.cell_layers.check_cell_layer_specs`
  (`TopasInputError`)。
- 追加で拒否するもの: `pore_fill` を目付量・充填率なしで指定 (固体が緻密と読まれ充填物が効かない無言 no-op) /
  相のある層に `material` / 充填率・直接指定の層に `additives` (使われない) / 中性子で µ の直接指定が無い層
  (X 線の断面積で解くため) / `cell_layers` の無い解析の `cell_displacement` 段 / GSAS 経路の
  `cell_displacement` 段。
- 添加物のキーはプリセット名か化学式。プリセットに `carbon_black` (C, 1.9)・`pvdf` (C2H2F2, 1.78) を足した
  (空隙率 φ に添加物の密度が要るため。密度の分からない化学式の添加物と `pore_fill` の組は拒否)。
- **multistart は s₀ を振らない** — Phase B は格子と座標しか振らず ze も振らないので、「ze と同じ扱い」= 振らない。
- **系列は固定した形だけを受ける** (`insitu.engine.check_series_cell_layers`): `refine_displacement=False` かつ
  全層 `mu_cm` 直接指定。§6.3 の手順 (アンカーで決めて配る) を入口で強制する。`CellLayerStack.with_fixed` が
  アンカーの結果からその形を作る。
- **相の出入りする系列** (#289): 系列の runner はフレームごとに層の相をそのフレームの相集合へ絞る
  (`CellLayerStack.restricted_to`)。旧実装は層の相と精密化の相の完全一致を要求したため、相集合の変わる
  operando では電極層をどう書いても全フレームが止まった。綴り違いはフレームごとには「いないだけ」と区別
  できないので、系列で使いうる全相名 (`make_runner(series_phase_names=)`; ② は受け取った `phases` /
  `initial_phases` の名前) に対して作る時点で検める (`insitu.engine.check_series_layer_phases`)。
  逆向き (系列の相がどの層にも属さない) も同じ時点で止める。`restricted_to` は相の減る層の µ が直接指定で
  なければ止める (残った相から µ を解き直すと相集合で強度補正が動く)。M9 の自動同定 (`phase_id`) は
  入る相を事前に層へ書けないので ② で `cell_layers` との併用を拒否する。
- §7.1-2 の許容は 1e-8 でなく**相対 1e-4**: ピーク頂点には隣の反射の裾 (別の係数が掛かる) が相対 1e-5 ほど重なる
  (scale を 1e4 倍しても同じ値 = 丸めではない)。符号・µ・厚みの取り違えは桁で外れる (変異実証済み)。
- §7.2 の証人の**合成版**を tc.exe で回した (`tests/topas/test_cell_layers_tc.py`): Cu 箔の格子を固定して s₀ を
  解くと、0.31 mm 下流の Al 箔の格子が真値 4.0495 Å へ 2e-4 Å 以内で戻り、s₀ も真値 0.8 mm へ戻る。補正なしでは
  外れる。真のパターンは被検コードを通さず手で与えた位置で作る — 被検コードで作ると累積の符号を反転しても
  自己整合で通ってしまう (変異実証で確認)。
- **既定の項は光学系ごと** (`terms=None`): 透過は 5 項、反射は `profile` を除く 4 項。1 つの既定 (5 項) だと反射は
  既定のままで必ず拒否される (`/code-review` の指摘)。
- 実データ (T6 `.brml` リーダ・T7 Bruker 参照データの受け入れ) は本 PR に含めない (別タスク)。

---

## 6. 段・結果・系列

### 6.1 段 (`RefinementStage.flags`)

- 新フラグ **`cell_displacement`**: `cl_h{i}_sd` を解放する。`build_recipe` は `cell_layers` を持つ
  ヒストグラムがあるとき `cell` 段の直後に入れる。既存の `displacement` 段 (ゼロ点 ze) は**そのまま**残す
  (§2.1: Bruker も両方解く)。段を分けるのは stagepolicy の revert の単位を分けるため —
  変位で悪化したらゼロ点の改善まで巻き戻さない。
- `freeze_others` の keep 語彙に `cell_displacement` を足す (`FREEZE_KEEP_NAMES`)。
- **s₀ を決める基準**: s₀ と全相共通の格子のずれはほぼ縮退する (§7.2)。スタック内に格子を固定した相
  (`refine_cell=False`、通常は集電体を内部標準にする) が 1 つも無いまま `cell_displacement` 段を回すときは
  `warnings` に「s₀ が格子と縮退する — 集電体の格子を固定せよ」と出す。拒否はしない (広い 2θ 範囲なら分離できる)。
- 層厚の精密化 (Bruker も LRCS のセパレータ 0.5 → 0.67 mm を一度解いた形跡がある) は opt-in の
  別フラグ `cell_thickness: [層名...]` として v2 に回す。隣接層の相のピーク位置差だけが厚みを決めるので、
  両隣に相の無い層の厚みは決定不能 — 解放を許す条件の設計が要る。
- multistart の Phase B は `cl_h*_sd` を ze と同じ扱い (振るなら箱の内側で) にする。凍結した変位を振らない
  こと (#226 の教訓)。

### 6.2 結果

`AutoRietveldResult` に末尾追加 (既定空で後方互換):

- `hist_cell_displacement_mm: tuple[float | None, ...]` と `..._esd` (esd が取れなければ欠落。0.0 を捏造しない)
- 層ごとの導出位置は結果に入れない (厚みから再計算できる — 二重の真実源を作らない)。
- 層ごとに**解決した µ とその出どころ** (`loading` / `packing` / `material` / `direct` / `dense`) を
  `hist_cell_layer_mu: tuple[tuple[tuple[str, float, str], ...], ...]` (ヒストグラム → 層 → (名前, µ, 出どころ)) に載せる。
  µ は入力から導かれる量だが、相の構造と波長にも依存するので監査のために残す。

ledger の段記録に s₀ の前後値を載せる。

### 6.3 operando 系列 (`insitu`)

#276 の「系列で固定する量」に `cell_displacement_mm` を足す:

1. 代表フレーム (アンカー) で `refine_displacement=True` のまま回す。
2. 結果の `hist_cell_displacement_mm[0]` を `entry_displacement_mm` に入れ、`refine_displacement=False` で
   全フレームの `HistogramSpec.cell_layers` に配る (Bruker の 324 フレームが同一 `sd_Cu` なのと同じ)。
3. 並列実行 (#278) はアンカー確定後に区間へ配るので追加の配慮は不要。
4. µ もアンカーで解いた値を `mu_cm` に入れて配る (他の µ 指定は外す)。フレームごとに解き直すと、
   リチウム化で組成が変わるたびに強度補正が動き、相分率の変化と区別できなくなる。

**系列で変位を固定する仮定** — 充放電で黒鉛は c 軸方向に約 10% 膨らみ、負極層が厚くなる。
負極より下流の層の位置は数 µm 動く (46 µm × 10% ≈ 5 µm、R = 280 mm で sin2θ ≈ 0.3 なら
Δ2θ ≈ 0.0003°)。ステップ 0.02° に対して 2 桁小さいので v1 は固定で十分 🟡。

### 6.4 FR-318 との関係

FR-318 は scale × 胞体積 (`docs/design/charge-constrained-rietveld`) で充電量を拘束する。強度項が
入ると scale は「層の吸収を補正した量」になり、**拘束の入力が正しくなる方向**の変化である。
ただし既存の FR-318 結果 (補正なし) と数値が変わるので、両者を比べるときは同じ `terms` で回すこと。
同じ拘束群の相が別々の層にいる指定は物理的にありうる (正極の多相) が、通常は同じ層なので検査はしない。

---

## 7. 検証 (受け入れ条件)

### 7.1 独立な参照との一致 (CI では純関数、ローカルでは `@pytest.mark.topas`)

1. **numpy の参照実装** (`autorietveld/cell_layers.py` の `layer_offset_deg` / `layer_intensity_factor` /
   `layer_profile_kernel`): 式 6・24・25・26・39 の極限 (ω = 90° − θ で式 24、t → 0 で 0、µ → 0 で 1) を
   単体テストで押さえる。これが INP 展開形の**神託**になる。
2. **INP 展開形 ↔ numpy**: tc.exe を計算のみ (`iters 0`) で回し、相ごとの `th2_offset`・`scale_pks` を
   `Out` で書き出して numpy と 1e-8 で一致させる。
3. **INP 展開形 ↔ `layermacros.inc`**: 参照の `CustomCells PouchCell - Mo topas v7 gui multi start.INP`
   を (a) マクロを `#include` してそのまま、(b) マクロ呼び出しを本機能の展開形に置き換えて、計算のみで
   回し ycalc を比べる。マクロファイルの場所は環境変数で受け、無ければ skip (取り込まないため)。
4. **µ の解決 ↔ Bruker 記録値** (Mo Kα, 緻密体): Bruker の参照 INP は Cu 438・Al 13.7・Be 0.46・
   NMC 135・黒鉛 1.3 [1/cm] を固定値で持つ。相の構造から解いた µ_dense が Cu・Al・NMC で 5% 以内に一致すること。
   Be・黒鉛 (軽元素) は §4.4 の光電吸収のみの近似が効く側なので、差を記録して許容幅を決める 🟡。
   目付量の経路は手計算 1 例 (NMC 目付量・厚みから) と 1e-10 で一致させる。

### 7.2 実データ (Bruker 参照データ)

**正しさの主証拠は §7.1 の合成データの証人** (T5: 被検コードを通さず手で与えた位置から作った真のパターンで、
Cu 固定 → s₀ と Al の格子が真値へ戻る; 補正なしでは外れる)。実データでは真値が分からないので、
実データの受け入れ条件は「実データでも補正が期待どおりに振る舞う」ことの確認に置く (T7 で改訂, 2026-11-03):

| データ | 受け入れ条件 |
|---|---|
| パウチ Mo 透過 フレーム 0 (`terms` = Bruker 参照と同じ; Bruker の単フレームのプロジェクトはフレーム 0 — T7 で埋め込み計数から確認。当初の「index 70」は誤り) | 補正あり Rwp が補正なしより大きく下がる。絶対値の一致は求めない (下記) |
| 同上 | s₀ (出発 0) が Bruker の解 (`sd_Cu` = 1.02 mm) と整合する。**Bruker も同種の補正モデルなので独立な検証ではない** (同じ仮定の下での一致の確認) |
| 同上 | 符号・累積の向きが正しい: 片方の箔の格子を固定したとき、補正なしでは他方の箔の格子が「下流ほど大きく出る」向きにずれ、補正はそれを打ち消す向きに動かす |
| パウチ 324 フレーム系列 | アンカーで決めた s₀・µ を `CellLayerStack.with_fixed` で固定して完走する |

**パウチでは集電体の格子を証人にしない (既知の限界)**: 当初の条件「Cu を文献値に固定して Al が 4.0495 ± 0.002 Å に
戻る (役割の入れ替えも)」は T7 で**不良設定**と判断した (§7.4)。外装の Al が集電体の Al と 0.03° しか離れず分離できず、
外装 Al を足すと Al 固定の回は通るが Cu 固定の回は 3 枚の Al が縮退して決まらない。Bruker 自身のプロジェクトも
両箔を文献値に置けていない。許容幅を広げる・層厚を精密化して通すことは**しない** — 外れの原因を別のパラメータが吸い、
証人の意味が無くなる。実データでの独立な証人は、外装に Al を使わないセルか、内部標準 (Si 粉末など) を 1 層に入れた
データで取り直す (別タスク)。LRCS セルは参照の測定が zip に無く、層厚も README と Bruker のプロジェクトで食い違うので回していない。

以下は集電体の格子を証人に選んだ当初の理由 (合成データの証人と、外装に同じ物質がいないセルではそのまま成り立つ):

**証人を Al/Cu の格子にする理由**: Rwp の低下は「パラメータを足せば下がる」ので証拠として弱い。
集電体の格子は既知で、しかも上流 (Cu) と下流 (Al) に分かれているため、**符号の誤り・累積の向きの誤り
は片方を文献値から逆向きに遠ざける**。変異実証 (符号を反転・累積を逆順) でこの検査が落ちることを確かめる。

**片方を固定する理由**: 透過では s₀ の効き (∝ sin2θ) と全相共通の格子のずれ (Δ2θ ∝ tanθ) の比が
2cos²θ で、Mo の 2θ ≲ 40° では 12% しか変わらない。格子を全部自由にすると s₀ は格子に吸われてほぼ決まらず
(ze も同時に解けばなおさら)、検査が偶然通ったり落ちたりする。既知の格子を 1 つ固定して s₀ を決め、
もう 1 つを独立な証人にする。

**絶対 Rwp を Bruker と合わせない理由**: Bruker の参照は FPA (`Finger_et_al`・`axial_conv`)・Mo Kα の
衛星線 (`MoKa3.lam`)・ミラー赤道発散の 1/cosθ ローレンツ畳み込み (0.02 固定) を使い、tsumugin の TOPAS 経路
(TCHZ) と装置モデルが違う。比べられるのは同じ装置モデル内での補正の有無の差である。

### 7.4 T7 の結果 (2026-11-03) 🔵

数値と診断はベンチ [`docs/benchmark/battery-operando-cell-layers/README.md`](../../benchmark/battery-operando-cell-layers/README.md)。
要点だけ:

- Rwp は大きく下がり (代表フレームの比 0.71)、アンカーで固定した s₀・µ で 324 フレームが完走した。s₀ は出発 0 から
  Bruker の解とほぼ同じ値に来る。
- s₀ = 1.05 mm は Bruker の解 1.02 mm と整合する (同種のモデルなので独立検証ではない)。符号・累積の向きも正しい。
- **当初の集電体の格子の証人は通らない**: 補正が行き過ぎ、Cu 固定で Al は文献値の反対側へ外れる。データが好む
  Cu–Al の実効間隔は公称 (README の層厚の和) の半分程度。パウチの外装 Al が上流側にもある (分離できない) ことが疑わしく、
  外装の構成が分からない限りこの証人はパウチでは不良設定。Bruker 自身のプロジェクトも両箔を文献値に置けていない。
- **利用者の判断で受け入れ条件を改訂した** (§7.2): 主証拠は合成データの証人、実データは Rwp・s₀ の整合・向き・完走の 4 点。
  パウチの格子の証人は既知の限界として残し、許容幅の緩和や層厚の精密化で通すことはしない。

### 7.3 データの入口 (前提タスク)

参照データは Bruker 形式 (`.brml` = XML の zip、324 スキャンと DataLogger の電圧 CSV、`.raw` = RAW4.00)
で、`reference.io` は読めない (`.raw` は GSAS raw として扱われる)。**`.brml` リーダ (複数スキャン →
フレーム列 + DataLogger の時刻同期)** を別タスクで足す。RAW4.00 のバイナリは扱わない。

---

## 8. タスク分割 (Fable 主導 TDD)

| # | 内容 | 主な成果物 | 依存 |
|---|---|---|---|
| T0 ✅ | tc.exe 実測 (§5.3 の 6 項目) | 本書 §5.3 を 🔵 に更新 | — |
| T1 ✅ | `CellLayer`/`CellLayerStack` + `HistogramSpec.cell_layers` + 往復 + 入口検査 + GSAS 拒否 + `HISTOGRAM_SPEC_FIELDS` | `autorietveld/cell_layers.py`, `model.py` | — |
| T2 ✅ | numpy 参照実装 + 極限テスト + µ の解決 (`resolve_layer_mu`・`CELL_MATERIALS`・Bruker 記録値との一致 §7.1-4) | 同上 | T1 |
| T3 ✅ | INP 展開 (宣言・相ごとの extras) + golden + tc.exe 一致 (§7.1-2,3) | `topas/cell_layers.py`, `topas/engine.py` 配線 | T0, T2 |
| T4 ✅ | `cell_displacement` 段・recipe・keep 語彙・carry・結果欄・ledger・併用拒否 | `topas/flags.py`, `recipe.py`, `model.py` | T3 |
| T5 ✅ | ② 露出 (`rietveld_tools`/`insitu_tools` の JSON に `cell_layers`)・系列の固定値・③ 手順書 | `mcp/*`, `insitu/engine.py`, skills | T4 |
| T6 ✅ | `.brml` リーダ + DataLogger 同期 + ② `export_brml_frames` + ③ insitu 手順 1 | `reference/brml.py` (+ `reference/io.py` の BRML), `mcp/insitu_tools.py` | — (並行可) |
| T7 ✅ | 実データ受け入れ (§7.2, 改訂後の 4 条件) + ベンチ記録 — 4 条件とも通過。パウチの集電体の格子の証人は不良設定として既知の限界に記録 (§7.4) | `docs/benchmark/battery-operando-cell-layers/` | T5, T6 |

T6 は他と独立に進められる。② に足したら同じ PR で ③ からの到達性を確かめる (`mcp-tool-reachability` の教訓:
入力を他ツールの出力から作れないツールは ③ から届かない — `cell_layers` は利用者が書く JSON なので、
③ の手順書にパウチ/LRCS の雛形を載せる)。

---

## 9. 非目標 (v1 で見送る)

- **反射のプロファイル畳み込み** (薄層の深さ方向の広がり)。参照も使っていない。
- **層厚・ω の精密化** (§6.1)。
- **Ida の透過用 March 選択配向** (`PO_asymmetric_transmission`)。tsumugin の選択配向は球面調和で、
  固定ジオメトリでは hkl 依存の係数として同じ役を果たす。
- **GSAS 経路での実装**。GSAS-II に相ごとの試料変位が無い。
- **`absorber_layers` の TOPAS 対応**。`phases=()` の `CellLayer` が上位互換 (純吸収体) なので、
  拒否のメッセージで `cell_layers` へ案内する。
- **FPA・衛星線・ミラー発散の装置モデル** (§7.2)。Bruker と絶対 Rwp を合わせたくなったら別 Issue。

---

## 10. 決定事項 (2026-11-03)

1. **既定の項** (§4.2) → **案 A**: 5 項すべてを既定にする。Bruker 参照との突き合わせは `terms` を明示する。
2. **電極の µ** (§4.4) → エンジンが相の構造・波長から解く (§4.4)。利用者は目付量か
   充填率だけを入れ、相を持たない層はプリセット、逃げ道として `mu_cm` 直接指定を残す。LLM には計算させない。
3. **変位の箱** (§5.1) → **±2 mm** (Rowles)。T7 の実データで箱に張り付くなら見直す。
   → **#295 で見直し済み**: 透過は |s₀| ≤ max((10/280)·R·sinω, 2) mm (R = 280 で ω = 90° なら ±10 mm; 精密化は旧 ±2 mm と出発値 ±2 mm の包絡) / 反射 ±2 mm (§5.1)。
