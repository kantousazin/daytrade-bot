# PLM-2 手順書 — UL/LL フラグ（執行封印チャネル）の実データ実行での供給手順

対象：PLM-2（`replay.py` 張り付き再現修正）S1〜S3 で実装した
`DayInput.limit_flags_by_code` の供給経路を、実データ Stage1/G1 実行で
どう使うかを定める。裁定の正は
`~/workspace/daytrade-bot-plm2-adjudication-20261219/response.md`。

## 0. 絶対規律

- UL/LL は執行判定専用の封印値である。戦略・サイジング・ユニバース選定・
  残余値幅ガード（`price_limit_guard.py`）・合否判定へは一切渡さない。
  参照してよいのは replay 内の執行判定を封じ込めた
  `_ExecutionLimitLock`、G5 診断（`_limit_flag_diagnostics`）、供給・検証経路
  （EIN-2 射影／EIN-3／正式ランナー／CA-1 分類）、および実行後診断としての
  plm3（`flags_from_days`／`run_stage1_sweep_with_plm3`）だけである。
  機械的担保は S6 の AST 封印検査（`tests/test_plm2_seal_ast.py`）が担う：
  src/ と ci/ の全 .py を走査し封印トークンの出現を許可表と双方向照合する
  許可リスト方式であり、許可外出現と許可表の陳腐化の双方を赤化する。
  あわせて単一価格バーの無い日でのフラグ反転不変テストが、意思決定への
  漏れが無いことを挙動面で補っている。
- CA-1 の因果切断（S2）では、封印欄のうちフラグ欄
  （`limit_flags_by_code`）と執行封印定数欄（`limit_prices_by_code`）の
  2欄だけを例外的に引き継ぐ。根拠は PLM-1 で確認した恒等一致
  （UL==1 日の日内 High＝真の制限値段）であり、切断前の全バーから計算した
  定数を引き継いでも判定値は後続バーで変わらない。例外はこの2欄だけである。
- フラグがある銘柄は新式のみで判定する（標準値幅へのフォールバック禁止＝G7）。
  標準上限／下限から UL/LL を推測で作らない。供給元は J-Quants 日足
  （daily_all）の UL/LL 列だけである。
- CA-1 の S4 照合にはフラグ欄を含めない（S3 確定）。担保は本手順の
  アダプタ検証＋ランナー被覆検証で行う。

## 1. 供給の流れ（日ごとに実施）

1. 45枠確定後の registered（new ∪ close_only）と、当日 AdjFactor 欠落で
   確定した untradable を確定する。
2. EIN-2 の `build_limit_flags_table(evaluation_day, codes, untradable_codes=...)`
   で `{code: (UL, LL)}` 表を作る。
   - 内部では (Date, Code, UL, LL) の4列だけを射影する。他列は読まない。
   - 受理値は文字列 "0"/"1" と整数 0/1 のみ。bool・"2"・列欠落・重複・
     Date 不一致は ValueError で全体停止する（黙って続行しない）。
   - 日足行が無い銘柄は untradable の場合だけ表から除外する。
     それ以外の行不在は ValueError で全体停止する。
3. 正式ランナー `run_official_replay`（順次版は
   `run_official_replay_sequential`）へ
   `limit_flags_tables_by_date={日付: 表, ...}` を渡す。
   - 日付キー集合は inputs_seq の日付集合と完全一致が必須（過不足は
     replay 前に ValueError）。
   - EIN-3 `build_official_day_input(limit_flags_table=...)` が、キー集合
     （== registered − untradable）と値域を分足アクセス前に検証して
     `DayInput.limit_flags_by_code` へ渡す。
   - DayInput 化後、replay 実行前に全日分を
     `validate_limit_flags_coverage`（untradable は exempt）で検証する。
     bars ∪ 持ち越し銘柄の全コードにフラグが無ければ実行しない。

## 2. フラグ未供給の扱い

- `limit_flags_tables_by_date=None` は従来挙動と完全一致する
  （フラグ無し銘柄の従来判定）。ただし実データ Stage1/G1 の正式実行では
  原則として供給する。未供給で実行した場合は、その旨を実行記録に明記する
  （PLM-2 の新判定が効いていない実行として扱う）。
- 個別銘柄のフラグ欠落（被覆検証で missing）は実行中止が正。
  その銘柄だけ従来判定に落として続行してはならない。
- replay 内部には経路③（フラグ表が空でなく当該銘柄だけ欠落した時、下側のみ
  従来式に単一価格==そのバーまでの累積安値の保守判定を併用する）があるが、
  正式経路では被覆検証が先に止めるため到達しない。経路③が発動した場合は
  G5 診断キー `missing_flag_conservative_skip` で回数を数える（合否非接続）。
  既定経路（フラグ表が空）は従来挙動と完全一致する。

## 3. 実行後の確認

- `ReplayResult.limit_flag_diagnostics`（G5 診断カウンタ）を確認し、
  実行記録へ転記する。キー：単一価格バーについて
  `ul_single_at_day_high`／`ul_single_not_at_day_high`／
  `ll_single_at_day_low`／`ll_single_not_at_day_low`／
  `ul0_single_at_day_high`／`ll0_single_at_day_low`／
  `missing_flag_conservative_skip`（経路③の保守判定発動回数）。
- 診断は合否・約定へ非接続である。不一致側（not_at）が多い場合は
  全体停止にはせず、データ側の異常候補として記録し、次回実行前に
  日足 UL/LL と分足極値の照合を行う。

## 4. 失敗時の扱い

- ValueError で止まった場合は、止まった日付・銘柄・理由を実行記録に残し、
  フラグ表を作り直して最初から再実行する。途中日だけ差し替えて
  継ぎ足し実行しない。
- 呼値丸め規則の一次資料確認は未実施のまま残置する（PLM-1 記録）。
  本手順は標準値幅へ依存しないため、その未確認は供給手順のブロッカーにしない。

## 5. 未実施（残件）

- S8 の再独立レビュー（S5／S6 反映後の最終確認）。レビュー完了までは
  PLM-2 を完了にしない。
