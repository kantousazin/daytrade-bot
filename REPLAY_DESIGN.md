# REPLAY_DESIGN.md — データスキーマ／HistoricalReplay 分足前提設計

- 作成：2026-12-07（自己ループ run）。設計下書きは agy（gemini-4-carbon-high、常駐ランナー経由）に寄せ、司令塔が統合した。
- 経緯：統合パケット1本は agy の15分制限でタイムアウトしたため、前半（スキーマ〜イベントモデル）／後半（到達順序〜テスト計画）に分割して取得。両方 SUCCESS。
- 原文：前半 `~/workspace/daytrade-bot-replay-design-a-20261207/RESPONSE.md`、後半 `~/workspace/daytrade-bot-replay-design-b-20261207/RESPONSE.md`（本ファイルはその統合版）。
- 位置づけ：本設計の完了が、J-Quants分足アドオン（月5,500円）契約の前提条件（PLAN「契約タイミング：基本設計完了後・実装着手直前」）。契約自体は本人作業＝人間確認ゲート。
- 主要な設計判断（agy案・司令塔採用）：保存形式は gzip JSON Lines（標準ライブラリのみ制約と整合）、執行価格は調整前（生値）を主系とし調整済みは系列比較専用、同一分足内のストップ/利確は Stop-First（保守的既定）、曖昧トレードにはフラグを付けて記録。

---

# データスキーマ／HistoricalReplayの分足前提設計（前半）

## 1. 設計原則とスコープ

### 基本原則と確定制約
- **対象環境・資産**: フェーズ0（実資金0円・実発注なし・Linux・Python 3.12標準ライブラリのみ）、東証プライム高流動性100銘柄（ブラックリスト除外済み）、ORB（寄付きレンジブレイク）戦略。
- **取引形態の恒常制約**: コード定数 `CASH_ONLY = True` により**現物ロングのみ**を許可し、信用取引・空売りは型定義および注文バリデーション層で恒常禁止する。
- **差金決済制限の遵守**: 現物取引の差金決済禁止を構造的に担保するため、既定ルール `C-1`（**同一銘柄への同日再エントリー禁止**＝1日1銘柄最大1ラウンドトリップ：買付→売却のみ）をエンジン層で強制し、同日売却代金の同一銘柄再買付への充当を禁止する。また日次買付余力（受渡T+2営業日拘束を考慮した当日利用可能現金）を超える新規発注を拒絶する。

### 再現対象（In-Scope）と非再現対象（Out-of-Scope）
- **再現するもの**:
  - 1分足OHLCV（出来高ゼロ分欠落前提）に基づく時系列イベント進行、東証セッション構造（前場・昼休み・後場・プレクロージング・大引け板寄せ）、時間ゲート（`15:18` / `15:20` / `15:23`）。
  - `CostModel` による執行コスト（成行：不利方向へのスリッページ＋半スプレッド、指値：1ティック貫通時のみ約定・価格改善なし）および調整前実価格ベースの単元株（100株単位）・呼値整合。
- **再現しないもの**:
  - 板情報（Level 2）・歩み値（Tick）のマイクロストラクチャ（注文キュー順位、板厚による部分約定、1分足内部の正確な価格経路）。同一1分足内の高安到達順序は悲観的（保守的）規則で代替する。
  - ネットワーク遅延、証券会社APIエラー、自注文による動的マーケットインパクト、気配値のみの推移（約定不成立分はバー欠落として観測）。

### `daily_approx.py` との役割分離
- `daily_approx.py` はデータパイプライン〜バックテスター間の配線・疎通確認（スモークテスト）専用であり、日足OHLCから日中経路を仮定するためORBの優位性・出来高条件・時間ゲートの評価には一切使用しない（戦略採否や成績算出への利用禁止）。
- 戦略評価・パラメータ検証・リスク検証はすべて本設計の分足 `HistoricalReplay` のみが担う。

---

## 2. 分足データスキーマ

### 保存形式の選定理由：gzip圧縮 JSON Lines（`.jsonl.gz`）
1. **標準ライブラリ完結**: 外部依存（Parquet/Arrow等）なしで `json`・`gzip` のみで高速に読み書きでき、既存 `data_pipeline.py` のJSON運用と一貫する。
2. **十進精度の厳密保持**: 価格を文字列で保存し `Decimal` へ直結復元することで、浮動小数点誤差を排除する。
3. **部分更新と日次再生の両立**: 「1銘柄×1営業日＝1ファイル」に分割することで、2年分（約490営業日×100銘柄）でも1ファイル最大約330行（数KB）に収まり、単日リプレイ時の読み込み最小化と日次追加・訂正差し替えのアトミック化を両立する。

### ディレクトリ／ファイル構成
```text
data/cache/
├── daily/
│   ├── <5桁コード>.json              # 既存：日足（AdjFactor含む）
│   └── manifest.json                 # 既存：日足マニフェスト
└── minute/
    ├── manifest.json                 # 分足マニフェスト
    └── <5桁コード>/
        └── <YYYY-MM-DD>.jsonl.gz     # 1銘柄1営業日分の1分足（時刻昇順）
```
- 銘柄識別子は既存日足キャッシュと統一した東証5桁コード（例：`72030`）。
- 書き込み時は同一ディレクトリ内の一時ファイル（`.tmp`）へ出力後、`os.replace` でアトミックに置換する。

### 1レコードの全フィールド定義
各行は1つのJSONオブジェクトとし、読込時に既存の `MinuteBar(ts, open, high, low, close, volume)` へ変換する。

| フィールド名 | JSON型 / Python型 | 単位・形式 | 調整前/後 | 欠損表現・制約 |
| :--- | :--- | :--- | :--- | :--- |
| `code` | `str` / `str` | 5桁銘柄コード（例 `"72030"`） | — | 必須（`null` 不可、パスと一致検証） |
| `ts` | `str` / `datetime` | ISO 8601 `"YYYY-MM-DDTHH:MM:00+09:00"`（JST分精度） | — | 必須（`null` 不可）。内部表現は1分区間 `[ts, ts+1m)` の開始時刻 |
| `open` | `str` / `Decimal` | 円（JPY） | **調整前（生値）** | 必須（`null` 不可、`> 0`） |
| `high` | `str` / `Decimal` | 円（JPY） | **調整前（生値）** | 必須（`null` 不可、`>= max(open, close)`） |
| `low` | `str` / `Decimal` | 円（JPY） | **調整前（生値）** | 必須（`null` 不可、`<= min(open, close)`, `> 0`） |
| `close` | `str` / `Decimal` | 円（JPY） | **調整前（生値）** | 必須（`null` 不可、`> 0`） |
| `volume` | `int` / `int` | 株（実株数） | **調整前（生株数）** | 必須（`null` 不可、`> 0`） |
| `turnover` | `str \| null` / `Decimal \| None` | 円（売買代金） | **調整前（生値）** | 任意（API未提供時は `null`） |

- **欠損表現**:
  - 出来高ゼロの1分間は**レコード自体を出力しない**（キャッシュ層で0埋めレコードは作らない）。
  - 営業日に終日約定がなかった場合（終日売買停止等）は **0行（空）の `.jsonl.gz`** を作成し、「未取得（ファイル不在）」と明確に区別する。
  - 必須項目の `null` や `high < low` 等の不整合レコードはスキーマエラーとして当該 `(code, date)` を隔離し、暗黙補完しない。
- **未確認（契約直後の実データ確認事項）**: 元APIの正確なフィールド名、`turnover` 提供有無、`ts` ラベルがバー開始時刻か終了時刻か、収録境界（過去2年の正確な起算日定義）。

### マニフェスト（`data/cache/minute/manifest.json`）
- **データ版**: 提供元は訂正時に上書き差し替え（版管理なし）のため、利用者側で `schema_version`、各 `(code, date)` ファイルの `sha256`・`fetched_at`・`record_count`、および全ファイルのハッシュを集約した `dataset_digest` を記録し、バックテスト再現性のデータ版識別子とする。
- **取得範囲**: ユニバース100銘柄リスト、全体および銘柄別の `start_date` / `end_date`、取得済み営業日数、未取得営業日リスト。
- **欠損率**: 1営業日あたりの標準最大バー数（326本：前場150＋後場175＋大引け1 ※前場11:30板寄せ別収録時は327本）に対する未収録バー比率 `missing_bar_ratio` を、全体・銘柄別・営業日別・寄付き15分間（`09:00`–`09:14`）別に保持し、終日0バー日数を別計上する。
- **AdjFactor適用状況**: 分足キャッシュ自体は恒常的に `price_adjustment: "UNADJUSTED"` と記録し、突合済み日足マニフェストの `daily_manifest_digest`、突合完了最終日 `adj_factor_verified_until`、期間内の非 `1.0` 係数検出日リストを保持する（分足キャッシュ自体の書き換え調整は行わない）。

### 冪等な再取得とキャッシュ再利用の規則
- **再利用原則**: `(code, date)` ファイルが存在し `manifest.json` の `sha256` と一致する場合は再取得をスキップする。途中中断時は完了分のみマニフェスト保存（またはファイル走査から再構築）し、再実行で未取得分のみ再開する。
- **レート制限（60回/分）下の取得戦略**: トークンバケット（安全上限55回/分）で制御する。日次更新および複数銘柄共通の未取得日は `date` 指定（1リクエスト全銘柄取得→対象100銘柄を抽出保存）を優先し、少数銘柄の個別欠落補完のみ銘柄指定リクエストを使う。
- **訂正差し替え対応**: 直近 $N$ 営業日（既定5営業日）または明示指定期間の `--force-refresh` 実行時は再取得を行い、`sha256` 変化時のみファイルを置換して `dataset_digest` と差し替えログを更新する。
- **未確認（契約直後の実データ確認事項）**: 1リクエストあたりの取得期間上限・ページネーション仕様、上場廃止銘柄の保持有無（サバイバーシップバイアス影響）、解約後の保存データ利用可否。

---

## 3. セッション・時刻モデル

### 時刻表現と東証セッション構造
全時刻は `ZoneInfo("Asia/Tokyo")` 付きのJSTとする。バー `ts = HH:MM` は区間 `[HH:MM:00, HH:MM:59.999]` の約定を集約し、時刻 `HH:MM + 1分`（確定時刻 $T$）で観測可能となるモデルに統一する。

| セッション区分 | 時間帯（JST） | 収録バー `ts` | リプレイ上の扱い |
| :--- | :--- | :--- | :--- |
| **前場ザラバ** | `09:00:00`–`11:30:00` | `09:00`–`11:29`（`11:30`※） | `09:00` 寄付き板寄せから開始。寄り遅れ時は初値成立までバー欠落 |
| **昼休み** | `11:30:00`–`12:30:00` | なし | ポジション・有効な決済注文（ストップ/利確）を後場へ継続。`12:30` 寄付きギャップは `12:30` バー `open` で評価 |
| **後場ザラバ** | `12:30:00`–`15:25:00` | `12:30`–`15:24` | ザラバ最終バーは `15:24`。時間ゲートはすべてこの区間内で作動 |
| **プレ・クロージング** | `15:25:00`–`15:30:00` | なし（約定なし） | 仕様通り `15:25`–`15:29` のバーは存在しない（`15:24` の次は `15:30`） |
| **大引け板寄せ** | `15:30:00` | `15:30` | クロージング・オークション約定を収録 |

- ※前引け板寄せが `11:30` 独立バーとして収録されるか `11:29` に含まれるかは **未確認（契約直後の実データ確認事項）**（独立収録時は前場最終バーとして処理）。

### 時間ゲート（`15:18` / `15:20` / `15:23`）の厳密定義
- **`15:18` 新規停止（確定時刻 $T = \text{15:18:00}$、`15:17` バー処理完了時）**:
  - 未約定の新規買い注文をすべて即時キャンセルし、以降の新規シグナル判定・新規発注を遮断する。
  - 新規エントリー発注が可能な最終タイミングは $T = \text{15:17:00}$（`15:16` バー確定時）、新規約定が成立し得る最終バーは `ts = 15:17` となる。
- **`15:20` 強制決済（確定時刻 $T = \text{15:20:00}$、`15:19` バー処理完了時）**:
  - 残存する全保有ポジションについて、既存の利確・ストップ注文をキャンセルし、次区間以降（`ts >= 15:20`）対象の**成行売り強制決済注文**を発行する。
- **`15:23` ノーポジ確認（確定時刻 $T = \text{15:23:00}$、`15:22` バー処理完了時）**:
  - 全銘柄で保有株数＝0 かつ未約定注文＝0 を検証する。`15:20`〜`15:22` の連続バー欠落により未決済ポジションが残存している場合は、異常イベント `FORCED_EXIT_DELAYED` を記録した上で強制決済注文を継続する。

### 大引け `15:30` バーの扱い
- **通常時**: `15:20` 強制決済によりザラバ内で全決済済みのため、発注・約定処理は行わず、当日終値・日次出来高の確定記録としてのみ受理する。
- **異常フォールバック時**: `15:20`〜`15:24` が全欠落してザラバ内に約定できなかった強制決済注文が残存している場合に限り、`15:30` バーの `open`（板寄せ単一約定値、保守的評価として `CostModel` の成行コスト適用を既定とし設定切替可）で最終決済する。`15:30` バーも欠落した場合は当日決済不能（`OVERNIGHT_ANOMALY`）として異常隔離する。

---

## 4. 欠損バー前提の処理規則

### 欠落を出来高0で埋める／埋めないの使い分け
- **0埋めしない（合成バー生成禁止）**: キャッシュ保存、約定判定、ストップ/利確判定、ブレイク判定。実取引のない分に前値平坦バー（`O=H=L=C=prev_close, V=0`）を合成すると、流動性ゼロの銘柄で成行注文やストップ注文が架空約定する楽観バイアスが生じるため厳禁とする。
- **出来高0・時間経過ありとして扱う**: 平均出来高の分母計算および固定時間窓の境界判定。バー本数ベースではなく**壁時計（Wall-clock）の経過分数ベース**に統一する。

### 各処理の定義
1. **レンジ計測（寄付き15分：`range_minutes=15`）**:
   - 現行 `strategy_orb.py` の「15本揃わないと `None`」を改め、時刻区間 `[09:00, 09:15)`（`ts` が `09:00`〜`09:14`、確定時刻 `09:15:00`）内の実在バー集合 $B_{\text{OR}}$ から `or_high = max(b.high)`, `or_low = min(b.low)`, `or_width = or_high - or_low` を算出する。後述の取引対象外条件に該当しない限り、一部欠損があってもレンジ成立とする。
2. **出来高平均（基準出来高 `avg_volume`）**:
   - 欠落分を出来高 `0` として時間窓のカレンダー分数で除算する。寄付きレンジ基準では `avg_volume = sum(b.volume for b in B_OR) / Decimal(range_minutes)`（実在バー数 `len(B_OR)` では割らない）。任意 $W$ 分窓でも同様に「昼休みを除く営業分数 $W$」を分母とする。
3. **ブレイク判定**:
   - 実在バーが到着した分のみ判定する（欠落分は不成立）。`09:15 <= ts <= 15:16` の実在バー `b` において、`b.close > or_high` かつ `b.volume >= avg_volume * Decimal(str(volume_multiplier))`（`1.5`）を満たした時点でロングシグナルを発火する。初期ストップ価格は `or_high - Decimal(str(stop_fraction)) * or_width`（`0.5`）。
4. **リサンプリング（上位足生成）**:
   - 前場 `09:00`・後場 `12:30` を起点とする半開区間 `[T_start, T_end)` 内の実在バーのみで `open=先頭.open`, `high=max`, `low=min`, `close=末尾.close`, `volume=sum` を計算する（`15:30` バーはザラバ足に混ぜず分離）。区間内が全欠落の場合は上位足も欠損（未生成）とする。
5. **`15:20` 強制決済価格**:
   - `ts >= 15:20` で**最初に出現する実在バーの `open`** に `CostModel`（成行売りコスト）を適用して約定させる（`15:20` → `15:21`..`15:24` → 最終フォールバック `15:30`）。`15:19` 以前の過去 `close` でのみなし約定は禁止する。

### その日を当該銘柄の取引対象外（スキップ）にする条件
1. **寄り遅れ・極端な低流動性**: `09:00` バー欠落（特別気配等による寄り遅れ。許容遅延分数はパラメータ化、既定0分＝`09:00` 必須）、または寄付きレンジ `[09:00, 09:15)` 内の実在バー数が下限閾値 `min_or_bars`（既定10本）未満の日。
2. **レンジ不成立**: `or_width <= 0`（高安同値）または `avg_volume <= 0`。
3. **データ不備・コーポレートアクション除外**: 当日の日足/`AdjFactor` 欠損、分足スキーマ異常隔離日、または設定で分割・併合権利落ち日スキップを有効化した日。
4. **同日再エントリー禁止（`C-1`）**: 当日すでに当該銘柄で新規注文が約定済みの日。

---

## 5. 価格調整

### 基本方針：執行は「調整前（生値）」主系、系列比較のみ「当日基準Point-in-Time換算」
- 同日完結のデイトレードでは、当時の実際の呼値刻み（ティックサイズ）、単元株数（100株単位）、必要買付資金を正確に再現するため、**リプレイ中の注文価格・株数・`CostModel`（1ティック貫通・スプレッド）・実現損益はすべて調整前（生値・生株数）で計算する**。
- **未確認（契約直後の実データ確認事項）**: 日足 `AdjFactor` の定義詳細（最新日 `1.0` の累積係数か日次比率か、乗算/除算の向き、権利落ち日当日の配信タイミング）、および呼値テーブル区分（TOPIX100対象銘柄の刻み適用等）のデータ有無。

### 日足 `AdjFactor` による換算方法
- ローダー層で日足 `AdjFactor` を「最新基準日＝`1.0` とする各営業日 $d$ の累積価格乗数 $F(c, d)$（`Decimal`）」へ正規化する。
- 任意の基準日 $d_{\text{ref}}$ スケールへ営業日 $d$ の分足を換算する式（日跨ぎの補助指標や過去平均出来高参照時のみ使用）：
  - 相対係数 $r = F(c, d) / F(c, d_{\text{ref}})$
  - 換算価格 $P_{\text{adj}} = P_{\text{raw}} \times r$、換算出来高 $V_{\text{adj}} = V_{\text{raw}} / r$（売買代金不変）。
- リプレイ中の営業日 $d_{\text{today}}$ から過去日を参照する場合は、未来の係数を使わず必ず **$d_{\text{ref}} = d_{\text{today}}$（判定当日基準）** で過去側のみを換算する。

### 分割・併合発生日（権利落ち日）の扱い
- 東証の分割・併合は営業日境界（権利落ち日の `09:00` 寄付き）で切り替わり、日中に `AdjFactor` が変化することはないため、当日分足のみで完結するORB計測・執行は権利落ち日当日も生値のまま整合する。
- ただし権利落ち日（$F(c, d_{\text{today}}) \neq F(c, d_{\text{prev}})$）は基準値段変更に伴う気配・出来高の非連続が生じるため、マニフェストおよび日次コンテキストに `is_corporate_action_day` フラグを立て、設定（既定：`True` 推奨）により当日を取引対象外にできる構造とする。

### 調整を跨ぐ損益計算の注意
- **通常時（同日決済）**: 買値と売値が同一営業日・同一 `AdjFactor` 下にあるため、生値ベースの $(P_{\text{exit,raw}} - P_{\text{entry,raw}}) \times Q_{\text{raw}} - \text{Cost}$ が真の円建て実現損益およびリターン率に一致する。丸め誤差と単元株数の歪みを防ぐため、損益計算に調整後価格は使用しない。
- **異常持越し時（`OVERNIGHT_ANOMALY` が権利落ち日を跨いだ場合）**: 生値差分のままだと分割・併合比率分の虚偽損益が発生するため、翌営業日の評価株数を $Q_{\text{raw}} \times (F(c, d_{\text{prev}}) / F(c, d_{\text{next}}))$ で補正して参考損益を別枠記録し、通常の戦略成績統計からは除外する。

---

## 6. HistoricalReplayのイベントモデル

### イベント種別と同一時刻内の処理順序
リプレイ時計は営業日の各分確定時刻 $T \in \{\text{09:01}, \dots, \text{11:30}(\text{or } \text{11:31}), \text{12:31}, \dots, \text{15:25}, \text{15:31}\}$ を昇順に進行する。時刻 $T$ は直前1分区間 $[T-1\text{m}, T)$（`ts = T - 1m`）の完了時刻を表す。

**因果律の鉄則**: 1つのトレードのライフサイクルは「バー到着($t$) → シグナル判定($t$) → 発注($t$ 完了時) → 次バー到着($t+1$) → 約定判定($t+1$) → ストップ/利確判定($t+1\dots$) → 強制決済(`15:20`)」と進行する。同一時刻 $T$ 内では**「前時点までに発注済みの注文の執行」を先に解決し、「当時刻 $T$ の観測に基づく発注」は必ず次バー（`ts >= T`）以降に回す**ことで、同一バー終値を見て同一バー始値で約定する未来参照を排除する。

同一確定時刻 $T$ における厳密な処理順序は以下の6段階とする：

1. **`BAR_ARRIVAL`（バー到着）**: `ts = T - 1m` の実在バーを全銘柄分ロードし、内部時計を $T$ に更新する（欠落銘柄はバーなし・時計更新のみ）。
2. **`ORDER_FILL`（既存有効注文の約定判定）**: `effective_from <= T - 1m` を満たす発注済み注文（新規買い注文・強制決済注文）のみを、実在する `ts = T - 1m` バーのOHLC＋`CostModel` で約定判定する（成行は `open`、指値は1ティック貫通時のみ指定価格で約定。バー欠落銘柄は約定せず注文継続）。
3. **`STOP_TP_EVAL`（ストップ/利確判定）**: 既存保有ポジションおよび段階2で新規約定したポジションのストップ・利確注文を `ts = T - 1m` バーのOHLCで判定する。
   - **悲観的優先規則**: 同一1分足内でストップ価格と利確価格の双方に到達し得る場合は、常に**ストップロスを優先約定**させる。ストップ価格を `open` が下方にギャップ貫通（`open <= stop_price`）している場合は `open`（＋成行売り `CostModel`）で約定させる。
4. **`TIME_GATE` / `FORCED_EXIT`（時間ゲート・強制決済発注）**:
   - $T \ge \text{15:18:00}$：未約定の新規買い注文を全キャンセルし、新規シグナル・新規発注ゲートを閉鎖。
   - $T \ge \text{15:20:00}$：残存ポジションのストップ/利確注文をキャンセルし、`effective_from = T`（対象バー `ts >= 15:20`）の成行売り強制決済注文を発行（発行済み未約定分は継続）。
   - $T = \text{15:23:00}$：ノーポジ・未約定ゼロを検査し、残存時は `FORCED_EXIT_DELAYED` を記録。
5. **`SIGNAL_EVAL`（シグナル判定）**:
   - $T < \text{15:18:00}$ の場合のみ、時刻 $T$ までに確定したバー（`ts <= T - 1m`）のみを公開する読み取り専用ビューを戦略に渡し、`T = 09:15:00` で寄付きレンジ確定、`09:16:00 <= T <= 15:17:00` でブレイクシグナルを評価する。
6. **`ORDER_SUBMIT`（新規発注）**:
   - 複数銘柄同時発火時は決定論的順序（出来高倍率 `volume / avg_volume` 降順 → 5桁コード昇順）で評価し、`CASH_ONLY`（ロング限定）・100株単位・`C-1`（同日未エントリー）・当日買付余力を検証した上で、`effective_from = T` を刻印して注文キューへ登録する。

### 未来参照リークを構造的に防ぐインターフェース
戦略コードから生データ配列・ファイルシステム・未来時刻へのアクセス手段を型レベルで遮断する（Python 3.12標準ライブラリ構成）。

```python
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Protocol

CASH_ONLY: bool = True  # 恒常制約：変更・無効化禁止

class OrderSide(Enum):
    BUY = "BUY"    # 現物新規買のみ
    SELL = "SELL"  # 保有現物の決済売のみ（空売り不可）

class OrderType(Enum):
    MARKET = "MARKET"
    LIMIT = "LIMIT"
    STOP = "STOP"

@dataclass(frozen=True, slots=True)
class MinuteBar:
    ts: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int

@dataclass(frozen=True, slots=True)
class OrderIntent:
    code: str
    side: OrderSide
    order_type: OrderType
    qty: int                          # 100株単位
    limit_or_stop_price: Decimal | None = None
    attached_stop_price: Decimal | None = None
    attached_tp_price: Decimal | None = None
    # 約定時刻・約定価格・effective_from は戦略側から指定不可

class PointInTimeMarketView(Protocol):
    @property
    def current_time(self) -> datetime: ...  # 確定時刻 T
    @property
    def trading_date(self) -> date: ...

    def intraday_bars(self, code: str) -> tuple[MinuteBar, ...]:
        """当日 ts + 1min <= current_time を満たす確定済み実在バーのみをイミュータブル返却（未来引数なし）"""
        ...

    def prev_daily_adj_ratio(self, code: str, lookback_days: int) -> tuple[Decimal, ...]:
        """前営業日以前の日足情報のみ当日基準で返却（当日日足OHLCVは15:30まで非公開）"""
        ...

class IntradayStrategy(Protocol):
    def on_bar_close(self, view: PointInTimeMarketView) -> list[OrderIntent]: ...
```

- **構造的保証**:
  1. `PointInTimeMarketView` はエンジンが時刻 $T$ ごとにスライス境界を更新するプロキシであり、未来バーを取得するメソッドや任意時刻クエリ引数を持たない。また当日日足（当日高値・終値等）は一切公開しない。
  2. `OrderIntent` には約定価格や有効開始時刻フィールドを持たせず、エンジン受理時に内部注文へ `effective_from = view.current_time` を強制付与する。約定エンジンは `bar.ts < order.effective_from` の照合で `AssertionError` を送出する。
  3. 注文受理ゲートで `CASH_ONLY`（`SELL` 数量 $\le$ 現在保有株数）、`C-1`（当日約定履歴銘柄の `BUY` 拒否）、および同日売却代金の同一銘柄再充当禁止を一元強制し、戦略実装のバグによる制約違反と差金決済を防止する。


---

# データスキーマ／HistoricalReplay 分足前提設計（後半）

## 1. 同一1分足内でのストップ/利確の到達順序の曖昧さへの対処

### 保守的既定（Stop-First）と根拠
現物ロング保有中、同一1分足バー $t$ 内でストップ条件（`bar.low <= stop_price`）と利確条件（既存 `CostModel` 踏襲の1ティック貫通：`bar.high >= target_price + 1tick`）を同時に満たした場合、**無条件でストップ（損切り）先着として約定処理し、利確指値はOCO失効**とする。
- **約定基準価格（`exit_ref`）**：寄付きギャップダウン（`bar.open <= stop_price`）時は `bar.open`、ザラ場到達時は `stop_price` を基準価格とし、成行不利コストを適用する。エントリー成立バー $t_{\text{entry}}$ と同一バー内の下ヒゲでもストップ判定を有効化する。
- **根拠**：陽線/陰線や始値距離による順序推定はヒゲ往復で楽観バイアスを生む。最悪順序でもG1基準（PF≧1.25、最大DD<8%）を通過できる戦略のみを残し、赤チーム監査での楽観リーク指摘（BLOCKER）を排除する。

### 歩み値ティックCSVで検証できる範囲とできない範囲
- **検証できる範囲**
  - ストップ到達価格（`price <= stop_price`）の初出時刻 $\tau_S$ と、利確貫通価格（`price >= target_price + 1tick`）の初出時刻 $\tau_T$ が **異なるタイムスタンプ（$\tau_S \neq \tau_T$）** である場合の先後関係。
  - ストップ発火直後の実約定価格推移（急落時の価格飛び幅の参考値）。
- **検証できない範囲**
  - **同一タイムスタンプ内の先後順序**：同一時刻・同一値段が1レコードに集約されており、時刻粒度未満で複数価格が約定した場合の正確なマイクロ秒順序は復元不能（同一時刻衝突時はStop-First維持）。
  - **板・気配・売買方向依存の約定実態**：気配値・板厚・売買方向フラグがないため、逆指値成行が叩いた実効Bid位置や、指値タッチ時のQueue消化可否は原理的に検証不能。

### 曖昧なトレードへのフラグ付け
- `ReplayTrade` に `ambiguity: AmbiguityFlag`（`NONE` / `BOTH_HIT_STOP_ASSUMED` / `ENTRY_BAR_STOP_HIT` / `RESOLVED_BY_TICK`）を持たせる。
- 集計時に曖昧トレード比率（`ambiguous_trades / total_trades`）と「TP-First仮定時とのPF・純益差分」を診断出力する。通常ランは分足のみで高速実行し、曖昧比率が高い場合の監査時のみ該当営業日・該当銘柄の歩み値gzip CSVをオンデマンド照合する。

---

## 2. 遅延・Queue位置モデル

### 分足OHLCVだけでは再現できない要素
1. **検知〜発注〜東証到達の通信・処理遅延**（ORBブレイク瞬間の板薄化・急騰による約定滑り）。
2. **指値Queue位置（時間優先順位）と分割約定**（板残量に対する自注文の並び順、タッチ約定の成否）。
3. **逆指値発火時の瞬間的スプレッド拡大**（急落時のBid後退・板抜け）。
4. **出来高ゼロ欠落バー中の気配推移**（約定なしのまま気配値だけが移動する現象）。

### フェーズ0の保守的近似とフェーズ1 Paperでの差し替え切り分け
- **シグナル確定**：バー $t$ の終値（Close）確定後にのみ戦略へバーを渡しシグナルを確定する（バー途中の高値先読み禁止）。
- **エントリー執行**：バー $t$ 確定シグナルは **次バー $t+1$ 以降** で約定判定する。$t+1$ が出来高ゼロで欠落している場合、次の実在バー $t+m$ の `open` まで約定を遅延させる（ただし `RiskConfig` の `15:18` 新規停止時刻以降に到達した場合は未約定失効）。
- **コスト・指値約定（既存 `CostModel` 踏襲）**：
  - 成行（エントリー／ストップ／15:20強制決済）：基準価格から不利方向へ `slippage_ticks` ティック ＋ `spread / 2`（`cost_multiplier` 乗算）。
  - 指値（利確等）：**1ティック貫通時のみ約定・価格改善なし**（Queue最後尾相当の保守近似）。

| モデル要素 | フェーズ0（分足リプレイ保守近似） | フェーズ1 Paper（実測・差し替え対象） |
| :--- | :--- | :--- |
| シグナル〜発注遅延 | 1分足終値確定後 → 次実在バー始値執行 | リアルタイム歩み値/板検知 ＋ 実測通信・処理遅延（ms） |
| `spread` | 呼値最小単位ベースの保守的見積り（実データの気配欠落のため） | 発注瞬間の実測 `Ask - Bid` 分布（時間帯・流動性階層別） |
| `slippage_ticks` | `CostConfig` 固定値（既定 `2` × `cost_multiplier`） | ORB時間帯（9:00〜9:30）の発注時気配 vs 板厚加重仮想約定価格の実測差分 |
| 指値Queue消化 | 1ティック貫通必須・価格改善なし | 指値到達後の累計約定出来高 vs 発注時板厚によるQueue消化モデル |

---

## 3. IS/OOS分離とコスト2倍モード

### IS/OOS分割の既定案（収録2年・約490営業日前提）
- **境界設定**：時系列順の単一ハードスプリットとし、**前半60%をIS（約294営業日）、後半40%をOOS（約196営業日）** とする（営業日単位で切断するためポジション跨ぎなし）。
  - **根拠**：ISに四季を一巡する1年超を確保して季節性偏りを抑えつつ、OOS約196営業日でG1必須条件「OOS 150往復以上」（約0.77往復/営業日以上）を統計的に検証可能なサンプル数を確保する。
  - **OOS封印規則**：パラメータ探索および連立条件の $\alpha_{\text{stop}}$ 算出はIS区間のみで完結・ロックし、OOS区間はG1ゲート判定ラン以外での参照を禁止する。
- **ウォークフォワード（WFO）の採否**：**フェーズ0では不採用**。
  - **根拠**：2年分を複数窓に細分化すると1窓あたりの取引数が減少し「単一固定パラメータでのOOS 150往復以上」の判定および再最適化リーク監査が複雑化するため。代替としてOOSを前半/後半（各約98営業日）に二等分したサブ期間損益の偏り診断のみレポート出力する。

### コスト2倍モードの切替
- 既存 `CostConfig.cost_multiplier`（標準 `1`、G1ストレステスト時 `2`）を `CostModel` へ注入し、**リプレイ・戦略コードの分岐ゼロ**で切り替える。
- `cost_multiplier=2` 時は成行の不利スリッページ・半スプレッド（および `commission > 0` 時の手数料）をすべて2倍課金し、OOS区間で `純益 > 0` かつ `PF >= 1.10` を機械判定する（指値の1ティック貫通条件は執行成立条件のため不変）。

### パラメータ感度 ±20% との接続
- `OrbParams` の主要3変数 `range_minutes`（基準15 → `12, 15, 18` ※整数丸め）、`volume_multiplier`（基準1.5 → `1.2, 1.5, 1.8`）、`stop_fraction`（基準0.5 → `0.4, 0.5, 0.6`）を対象とする。
- ISでロックした基準値と $P_{\max}$ を固定したまま、OOS区間（`cost_multiplier=1`）で **直積27パターン（$3^3$、最低要件として各変数単独OAT 6パターンを含む）** を同一エンジンで一括実行する。全パターンで `純益 > 0` かつ `PF >= 1.10` を満たさない場合は過学習ピークとみなしG1 FAILとする。

---

## 4. G1数理連立条件との接続

### 連立パラメータとサブユニバース（$P \le P_{\max}$ が20銘柄以上）の強制
1. **IS区間での確定とOOSへの固定引き継ぎ**：
   - 事前設定値 $(C_2,\ k \ge 6,\ N_{\text{pos}} \ge 2)$ から $R_{\text{trade}} = \min(0.005 \times C_2,\ 15000 / k)$ を確定する。
   - **IS区間**の全エントリーシグナルにおけるストップ幅比率 $\frac{\text{entry\_ref} - \text{stop\_ref}}{\text{entry\_ref}}$ の **75パーセンタイル** として $\alpha_{\text{stop}}$ を確定し、OOS区間でもこの固定値を変更せず使用する（OOSからの再計算は未来リークのため禁止）。
   - $P_{\max} = \min\left(\frac{R_{\text{trade}}}{100 \times \alpha_{\text{stop}}},\ \frac{C_2}{100 \times N_{\text{pos}}}\right)$ を確定し、連立不等式が成立しない設定はその場で検証失敗とする。
2. **日次サブユニバース抽出**：
   - 各営業日の前営業日終値（初日は寄付き始値）で東証プライム100銘柄から $P \le P_{\max}$ を満たす銘柄を抽出し、その日の監視対象サブユニバースとする（当日終値による抽出は未来参照のため禁止）。
   - 抽出数が **20銘柄未満** となった営業日は連立条件違反（`SUBUNIVERSE_SHORTAGE`）を記録し、G1ゲート不成立として検知する。

### 100株最小単元と $R_{\text{trade}}$ の注文時強制
- 発注株数 `qty` は **100の正整数倍（`100 * m`）のみ** とし、単元未満株（1〜99株）は生成しない。
- シグナル発生時、1単元（100株）あたりの往復想定コスト込み最大損失額 $L_{100} = 100 \times ((\text{entry\_est} - \text{stop\_price}) + \text{roundtrip\_cost\_per\_share})$ を算出する。
- $\text{qty} = \min\left(\lfloor R_{\text{trade}} / L_{100} \rfloor,\ \lfloor \text{available\_cash} / (100 \times \text{entry\_est}) \rfloor\right) \times 100$ とする。
- $\alpha_{\text{stop}}$（75%点）を超える広レンジ日等で $L_{100} > R_{\text{trade}}$ または現金不足により `qty == 0` となった場合、ストップ幅を人為的に縮めず **`REJECTED_RISK_OR_CASH` として発注を見送る**。同時保有銘柄数が $N_{\text{pos}}$ に達している場合も新規発注を拒否する。

### 現物限定（`CASH_ONLY`）・差金決済制限（C-1）・時刻ガードの強制
- **現物限定・空売り恒常禁止**：`CASH_ONLY = True` 定数の下、新規注文は `BUY` のみ受付。新規 `SELL` や保有数量超過の `SELL` が要求された場合は黙殺せず `CashOnlyViolationError` を送出して即座に異常終了させる。
- **差金決済制限（C-1：同一銘柄同日再エントリー禁止）**：
  - `DayPortfolioState` が日次リセット集合 `entered_symbols_today: set[str]` を保持し、新規買い約定時点で銘柄コードを登録する。
  - 当日中に決済完了した銘柄から再度買いシグナルが出ても、`symbol in entered_symbols_today` で **`REJECTED_SAME_DAY_REENTRY`** として強制拒否する。
  - **別銘柄への同日資金再利用**：売却約定時の純手取額（コスト控除後）は即座に `available_cash` へ加算する。上記ガードにより同一銘柄には再投入されず、当日未取引の別銘柄（`symbol not in entered_symbols_today`）の現物買いにのみ充当される。
- **引け前時刻ガード（`RiskConfig` 強制）**：
  - `15:18` 以降：新規買い注文の発行および未約定エントリー注文をすべて拒否・失効。
  - `15:20`：全保有ポジションに対し強制成行決済を発行（`15:20` バー欠落時は直後の実在バー、最遅でも `15:30` 大引けバーの `open`/`close` で強制執行）。
  - `15:23`（および日次終了時）：残存ポジションが1株でもあれば監査エラー（`EODPositionLeakError` / 未決済フラグ）を記録する（`15:20`〜`15:22` 全欠落で `15:30` 約定にフォールバックしたケースは `FORCED_AT_CLOSING_AUCTION` として区別記録）。

---

## 5. Pythonインターフェース案

標準ライブラリのみ（Python 3.12）で既存 `config.py` / `backtester.py` / `strategy_orb.py` に無改修または最小接続で統合するモジュール構成案を示す。

- `data_loader.py`：分足ストリーム供給・歩み値gzip CSVの該当銘柄/日付オンデマンド抽出
- `replay.py`：逐次イベントループ、`CASH_ONLY` / C-1 / $R_{\text{trade}}$ / `RiskConfig` ガード、注文約定判定
- `g1_runner.py`：IS/OOS分割、$\alpha_{\text{stop}}$・$P_{\max}$ ロック、コスト2倍切替、±20%感度一括評価

```python
# replay.py（設計シグネチャ案）
from dataclasses import dataclass, field
from datetime import date, time
from enum import StrEnum
from typing import Final, Iterable, Mapping, Protocol, Sequence

from backtester import Bar, CostModel, TradeInput
from config import CostConfig, RiskConfig
from strategy_orb import MinuteBar, OrbParams

CASH_ONLY: Final[bool] = True  # 恒常不変：信用・空売り禁止
LOT_SIZE: Final[int] = 100


class AmbiguityFlag(StrEnum):
    NONE = "none"
    BOTH_HIT_STOP_ASSUMED = "both_hit_stop_assumed"
    ENTRY_BAR_STOP_HIT = "entry_bar_stop_hit"
    RESOLVED_BY_TICK = "resolved_by_tick"


class ExitReason(StrEnum):
    STOP_LOSS = "stop_loss"
    TAKE_PROFIT = "take_profit"
    FORCE_CLOSE_1520 = "force_close_1520"
    FORCE_CLOSE_1530_FALLBACK = "force_close_1530_fallback"


class RejectReason(StrEnum):
    SAME_DAY_REENTRY_C1 = "same_day_reentry_c1"
    RISK_OVER_R_TRADE = "risk_over_r_trade"
    INSUFFICIENT_CASH = "insufficient_cash"
    MAX_POSITIONS_REACHED = "max_positions_reached"
    AFTER_ENTRY_CUTOFF_1518 = "after_entry_cutoff_1518"
    OVER_PMAX = "over_pmax"


class TickSizeTable(Protocol):
    def tick_size(self, price: float) -> float: ...
    def add_ticks(self, price: float, n_ticks: int) -> float: ...


@dataclass(frozen=True)
class G1MathConfig:
    capital_c2: float
    loss_streak_k: int = 6          # k >= 6
    max_positions_npos: int = 2     # Npos >= 2
    min_subuniverse_size: int = 20  # P <= Pmax が20銘柄以上

    @property
    def r_trade(self) -> float:
        if self.loss_streak_k < 6 or self.max_positions_npos < 2:
            raise ValueError("G1 math constraint violated: k >= 6 and Npos >= 2 required")
        return min(0.005 * self.capital_c2, 15_000.0 / self.loss_streak_k)


@dataclass(frozen=True)
class LockedSizingParams:
    """IS区間で確定しOOS区間へ不変のまま渡すサイジング定数"""
    r_trade: float
    alpha_stop_p75: float
    p_max: float


@dataclass(frozen=True)
class EntrySignal:
    symbol: str
    signal_date: date
    signal_time: time       # 終値確定バー時刻（次バー以降で執行）
    stop_price: float
    target_price: float | None = None


@dataclass(frozen=True)
class ReplayTrade:
    symbol: str
    trading_date: date
    qty: int                # 100の正整数倍のみ
    entry_time: time
    exit_time: time
    entry_ref: float
    exit_ref: float
    entry_exec_price: float
    exit_exec_price: float
    net_pnl: float
    exit_reason: ExitReason
    ambiguity: AmbiguityFlag

    def to_trade_input(self) -> TradeInput:
        return TradeInput(
            side="BUY",
            qty=self.qty,
            entry_ref=self.entry_ref,
            exit_ref=self.exit_ref,
        )


@dataclass
class DayPortfolioState:
    trading_date: date
    available_cash: float
    entered_symbols_today: set[str] = field(default_factory=set)
    open_positions: dict[str, "OpenPosition"] = field(default_factory=dict)


@dataclass(frozen=True)
class ReplayResult:
    trades: tuple[ReplayTrade, ...]
    rejected_counts: Mapping[RejectReason, int]
    subuniverse_shortage_days: tuple[date, ...]
    eod_leak_days: tuple[date, ...]
    ambiguous_ratio: float
    pf: float
    net_profit: float
    max_dd_pct: float


def lock_sizing_from_is(
    is_stop_ratios: Sequence[float],
    math_cfg: G1MathConfig,
) -> LockedSizingParams: ...


def run_historical_replay(
    daily_bars: Iterable[tuple[date, Mapping[str, Sequence[MinuteBar]]]],
    prev_closes: Mapping[tuple[date, str], float],
    orb_params: OrbParams,
    cost_cfg: CostConfig,
    risk_cfg: RiskConfig,
    math_cfg: G1MathConfig,
    locked_sizing: LockedSizingParams,
    tick_table: TickSizeTable,
    cost_model: CostModel,
) -> ReplayResult: ...
```

```python
# g1_runner.py（IS/OOS・コスト2倍・±20%感度統合シグネチャ案）
@dataclass(frozen=True)
class SplitConfig:
    oos_ratio: float = 0.40  # 約490営業日 -> IS:約294日 / OOS:約196日


@dataclass(frozen=True)
class G1AuditReport:
    passed: bool
    oos_1x: ReplayResult
    oos_2x: ReplayResult
    sensitivity_results: Mapping[OrbParams, ReplayResult]  # 27パターン
    failed_reasons: tuple[str, ...]


def evaluate_g1_gate(
    all_trading_days: Sequence[date],
    bars_by_day: Mapping[date, Mapping[str, Sequence[MinuteBar]]],
    base_orb: OrbParams,
    base_cost: CostConfig,
    risk_cfg: RiskConfig,
    math_cfg: G1MathConfig,
    split_cfg: SplitConfig = SplitConfig(),
) -> G1AuditReport: ...
```

---

## 6. テスト計画

| 単体テスト名 | どの退行で赤になるか |
| :--- | :--- |
| `test_intrabar_both_hit_executes_stop_and_flags_ambiguity` | 同一1分足で `low <= stop` と `high >= tp + 1tick` を同時達成した際、利確先着で処理されるか `BOTH_HIT_STOP_ASSUMED` フラグが欠落する退行。 |
| `test_stop_gap_down_uses_bar_open_instead_of_stop_price` | `bar.open < stop` のギャップダウンバーで逆指値 `stop` を基準価格にしてしまい、窓開け損失を過小評価する退行。 |
| `test_limit_tp_touch_without_one_tick_penetration_remains_open` | 利確指値 `T` に対し `bar.high == T`（タッチのみ・1ティック未貫通）で約定成立させてしまう退行。 |
| `test_signal_confirmed_at_close_never_fills_on_same_bar` | バー $t$ の終値ブレイクで確定したシグナルが、未来参照（Look-ahead）によりバー $t$ 内の価格で約定する退行。 |
| `test_missing_bars_defer_entry_and_expire_at_1518_cutoff` | `15:17` シグナル後に `15:18` 以降のバーが欠落した際、欠落時刻に架空約定させるか `15:18` 停止期限後の次実在バーで新規約定させる退行。 |
| `test_force_close_1520_falls_back_when_1520_bar_is_missing` | `15:20` バーが出来高ゼロで欠落した銘柄の強制決済がスキップされ、大引け（`15:30`）後も翌営業日へポジションを持ち越す退行。 |
| `test_cash_only_raises_on_short_entry_or_oversell` | 新規 `SELL` 注文または保有株数を超える売却処理が走った際、`CashOnlyViolationError` を送出せずマイナス株数（空売り状態）を許す退行。 |
| `test_c1_blocks_same_day_reentry_but_resets_next_trading_day` | 同日中に決済済みの銘柄へ再エントリーを許す（差金決済違反）か、日次リセット漏れで翌営業日以降の同銘柄エントリーまで拒否し続ける退行。 |
| `test_c1_allows_same_day_proceeds_reuse_only_for_untraded_symbol` | 銘柄A売却後の未受渡代金で同日未取引の別銘柄Bを買う注文が現金不足で弾かれるか、逆に初期現金枠を超える二重拘束が通る退行。 |
| `test_sizing_rounds_down_to_100_lot_and_rejects_when_100_exceeds_r_trade` | 1単元（100株）の想定損失が $R_{\text{trade}}$ を超えるワイドレンジ時に、端株（1〜99株）を発注するかリスク上限無視で100株発注する退行。 |
| `test_oos_replay_uses_is_locked_alpha_stop_and_pmax_invariantly` | OOS区間のストップ幅分布だけを変更した入力に対し、OOS側の $P_{\max}$ や発注株数が変化する（OOSデータを混ぜて $\alpha_{\text{stop}}$ を再計算している）退行。 |
| `test_subuniverse_filter_uses_prior_price_not_same_day_close` | 日次サブユニバース（$P \le P_{\max}$）判定に当日終値を使い、日中急落して終値だけ $P_{\max}$ 以下になった銘柄へ寄付き直後にエントリーできる未来リーク退行。 |
| `test_cost_multiplier_2x_doubles_friction_without_altering_entry_signals` | `cost_multiplier=2` 切替時にスリッページ・半スプレッド倍化が純損益・PFへ反映されない課金漏れ退行。 |
| `test_tick_resolver_keeps_stop_first_when_timestamps_collide` | 歩み値CSVでストップ価格と利確貫通価格が同一タイムスタンプに記録されている際、CSV行順だけで利確先着と誤判定しStop-Firstを覆す退行。 |

---

## 7. 未確認事項と契約直後の実データ確認チェックリスト

以下は現時点で仕様確定不可のため、すべて **未確認（契約直後の実データ確認事項）** として扱う。

- [ ] **収録境界と東証取引時間制度変更の跨ぎ有無**（未確認（契約直後の実データ確認事項））
  - 収録開始日・終了日の正確な営業日一覧と総営業日数。特に収録初期に2024年11月5日以前（15:00大引け旧制度）が含まれるか、全期間が15:30大引け現行制度かを確認（旧制度期間が含まれる場合、旧期間の引け前強制決済時刻オフセット規則の定義が必要）。
- [ ] **分足タイムスタンプの境界定義とセッション区切り**（未確認（契約直後の実データ確認事項））
  - `09:00` ラベルが `[09:00:00, 09:01:00)`（開始時刻基準）か完了時刻基準か、前場引け（`11:30` 板寄せ約定分）・後場寄り（`12:30`）・クロージングオークション（`15:25`〜`15:30`）がどのバーに収録されているかを歩み値CSVと突合確認。
- [ ] **上場廃止銘柄・市場区分変更銘柄の収録有無（生存者バイアス）**（未確認（契約直後の実データ確認事項））
  - 過去2年間に上場廃止・TOB・プライム陥落となった銘柄がデータに含まれるか、および各営業日時点の「東証プライム高流動性100銘柄」を再現するための過去時点構成リストが入手可能かを確認。
- [ ] **調整前価格に対する株式分割・併合日のメタデータ有無**（未確認（契約直後の実データ確認事項））
  - 日中リプレイと $P \le P_{\max}$ 判定には調整前（生値）がそのまま適合するが、前営業日終値基準で日次サブユニバースを抽出する際に権利落ち日を跨ぐ大幅価格段差を検知できる分割・併合イベント表が付随するか確認。
- [ ] **呼値単位（TOPIX500適用区分）の履歴整合**（未確認（契約直後の実データ確認事項））
  - 対象100銘柄のうちTOPIX500構成銘柄（細刻み呼値テーブル適用）の入れ替え履歴と、歩み値CSVの実最小刻み幅が一致しているかを確認。
- [ ] **歩み値ティックCSVの実フォーマット・時刻粒度・容量**（未確認（契約直後の実データ確認事項））
  - 時刻精度（秒かミリ秒か）、同一時刻内のレコード順序保証の有無、文字コード・ヘッダ有無、全銘柄一括gzip展開時のディスク所要量を確認。
- [ ] **解約後のデータ保持・継続利用可否（利用規約）**（未確認（契約直後の実データ確認事項））
  - サブスクリプションや契約を解約した後も、取得済みCSVおよびローカル変換済みキャッシュを個人バックテスト用途で継続保持・利用できるか、解約時削除義務条項がないかを契約規約原文で確認。

```next
[
  {
    "label": "前半・後半設計の統合と赤チーム監査",
    "prompt": "前半（スキーマ・時刻モデル・欠損規則・価格調整・イベント順序）と今回の後半設計を統合した全体仕様に対し、ルックアヘッドリーク・差金決済抜け穴・G1数理連立の不整合がないか赤チーム監査を実施し、BLOCKER/WARNINGを洗い出してください。",
    "reason": "G1ゲート条件「agy赤チーム監査BLOCKER=0」を実装着手前に設計レベルで満たしておくため。"
  },
  {
    "label": "replay.py / g1_runner.py と退行テストの実装",
    "prompt": "既存コード（config.py, backtester.py, strategy_orb.py）を確認したうえで、本設計のPythonインターフェース案に基づく replay.py・g1_runner.py と第6節の単体テスト一式を実装してください。",
    "reason": "既存CostModel・OrbParamsとの型接続を確定し、保守的約定順序・C-1・G1連立ガードを単体テストで固定するため。"
  },
  {
    "label": "実データ受領直後の自動検査スクリプト作成",
    "prompt": "第7節のチェックリスト（収録境界・バー時刻定義・欠落バー率・呼値刻み実測・歩み値CSV粒度・分割段差候補）を標準ライブラリのみで一括検査してレポート出力するスクリプトを設計・実装してください。",
    "reason": "データ契約直後に未確認事項を即座に確定し、スキーマ前提の齟齬による手戻りを防ぐため。"
  }
]
```

## 追補: 情報遮断規約（K-2、2026-12-09）

検証データの閲覧範囲と OOS 開封上限に関する恒常規約。実装は `g1_runner.run_stage2`／`Stage2Report` と `open_and_run_oos` 系の trial_ledger 連携が担う。

1. **閲覧範囲は IS-Train のみ**：人間・agy が個別約定明細・日次損益・チャートを閲覧して仮説構築・改善診断を行える範囲は IS-Train（12ヶ月）のみに限る。
2. **IS-Validation は集計のみ**：IS-Validation（6ヶ月）について Stage2 ランナーの標準出力が返すのは区間集計指標と判定コードのみとし、個別トレード明細は戻り値・レポートのどちらにも含めない（`Stage2Report` は Validation のトレードを保持するフィールド自体を持たない）。
3. **OOS 開封上限の確定値**：Locked OOS の開封は同一 dataset_digest で全体最大4回、かつ同一戦略系統あたり最大2回（G1チェックリストの「生涯最大3〜4戦略」表記は本確定値に読み替える）。開封記録は OosVault 台帳と `trial_ledger.jsonl` の双方へ残し、どちらか一方でも上限に達していれば Stage3 実行は遮断される。
4. **自動探索モジュールへの不変条件**：将来の自動探索モジュールを検討する場合も、提案・振り返り側へ渡すデータは IS-Train 集計JSONのみとし、IS-Validation（合否含む）と Locked OOS は一切渡さない。
