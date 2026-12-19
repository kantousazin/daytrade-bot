# 実データ実行手順書（正本）— 全層通算事後診断 `run_full_span_posthoc_diagnostic`

対象：PLAN.md SP-8「全層通算事後診断の運用規律の明文化」。
位置づけ：**実データでの全層通算事後診断の実行手順の正本**。将来の実データ用 CLI は、本書のチェックリストを自身の実行前検査として組み込む（§8）。本書と CLI が食い違う場合は、本書を直してから CLI を直す。
根拠：`src/daytrade_bot/g1_runner.py` の `run_full_span_posthoc_diagnostic`／`FullSpanPosthocReport`／`G1Report`／`OosVault`／`canonical_oos_ledgers`、`src/daytrade_bot/ein4_digest_gate.py` の `digests_from_record`、`src/daytrade_bot/trial_ledger.py`、`EIN5_OOS_RECOVERY_RUNBOOK.md`、PLAN.md SP-4 進捗（2026-12-17 04:39／05:04）と SP-8 の現行記述（2026-12-17 時点で読んだもの）。
本書作成時点では、本書の手順を実データで実行したことはない。
適用範囲の注記：§0〜§9 は全層通算事後診断だけに適用する。Stage 1.5（futility）／Stage 2 の実データ実行手順は §10 に別に置く（§10 は §0〜§9 を変更しない）。

---

## 0. 現状（実コードで確認した事実）

- `run_full_span_posthoc_diagnostic` は `g1_runner.py` に関数として存在するだけで、**src 内に呼び出し元はない**（呼び出しはテストのみ）。
- **実データ用の全層診断 CLI は存在しない。** src 内で `__main__`／`argparse` を持つのは `minute_pipeline.py`・`data_pipeline.py`・`pit_universe.py`・`ev3_event_stratification.py`・`u4_missing_report.py` だけで、いずれも本診断を呼ばない。実データ用 OOS CLI（EIN-5②）も未作成である。
- 試行台帳と金庫の正規パスはコードで固定されている：`data/trial_ledger.jsonl`（`TRIAL_LEDGER_RELATIVE_PATH`）、`data/oos_vault.jsonl`（`OOS_VAULT_RELATIVE_PATH`）。絶対パスの project_root から両方の組を返す入口は `canonical_oos_ledgers(project_root)`。ただし `OosVault(path)` は任意パスも受け付けるため、正規パスの使用はコードでは強制されない。
- `G1Report` は `to_dict()` を持つが、保存済みの辞書から復元する `from_dict` 等は無い。保存済みの合格報告から `G1Report` を得るには直接構築するしかない（§1.2 の「手作り」と同じ経路になる）。
- 実データの全層診断を実行するための完成した手順は、本書以外に無い。

## 1. 適用範囲と限界

### 1.1 関数がコードで検証すること（すべてリプレイ前。不正は `ValueError` で、リプレイも計算もしない）

| 区分 | 検証内容（実コード） |
|---|---|
| 合格候補限定 | `report` が `G1Report`、`report.passed is True`、`report.has_unevaluated is False` |
| 試行キー | `evaluator_hash`／`rule_spec_hash` は空でない前後空白なしの文字列、`candidate_id` は None または同条件の文字列。`oos_open_record` が Mapping で `kind`／`open_index_total`／`open_index_family`／試行キー3欄を持ち、`kind == "oos_unseal"`、試行キー3欄が明示引数と `!=` 比較で一致（`candidate_id` は None 同士のみ一致） |
| digest 三つ組 | `digests_from_record(oos_open_record) == report.evaluation_digests`（`dataset_digest`／`aux_dataset_digest`／`rolls_digest`） |
| 開封番号 | `report.oos_open_index_total`／`oos_open_index_family` と記録の `open_index_total`／`open_index_family` が、ともに bool でない int で一致 |
| 金庫の実在 | `vault` が `OosVault`。`vault._records()` を読み直し、`oos_open_record` と JSON 正規形（`sort_keys=True`）で完全一致する行があること。書込み・開封はしない |
| 窓 | `all_days` が非空、全要素 `DayInput`、`trading_date` が date（datetime 不可）で重複なしの厳密昇順。内部で `split_layers` を計算し直し、その Locked OOS 層の営業日列が `expected_oos_days` と順序込みで完全一致（`_check_expected_oos_window`） |
| 資本 | `math_cfg.capital_c2` が有限で正の `Decimal` |
| 通常コスト | `cost_cfg.cost_multiplier == Decimal("1")` |

実行内容：`all_days` 全体に通常コストのリプレイを `_run_layer_result` で1回（資金は全層通し）、続いて `compute_stationary_bootstrap(営業日列, result.trades, capital)` を規律定数の既定値で1回。コスト2倍・感度・V-1・SP-4 は実行しない。戻り値 `FullSpanPosthocReport` は `role`／`scope`／`status`／`first_date`／`last_date`／`calendar_months_total`／`_train`／`_validation`／`_oos`／`trading_days`／試行キー3欄／`bootstrap`（`StationaryBootstrapReport`）／`notes` だけを持ち、トレード明細・日別明細・OOS だけの内訳・`ReplayResult`・合否フィールドを持たない。`evaluate_g1`／`G1Report` には接続しない。

### 1.2 関数がコードで検証しないこと（＝本書の運用規律で担保する範囲）

- **実行パラメータの同一性**：`orb_params`、`locked`（`r_trade`／`alpha_stop_p75`／`p_max`）、`engine_cfg`、`math_cfg`（`capital_c2` が有限正であること以外。`loss_streak_k`／`max_positions_npos`／`min_subuniverse_size`）、`cost_cfg`（`cost_multiplier` 以外。`slippage_ticks`／`commission_per_order_yen`／`one_way_cost_floor_rate`）が、G1 合格時と同じであることは検証しない。`rule_spec_hash` は呼び出し側が渡した文字列を開封記録と比べるだけで、渡したパラメータから再計算しない。
  - `engine_cfg=None` の場合、関数は `engine_cfg` を渡さず `run_historical_replay` の既定値 `EngineConfig()` が使われる。合格時に明示の `EngineConfig` を使っていた場合、None を渡すと別条件で走る。
- **データの同一性**：`all_days` について関数が見るのは営業日の日付列と OOS 窓の一致だけである。各 `DayInput` の中身（分足 `bars_by_code`、`prev_closes`、`topix500_codes`、`sector_map`、`rvol_by_code`、`adj_factors`、`ranked_codes`）が合格時と同じか、`dataset_digest` 等の三つ組と対応するかは検証しない。digest 三つ組は「報告と開封記録の間」で比べるだけで、`all_days` から計算し直さない。
- **G1Report の真正性**：`G1Report` は直接構築で合格を手作りできる（§0 のとおり、保存済み報告からの復元も直接構築になる）。開封記録も「Mapping の整合」と「金庫行との一致」しか見ないので、金庫に実在する別候補の行と、それに合わせて手作りした報告を組み合わせることは防げない。
- **金庫が正規のものであること**：`vault` に渡されたパスの内容を読むだけで、正規パス（`data/oos_vault.jsonl`）であることは検証しない。
- **1回だけの強制**：関数は金庫・試行台帳・その他どこにも書き込まないため、実行回数を数えも制限もしない。何度でも呼べる。
- **複数候補の比較・再選抜への流用の防止**：コード上の手段は無い。

コードでパラメータ・データの同一性を保証するとは**主張しない**。上記はすべて本書の規律と実行前チェックリストで担保する。

## 2. 絶対規律

1. **G1 合格時の試行キー（`evaluator_hash`／`rule_spec_hash`／`candidate_id`）と同じパラメータ・同じデータで、1回だけ実行する。**
2. **複数候補の結果を見比べない。** 本診断を複数候補に対して実行し、結果を並べることをしない。
3. **再選抜・合否変更・パラメータ調整・候補順位付けに使わない。** 結果は G1 合否・候補選択・ブラックリスト・資金判断のどれにも接続しない（`FULL_SPAN_POSTHOC_NOTES` の `diagnostic_only` と同じ）。
4. **未開封候補・不合格候補のパラメータを、合格候補の報告・開封記録に付けて実行しない。** 合格候補 A の報告・開封記録に候補 B のパラメータを付けると、B について OOS を含む全期間成績を覗くことになり、コードはこれを止めない（§1.2）。意図の有無を問わず、発生したら事故として §6.4 に従う。
5. 本診断を実行してもパラメータ・データ・候補を変えた再実行は存在しない。「設定を直してもう一度」は行わない（§5）。
6. 現物限定・ブラックリストは本手順で変更しない。本診断の結果を理由にブラックリストを変更しない。

## 3. 複数の合格候補がある場合

- 診断を**見る前**に、既存の事前登録済み規則（K-1 事前登録・Locked OOS 規律等、PLAN／台帳に既に記録された規則）で対象を1件に確定できる場合に限り、その1件について実行する。
- 既存の事前登録済み規則で1件に確定できない場合は、**実行しない**。その場で新しい選択規則を作って実行しない。将来の事前登録で規則を足す場合は技術裁定として、本診断の結果を見る前に記録する。
- 本診断の結果を、対象候補の選択に使わない（「両方回して良い方を見る」「1件回して悪ければ他方を回す」はどちらも禁止）。
- 対象を確定した根拠（どの規則で、いつ、誰が）を実行前記録（§5.2）に残す。

## 4. 実行前チェックリスト（結果を見る前にすべて照合する）

すべて読み取りと照合だけで行う。1項目でも ✗ または「確認できない」なら実行しない（fail-closed）。各項目の照合結果と根拠（ファイルパス・行・sha256 等）を §5.2 の実行前記録に写す。

### 4.1 合格報告と開封記録
- [ ] 対象候補の G1 合格報告（`evaluate_g1` の出力、`to_dict()` 形式の保存物等）が存在し、`passed: true`・`has_unevaluated: false` である。保存物の場所と sha256 を記録した。
- [ ] 関数に渡す `G1Report` は、上記の保存物の内容と全欄（`checks`、開封番号2欄、`trial_summary`、`evaluation_digests`、診断欄）が一致する。手入力・記憶から作っていない。直接構築になる点（§1.2）を記録した。
- [ ] 正規の金庫 `data/oos_vault.jsonl`（`canonical_oos_ledgers(絶対パスの project_root)` または `OosVault.for_project` で得たもの）を使う。別パスの金庫を使わない。
- [ ] 金庫に、対象候補の `oos_unseal` 行がちょうど1件あり、関数に渡す `oos_open_record` はその行そのもの（全欄一致。読み取って得たもの）である。
- [ ] 試行台帳 `data/trial_ledger.jsonl` に、同じ試行キーの `oos_unseal` 記録があり、金庫行と試行キー・digest 三つ組・`strategy_family` が対応する（`EIN5_OOS_RECOVERY_RUNBOOK.md` の片側記録・(a)〜(f)・(補) の状態に当たらない）。当たる場合は本診断を実行せず EIN-5 手順書に従う。

### 4.2 試行キー・digest・開封番号・窓
- [ ] 試行キー：`evaluator_hash`＝________、`rule_spec_hash`＝________、`candidate_id`＝________（None なら「None」と明記）。合格報告・金庫行・試行台帳の三者で一致。
- [ ] digest 三つ組：`dataset_digest`＝________、`aux_dataset_digest`＝________、`rolls_digest`＝________。合格報告の `evaluation_digests` と金庫行で一致。
- [ ] 開封番号：`open_index_total`＝____、`open_index_family`＝____。合格報告と金庫行で一致。
- [ ] `expected_oos_days`：合格時（OOS 開封時）に確定・使用した Locked OOS 窓の保存物から取得した（出所と sha256 を記録）。新たに計算し直したものではない。

### 4.3 データ（`all_days`）
- [ ] `all_days` は、合格時と**同じ凍結在庫**から**同じ生成経路**（同じコード版・同じ手順）で作る。データの再取得・更新・補完をしない。
- [ ] 凍結在庫の識別（パス・sha256・digest 三つ組との対応）を記録し、合格時の記録と一致することを確認した。対応が記録から確認できない場合は実行しない。
- [ ] `all_days` の期間は IS-Train＋IS-Validation＋Locked OOS の全層で、`split_layers` による OOS 層が `expected_oos_days` と一致する見込みであることを、日付列だけで確認した（OOS の中身・成績は見ない）。
- [ ] `DayInput` の付帯情報（`topix500_codes`／`sector_map`／`rvol_by_code`／`adj_factors`／`ranked_codes` 等）も合格時と同じ生成経路である。

### 4.4 パラメータ
- [ ] 全パラメータを、**合格実行時に保存された設定・実行記録**から取得した（記憶・手入力・既定値の推定で再作成していない）。出所（ファイル・台帳行・sha256）を項目ごとに記録した。**完全な出所が無い項目が1つでもあれば実行しない。**
- [ ] `orb_params`：`range_minutes`＝____、`volume_multiplier`＝____、`stop_fraction`＝____（合格時の値）。
- [ ] `locked`：`r_trade`＝____、`alpha_stop_p75`＝____、`p_max`＝____（合格時に IS でロックした値。再計算していない）。
- [ ] `math_cfg`：`capital_c2`＝____、`loss_streak_k`＝____、`max_positions_npos`＝____、`min_subuniverse_size`＝____。
- [ ] `engine_cfg`：合格時に**None（既定 `EngineConfig()`）だったか明示値だったか**を記録から確認し、同じ形で渡す。明示値なら全欄を記録した。
- [ ] `cost_cfg`：**全欄**を記録した（`slippage_ticks`＝____、`commission_per_order_yen`＝____、`cost_multiplier`＝1、`one_way_cost_floor_rate`＝____）。通常コスト（倍率1）であり、コスト2倍設定を渡していない。
- [ ] 保存済みのルール仕様から `rule_spec_hash` を再現できる場合（`compute_rule_spec_hash` の入力仕様が保存されている場合）は、照合結果を記録した。再現できない場合は「未照合」と明記する（コードの保証ではなく、手作業照合の記録にとどまる）。

### 4.5 対象・回数
- [ ] 対象候補は1件で、§3 の既存の事前登録済み規則で、本診断を見る前に確定している。根拠を記録した。
- [ ] 過去の運用記録（§5）に、**同一試行キー（試行キー3欄＋digest 三つ組）での本診断の実行記録が無い**（成功・失敗・結果不明を問わない）。
- [ ] 他の候補について本診断を実行した記録・予定が無い。ある場合は §3 に反しないことを説明できる。
- [ ] 実行者以外の照合者がチェックリストを確認した（可能な場合）。

## 5. 1回の数え方と記録

### 5.1 1回の数え方
- **関数を呼び出した時点で1回**と数える。成功・例外・結果不明（プロセス停止・出力喪失等）のいずれも1回である。
- 自動再試行をしない。例外・結果不明のあとに、同じ・または修正した引数で再実行しない。再実行の例外は本書に置かず、事故記録（§6.4）に残す。
- 関数がリプレイ前の `ValueError`（§1.1 の検証）で止まった場合も1回として記録する。そのうえで、原因がチェックリストの照合漏れであれば事故として扱い、再実行しない。

### 5.2 運用記録（実行前後に残す）
実行前（関数呼び出しの直前）に次を記録して確定させ、実行後に成否を追記する。

- 記録ID、実行前記録の確定時刻と実行時刻（JST）、実行者、ホスト
- 試行キー3欄、digest 三つ組、開封番号2欄
- 入力の出所：合格報告・金庫行・試行台帳行・`expected_oos_days`・凍結在庫・各パラメータの出所（パスと sha256）
- コードの版（コミットハッシュ等）
- §4 チェックリストの全項目の結果と根拠、対象確定の根拠（§3）
- 実行後：成否。成功時は §6 の保存先。失敗時は例外の型と、失敗段階（リプレイ前の検証／リプレイ／SP-3 計算）が分かる範囲、例外メッセージ

注意：
- **関数自体は金庫・試行台帳へ書き込まず、試行計上もしない。** 本運用記録は本書のための記録であり、**試行台帳（K-1）や金庫の代替ではない。** 本記録をもって試行計上・開封記録とみなさない。
- 例外の**トレースバックのフレーム局所変数を出力しない**。リプレイ後の例外ではフレームから `result`（トレード明細）や `days` に到達しうる。記録するのは例外の型・メッセージ・失敗段階までとし、`locals` を含むロガー・デバッガ出力・`traceback` の詳細表示を使わない。

## 6. 結果の扱い

1. 保存するのは `FullSpanPosthocReport` の集計診断（§1.1 の欄）だけ。トレード明細・日別明細・OOS 層だけの内訳を**新たに作らない・保存しない・表示しない**。
2. `status == "not_evaluated"`（トレード0件等）の場合も、数値を補わない・推定しない。そのまま記録する。
3. `bootstrap.trade_count` を G1 の `oos.round_trips` 等と照合しない（全層を資金通しで1回回した結果であり、層ごとのリプレイとは境界の繰越が異なる。`FULL_SPAN_POSTHOC_NOTES` 参照）。
4. 結果が悪くても **G1 合否を書き換えない**。良くても**再選抜・資金判断の単独根拠にしない**。結果を理由にパラメータ・候補・ブラックリストを変更しない。

### 6.4 規律違反・事故
§2〜§5 に反する実行（別候補のパラメータの付与、複数候補の実行、再実行、明細の出力等）が起きた場合は、結果をそれ以上参照せず、事故記録（時刻、内容、見た範囲、影響を受けた候補）を残してユーザーへ報告する。影響を受けた候補の扱い（試行計上・情報漏洩としての扱い）は既存規律に基づく技術裁定とし、コストが絡む場合だけ人間確認へ上げる。

## 7. 実行手順（CLI 未作成の現状）

CLI が無いため、実行は Python から関数を直接呼ぶ形になる。この場合も：
1. §4 をすべて満たし、§5.2 の実行前記録を確定する。
2. 引数は §4 で記録した保存物から読み込んで構築する（コード中の直書き・手入力をしない）。`vault` は `canonical_oos_ledgers` 等の正規パス由来とする。
3. 関数を1回だけ呼ぶ。対話環境で同じセルを再実行しない。
4. 戻り値の集計診断だけを保存し、§5.2 の実行後記録を追記する。

本書のチェックリストを手作業で満たせない場合は、実行せず §8 の CLI を待つ。

## 8. 将来の実データ用 CLI への要件（未実装）

以下は**いずれも未実装の要件**であり、現行コードには無い。CLI は本書を正本として次を満たすこと。

1. **正規の台帳・金庫**：`canonical_oos_ledgers` だけを使い、台帳・金庫のパス上書きを持たない（EIN-5② と同じ要件）。
2. **保存済み入力の出所**：合格報告・開封記録・`expected_oos_days`・全パラメータ（`engine_cfg` が None か明示値かを含む）・凍結データの識別を、合格時に保存された記録から読み込む。出所が欠けていれば停止する。
3. **チェックリスト未完了時の fail-closed**：§4 の各項目を機械照合できるものは照合し、人手確認が要る項目は確認記録が無い限り実行しない。
4. **同一試行の既実行検知**：§5.2 の運用記録（またはそれに代わる追記専用の記録）を読み、同一試行キー＋digest 三つ組での既実行（失敗・結果不明を含む）があれば停止する。記録は呼び出し前に書く。
5. **任意パラメータ上書きの禁止**：コマンドライン引数・環境変数等でパラメータ・データ・対象候補を上書きする手段を持たない。
6. 結果の出力は集計診断のみ。例外時にフレーム局所変数を出力しない。

**コードで同一性を保証する案**（保存済みルール仕様からの `rule_spec_hash` 再計算、`all_days` からの digest 再計算等）を採る場合は、本書の範囲外であり、**別途技術裁定とテスト**を要する。それが実装・レビューされるまで、§1.2 の限界は残る。

## 9. 未確認・未証明の事項

- 合格時の全パラメータ（`orb_params`／`locked`／`engine_cfg`／`math_cfg`／`cost_cfg` 全欄）と凍結データの識別が、実際にどこに・どの形式で保存されるかは、本書作成時点で確定していない（試行台帳には `config_snapshot` 種別があるが、本診断の全入力を網羅することは確認していない）。保存されていなければ §4.4 により実行できない。
- §5.2 の運用記録の置き場所・形式は未固定。CLI 作成時に決める。
- 本書の手順は、実データでも一時ファイルでも、まだ一度も実行・検証していない。

---

## 10. Stage 1.5（futility）／Stage 2 の実データ実行 — `run_stage2_with_futility_gate`

適用範囲：PLAN.md SP-10（Stage 1.5 を必須とする Stage 2 入口）、SP-11（Stage 2 結果の台帳記録）、SP-13（単一候補3ゲートと `completed` の関係）。本節は Stage 1.5／Stage 2 の実データ実行だけに適用し、§0〜§9（全層通算事後診断）の規律は変更しない。
根拠：`src/daytrade_bot/sp10_stage2_gate.py`、`src/daytrade_bot/sp13_stage2_gate.py`、`src/daytrade_bot/sp11_stage2_record.py`、`src/daytrade_bot/sp6_futility.py` の `record_futility_judgement`、`src/daytrade_bot/trial_ledger.py` の `TrialLedger.record`／`check_trial_evaluation_digests`／`for_project`／`_validate_oos_unseal_admission`、`tests/test_sp10_stage2_gate.py`（2026-12-17 時点で読んだもの）。本節の手順も実データで実行したことはない。

### 10.1 入口
- 実データで Stage 1.5／Stage 2 を回す入口は **`run_stage2_with_futility_gate` だけ**とする。素の `g1_runner.run_stage2` を直接呼ばない。futility 部品（`run_futility_from_days`／`record_futility_judgement`／`require_futility_gate` 等）を個別に呼んで組み合わせ、入口の代用にしない。
- コードが固定しているのは「src 内で `run_stage2` を参照するモジュールが定義元 `g1_runner.py` と `sp10_stage2_gate.py` だけ」であること（AST テスト）までで、`run_stage2` の直接呼び出し自体はコードで防げない。上記は運用規律で担保する。
- `require_futility_gate` は**読み取り専用の確認用**である（台帳へ書き込まず、Stage 2 も回さない）。これを通ったことを根拠に `run_stage2` を別途呼ばない。
- 入口の処理順（どこで止まっても Stage 2 は呼ばない）：手順1（台帳に触れる前に NONORB 試行を `reject_nonorb_trial` で拒否 → NATR の属性・engine・登録の一致を `validate_natr_consistency` で検査（SP-16 P4。非 NATR 試行への NATR 有効 engine は内側で拒否）→ IMP-1 有効 engine を `reject_imp1_engine` で拒否）→ 台帳の型確認・引数検証 → `compute_stage2_evaluator_hash()` と `expected_evaluator_hash` の照合 → 台帳の事前確認（同じ試行キーで棄却記録あり／`final_stage >= 2`／既存の 1.5 系列で Stage 2 Sharpe が定義できない（標準偏差0等）／digest 三つ組不一致なら停止）→ futility 計算 → Stage 1.5 記録（detail 付き）→ 棄却なら通過ゲート・Stage 2・記録のどれも呼ばず `stage2=None` で返す（+0行も書かない）→ 継続なら台帳を読み直し、記録済み 1.5 系列に `require_stage2_sharpe_defined`（件数2未満・標準偏差0なら `ValueError`。記録時の Sharpe 計算と同じ判定、SP-14）をかけ、定義できなければ通過ゲート・+0行・Stage 2・記録のどれも呼ばず停止 → 定義できれば transaction 区間の外・Stage 2 前に `evaluate_stage2_gates`（IS全域の±20%感度・V-1対照・M3、合否コードのみ）を1回計算し、成功後に +0行2本（`stress_sensitivity` → `control_repeat`、数値・detailなし）を区間外で記録 → `ledger.transaction()` の中で台帳を読み直して `require_futility_gate` → `run_stage2`（futility と同じ引数オブジェクト）→ `record_stage2_result`（4キー detail、1回だけ）。ゲート例外は包まず上がり +0行・Stage 2 行を残さず、ゲート不合格は例外でなく rejected として記録する。棄却時は `stage2_record=None`、継続成功時は追記した Stage 2 レコードが `stage2_record` に入る。記録が例外なら包まずそのまま上がり、Stage 2 結果は返らない。

### 10.2 台帳と引数
- **正規台帳を使う**：`TrialLedger.for_project(絶対パスの project_root)`（`data/trial_ledger.jsonl`）で得た台帳を渡す。入口は任意パスの `TrialLedger` も受け付けるため、正規パスの使用はコードでは強制されない。
- 全キーワード引数に既定値は無い。**`candidate_id`／`exit_variant`／`engine_cfg` は None の場合も None と明示して渡し**、その値を運用記録に残す。同じ試行キーの既存記録と `strategy_family`／`candidate_id`／`exit_variant` が食い違う実行は拒否される（None による照合省略も拒否）。
- **同一台帳・同一試行を同時に実行しない。** 読み直しゲート→Stage 2→Stage 2 記録は1つの `transaction` 区間内だが、事前確認・futility 計算・Stage 1.5 記録・通過ゲート計算・+0行2本は区間外であり、transaction はリプレイ中も排他ロックを保持し巻き戻しはしない。

### 10.3 前段（Stage 1）の前提は手順で確認する
- 入口は **Stage 1 記録の有無自体を確認しない**。同じ試行キーの `candidate_eval` が1件も無い新規試行は、事前確認を通って futility へ進む。
- 入口がコードで止めるのは、同じ試行キーで既にいずれかの段階が `rejected` の試行、`final_stage >= 2` の試行、既存の 1.5 系列で Stage 2 Sharpe が定義できない試行（SP-14）、digest 三つ組が既存記録と食い違う試行、補助 digest の無い旧形式 `candidate_eval` がある試行である。
- したがって実行前に、台帳を読み取りだけで確認し、同じ試行キー（`dataset_digest`／`evaluator_hash`／`rule_spec_hash`）・同じ digest 三つ組・同じ属性で Stage 1 が `completed` として記録されていることを運用記録に残す。確認できなければ実行しない。

### 10.4 正本 `evaluator_hash` の確定とプロセス再起動
- 正本の `evaluator_hash` は、EIN-3／UCAP 等の実データ初回実行前ブロッカーを閉じた後、**実データ初回実行の直前**に確定する（SP-13 L3 で evaluator 閉包は29ファイルへ拡大し、UCAP-2 の SP-13 配線追随で31ファイル、SP-19 N5 の NONORB 拒否（nonorb_preregistry）と SP-16 P1 の NATR 拒否（natr_filter）で現行の33ファイルになった。`tests/test_sp10_stage2_gate.py` の期待件数33と一致。閉包やその中身が変わるたびにハッシュも変わるため、値はここでは固定しない）。確定時に `evaluator_source_files()` の対象ファイル一覧と `compute_stage2_evaluator_hash()` の値を運用記録に残す。
- 対象は `sp10_stage2_gate.py` からのパッケージ内静的相対 import の推移閉包である。**閉包内のファイルを1つでも変更すると `evaluator_hash` が変わり、試行キーが変わりうる**（`expected_evaluator_hash` と合わなければ入口はリプレイ前に停止する）。閉包の限界（動的 import、`__init__.py`、外部ライブラリと Python の版、設定・データは含まない）は `sp10_stage2_gate.py` の docstring のとおり。
- ハッシュは**呼び出し時点のディスク上のソース**を読んで計算され、プロセスに import 済みのコードとは結びつかない。**ハッシュ確定後、および閉包内ファイルの変更後は、Python プロセスを起動し直してから実行する**（対話環境で import 済みのまま呼ばない）。

### 10.5 失敗後の再開と衝突
- 失敗後に再開する場合は、**完全に同じ引数**（同じ台帳・試行キー・digest 三つ組・属性・`days`・各パラメータ）で入口を呼び直す。再呼び出しでは futility を毎回再計算・再記録し、同一内容なら非計上（`counted=False`）で通る。記録前障害後の再開では通過ゲートも再計算され、futility 重複行と +0行2本が再追記されうるが、増えるのは `counted=False` の行だけで増加は再実行回数分に限られる。+0行2本のうち1本だけ書けて落ちた回は1本だけ残る。
- 再記録が既存の Stage 1.5 記録と食い違う場合は、台帳が衝突として `ValueError` で拒否する。**衝突が出たら台帳を手で直さず、その場で中止**して運用記録に残し、報告する。
- 同じ試行キーで棄却記録（Stage 1 または 1.5）がある試行は、入口が事前確認で止めるため**再実行できない**。
- **標準偏差0（または件数2未満）で入口が止めた場合は再実行しても無駄である**（SP-14）。止まるのは futility 継続後・通過ゲート前で、台帳には 1.5 completed の futility 行1本だけが残る。同じ引数で呼び直しても、台帳の 1.5 系列で判定するため事前確認で futility 再計算の前に同じ理由で止まり、台帳は変わらない。台帳を手で直さず、その旨（試行キー・digest 三つ組・属性・止まった理由の文言。系列の値そのものは書かない）を運用記録に残して報告する。この試行は Stage 2 Sharpe を定義できないため、この入口からは Stage 2 へ進めない。

### 10.6 Stage 2 結果の記録（SP-11／SP-13）と後段の制約
- 継続経路では Stage 2 直後に `record_stage2_result` が台帳へ1回だけ追記する。記録されるのは試行キー・digest 三つ組・属性・`is_sharpe`（IS-Train 日次系列が Stage 1.5 系列と文字列完全一致した場合のみ算出）・outcome・キー4つの `stage2_detail`（validation_codes／sharpe_basis／sharpe_observations／gate_codes）だけで、Validation 数値・明細・`return_series`・ゲート集計値は台帳に残らない。入口は3キー形式を書けない（`gate_result` 必須）。
- 記録後は `final_stage >= 2` のため同じ試行の再実行は事前確認で止まる。`record_stage2_result` 自体も、最終段階が 1.5 completed でない試行には書かない（記録後の同一引数・食い違う引数の再呼び出しはどちらも `ValueError`、SP-14）。台帳側でも食い違う再記録（detail・is_sharpe・outcome）は衝突として拒否される。記録前の障害（Stage 2 例外・記録例外）後の再開は §10.5 の完全同一引数での呼び直しのみとし、決定論リプレイ前提で記録1回に収める。台帳を手で直さない。
- **4キー形式の `completed` は `validation_codes == [validation_ok]` かつ単一候補3ゲート（IS全域の±20%感度・V-1対照・M3 PF≧1.10かつ期待値>0）の `gate_codes == [stage2_gate_ok]` のときに限る**（台帳が追記・読み取り両方で強制。SP-13）。detail の無い旧形式と3キー形式は読み取り・集計・計上互換を維持するが OOS 受入では拒否され、後付け経路はない。ただし `completed` だけでは OOS 受入を通らず、§10.7 の候補集合ゲート（SP-15）で選抜されていることが別途必須である。他の実データ初回実行前ブロッカーが未閉鎖の間は、それらを理由に OOS 開封へ進めない。SP-16 は 2026-12-19 に完了し、実データ Stage 2 の範囲は ORB ベースライン候補に加えて登録済み NATR 候補（手順1の `validate_natr_consistency` を通り、感度は ORB27×θ3水準＝81変種で判定される）まで広がった。IMP-1 有効候補（RVOL 閾値の感度が未定義）と NONORB 候補は引き続き入口で拒否される。なお NATR 候補の OOS 診断での θ の扱い（OOS 感度は ORB27のみで θ を動かさない）は未確定であり、NATR 候補の実データ OOS 開封前に別途裁定すること。台帳の合否コードからゲートは再判定できず、+0行・gate_codes の出所（手書きでないこと）はコードで保証しない。
- 素の `record_stage2_result`／`record_stage2_gate_runs`／`evaluate_stage2_gates` を入口の外で直接呼ばない（入口経由のみが主張範囲）。例外トレースバックのフレーム局所変数をログへ出さない（Validation を含むトレードが残りうる）。

### 10.7 Stage 2→3 候補集合ゲート（SP-15）— `run_stage2_set_gate`
- 実データで集合ゲートを回す入口は **`sp15_set_runner.run_stage2_set_gate` だけ**とし、純粋計算 `stage2_set_codes` や台帳への集合ゲート行の直接追記で代用しない。正規台帳（§10.2）・確定済み `expected_evaluator_hash`（§10.4、プロセス再起動後）・Stage 2 実行時と同じ digest 三つ組と設定を渡す。
- 前提は同じ dataset の計上試行全件が終端（rejected または Stage 2 completed）で、凍結分類表に照合できること。資格は4キー completed のみ。ランナーは資格候補を Train／IS全域で再リプレイし、Train Sharpe 文字列完全一致と M3 再計算一致を要求して、minimax 降順・最大2件・K-2 残り枠で打ち切り（繰り上げなし）・境界同点 fail-closed・E0/E4 逆転は配分影響時のみ停止、で選抜する。計算中に台帳が変われば何も書かず中止する。記録は資格候補ごとの `stress_sensitivity` +0行→数値なし集合ゲート行1行で、PF・往復数・損益・Sharpe は台帳・戻り値・例外文言に残さない。
- 同一 fingerprint の既存行は再計算せず再利用する（digest／ソースハッシュ違いは拒否）。新規試行・状態変化で旧行は失効し、+0行・OOS 開封では失効しないため選抜2件目も開封できる。失敗後は完全同一引数で呼び直し、台帳を手で直さない。+0行だけ書けて落ちた回の再実行では非計上行が再追記されうるが、増加は失敗回数分に限られる。
- **ORB 系（baseline_orb／orb_range_variant）に加え、filter_derived は SP-18 S7 で本番再リプレイが実装済み**：ランナーが候補ごとに `natr_filter.binding_for` の OrbParams＋θで NATR 有効エンジンを作り、リプレイと M3 に同一 engine を使う（overlap 相手には NATR を付けない）。days の各 DayInput は EIN-3 正式経路（SP-18 S5）で `natr_by_code` を保持して渡すこと。表が欠落・θ未満の日はトレードが落ち Train Sharpe 不一致で拒否される。NONORB（nonorb_independent）は SP-19 N7（2026-12-19）で本番再リプレイが実装済み：ランナーが凍結分類表の rule_spec_hash から N1 バインディングでパラメータを束縛し、CAND3 は DayInput から、CAND1 は封印入力 `cand1_inputs_by_date`（{date: {code: Cand1TurnoverDayInput}}）から IS 全域の external_intents を生成してリプレイする（Train 照合へは Train 日分だけを渡し、OOS 日には触れない）。CAND1 資格候補がある場合は入口の事前検査で IS 全日の封印入力の有無を fail-closed 検査し、不足は全リプレイ前に拒否する。ただし資格範囲は変わらない（資格は §10.6 の Stage 2 を正規に完了した候補に限る）うえ、Stage 2 入口（sp10）は NONORB 試行を引き続き拒否するため、実データの NONORB 候補が新たに資格を得る経路は現時点では無く、sp10 の拒否解除は SP-19 の範囲外（別途裁定）である。SP-16 完了（2026-12-19）により Stage 2 入口（§10.6）では登録済み NATR 候補も扱えるが、本集合ゲートの filter_derived 再リプレイが回せること自体は候補集合の資格範囲を変えない。
- **`external_trades` で渡せるキーは無い**（SP-19 N7 で供給終了）：引数は互換のため残るが、空でないキーは分類・資格の有無を問わずスナップショット段階で ValueError で拒否される。実データ実行では渡さないこと（渡せば拒否される）。CAND1 の重複相手は external では供給できず、対象は「overlap_partner_id を持つ nonorb_independent」のみに限られ、ランナーが同変種 baseline を ORB リプレイし、資格でない相手は台帳試行（is_sharpe あり、outcome 不問）の Train Sharpe 一致で照合する。
- **RG-3 の期間日数は split_layers の営業日数（IS＝Train+Validation／OOS）で確定**（SP-17 L3 裁定）。**OOS 窓の凍結窓一致照合は SP-18 S1 で配線済み**：`run_stage2_set_gate` の必須キーワード `expected_oos_days` を渡し、台帳スナップショット取得前（冪等再利用経路でも必須）に照合する。None／空／重複／非昇順／窓不一致は台帳無変更で ValueError。
- 限界：手書き行の出所はコードで保証しない（受入は形式・選抜・digest・fingerprint 再計算まで）。`engine_cfg` 同一性は Train Sharpe 一致の間接照合のみ。既に OOS 開封済みの候補を選抜から外す規則は無い。例外トレースバックのフレーム局所変数をログへ出さない（IS全域トレードが残りうる）。

## 11. EIN-3 正式実行での動的持ち越し（close_only）順次ビルド手順 — `run_official_replay_sequential`

- 実データの正式 replay で EV-1 持ち越しが発生しうる評価窓では、入口は **`ci/ein3_official_runner.run_official_replay_sequential` だけ**とし、全日分を close_only=() で先に凍結した `run_official_replay` の一括実行で代用しない（一括実行は持ち越し翌日の宣言漏れをステップBで検知して止まるだけで、宣言を直す経路が無い）。
- 呼び出し側は EIN-2 ビルダーを束縛した `build_inputs(day, carryover_codes)` を渡す。ビルダーは同一 (day, carryover_codes) に対して決定論的に同じ公式入力を返し、要求された carryover_codes をそのまま `subuniverse.close_only` として宣言しなければならない。異なる宣言・異なる evaluation_day の返却はランナーが ValueError で拒否する。
- 手順は決定的反復である：宣言は全日 () から始め、正式パイプライン（ステップA→CA-1 S4→replay）を実行し、`subuniverse_diagnostics` と宣言が食い違う最古の日だけを replay 実績の close_only で再宣言して再構築・再実行する。ある日の実績 close_only はそれより前の日の入力だけで決まるため、修正は前方へだけ進み、反復は営業日数+1 回以内に収束する（収束しなければ ValueError）。全日一致後にステップB事後照合を通した結果だけが正式結果である。
- close_only 以外の欄（new_codes 等）の食い違いは本手順では直さない。ステップBの ValueError が伝播したら、宣言を手で書き換えて再実行せず、入力凍結（EIN-2）の側の不整合として扱う。
- 中間反復の replay 結果は診断専用であり、損益・指標を評価や試行台帳の記録に使わない。台帳への記録は最終結果に対してのみ、既存の Stage 手順（§10）に従って行う。
- PLM-2 UL/LL フラグ供給（2026-12-19 S7 で追加）: 実データの正式 replay（一括・順次とも）では、UL/LL フラグ表を `limit_flags_tables_by_date` として原則供給すること。供給手順・封印規律・未供給時の扱い・G5 診断キーの転記は `PLM2_LIMIT_FLAGS_RUNBOOK.md` が正本であり、本書では繰り返さない。未供給で実行した場合は PLM-2 の新判定が効いていない実行として実行記録に明記する。フラグ欄と執行封印定数欄は CA-1 因果切断で例外的に引き継ぐ2欄である（根拠は同手順書 §0）。
- CCA-1 ExRT 供給（2026-12-19 S5 で追加）: 当日 CA 種別 `ExRT`（権利落ち区分 1/2/3、該当なしは null）は EIN-2 ビルダーが45枠確定後に (Date, Code, ExRT) 列射影で自動供給し、`Ein2EvaluationDayInputs.ex_rt`（被覆は adj_factors と同一の registered − untradable、AdjFactor≠1 かつ ExRT=null は入力確定時点で全体停止）→ EIN-3 アダプタの被覆・値域検証 → `DayInput.ex_rt_by_code`（CA-1 では寄付き前確定欄として因果切断でも保持）まで自動で届く。呼び出し側が手で表を作る手順は無く、追加引数も無い。**CCA-2 は 2026-12-19 に完了**：replay は営業日開始時（寄前）に持ち越し玉へだけ `ex_rt_by_code`／`adj_factors` を消費し、ExRT=1/2 の株数・価格変換（原価総額不変・端数0円評価・整数株0は寄前0円精算）と ExRT=3 の無調整保守決済を適用する。AdjFactor≠1 で ExRT が欠落・未知値の場合は実行が ValueError で全体停止する。診断は `ReplayResult.ca_carryover_counts`／`ca_carryover_pnl`／`ca_fractional_reference_yen` に分離出力される。EIN-1 スキーマ監査の `ex_rt_invalid`（在庫形式＝文字列 "1"/"2"/"3"/null 以外）は schema_ok に含まれ、`ex_rt_missing_for_ca` は診断件数（schema_ok 非接続）として併記される。補助入力の digest は ExRT の読み取り追加では変わらない（再凍結は在庫再取得時のみ）。
- CA-1 S6 サイジング監査（2026-12-19 配線）: 実データの正式 replay（一括・順次とも）では、SC-1 の `AlphaStopReport`・その観測列・`layer_by_date` の3点を引数 `alpha_stop_report`／`alpha_stop_observations`／`alpha_stop_layer_by_date` として**必ず供給する**（コードは未供給を拒否しないため、供給漏れは手順違反として扱う）。ゲートは入力列検証・ファイルアクセスより前に、凍結窓全体への `split_layers` 再計算で名札を照合し（Locked OOS の観測・付け替えは違反）、`locked` が報告の層別 p75 の max と同一 `math_cfg` の式から作られていること、および引数 `pmax == locked.p_max` を検証する。違反時は観測・locked・窓の側を直して最初から再実行し、監査を外して進めない。
