# EIN-5③ OOS開封の片側記録からの復旧手順書

対象：Locked OOS の開封記録が、金庫（`OosVault` の JSONL）と試行台帳（`TrialLedger` の JSONL）の片方だけに残った状態、またはどちらかのファイルが読めなくなった状態。
根拠：`src/daytrade_bot/g1_runner.py`・`src/daytrade_bot/trial_ledger.py`・`src/daytrade_bot/ein4_digest_gate.py` の現行コード（2026-12-16 時点）と、EIN-4独立レビュー MINOR-3（`~/workspace/daytrade-bot-ein4-claude-review-20261216/response.md`）。MINOR-3 にある「金庫記録には試行キーがない」という指摘は EIN-5① で解消済みのため、本書では現行コードの記述を正とする。
本書は手順書であり、修復ツールは現時点で存在しない。本書に書かれていない操作でファイルを直さないこと。

---

## 1. 前提：現行の開封順序

OOS を開封する経路は、次の4つのランナーだけである（`_open_oos_record` を呼ぶのはこの4つだけで、テストの AST 検査で固定されている）。4つとも `_open_oos_record` を1回だけ通り、以下の順に処理する。ただし、開封前の検証と開封後の段階はランナーごとに違う。

| ランナー | 開封前の検証（ランナー側、`_open_oos_record` より前） | 開封後の段階（この順。失敗時の `stage`） |
|---|---|---|
| `open_and_run_oos` | `days` が空でないこと | `normal`（`run_layer`） |
| `open_and_run_oos_full` | `days` が空でないこと、`cost2x_config(cost_cfg)` の生成 | `normal`（`run_layer`）→ `cost2x`（コスト2倍設定の `run_layer`）→ `sensitivity`（`run_sensitivity`） |
| `open_and_run_oos_full_with_sp3` | `days` が空でないこと、`expected_oos_days` との照合（`_check_expected_oos_window`：非空・全要素 date（datetime 不可）・厳密昇順・`days` の営業日列と順序込みで完全一致）、`math_cfg.capital_c2` が有限で正の Decimal、`cost2x_config(cost_cfg)` の生成 | `normal`（`_run_layer_result` によるリプレイ1回と `compute_metrics` の集計照合）→ `cost2x` → `sensitivity` → `sp3`（`compute_stationary_bootstrap`） |
| `open_and_run_oos_full_with_diagnostics` | SP-3 版と同じ検証に加えて、`math_cfg.max_positions_npos` が bool でない int で `SP4_MIN_MAX_POSITIONS` 以上 | SP-3 版と同じ4段階 → `v1_control`（`run_control_test`）→ `sp4`（`compute_sp4_diagnostic`） |

1. 事前検査（取引区間の外で行う）：上表のランナー側の検証。続いて `_open_oos_record` の中で、`trial_ledger`／`evaluator_hash`／`rule_spec_hash` が None でないこと、`_is_same_ledger_file` で台帳と金庫が同じファイルではないこと。ここで失敗すると開封されない（金庫・台帳とも記録なし）。
2. `with trial_ledger.transaction():` で台帳に排他 flock をかけ、以下を区間内で行う。
   1. `_check_trial_ledger_limits`：`check_oos_unseal_digests`（受入照合。digest 三つ組、同じ試行キーの IS 記録、Stage 2 completed、系統・candidate_id・exit_variant の一致を確認する）→ 台帳側の開封件数が上限（全体4回・同一系統2回）未満かを確認 → 区間内で読んだ (全体件数, 系統件数) を返す。
   2. `vault._open(..., expected_total, expected_family)`：金庫に排他 flock をかける → 全体を読む（末尾改行の検査、JSON の解析）→ **金庫の件数を台帳の件数と照合する** → 金庫側の上限を判定する → 1行を追記 → `flush` → `os.fsync`。
   3. `_record_trial_unseal` → `TrialLedger.record("oos_unseal", ..., stage=3)`：同じ受入照合をもう一度行う → 1行を追記 → `flush` → `os.fsync`。
3. 区間を出たあとで、上表の開封後の段階を順に実行する。各段階は個別に `try/except Exception` で包まれており、段階で Exception が出ると、その段階で止まって後段は実行しない（リプレイの再実行も再開封もしない）。送出されるのは、本体段階（`normal`／`cost2x`／`sensitivity`）では `OosPostOpenError`、診断段階（`sp3`／`v1_control`／`sp4`）ではサブクラスの `OosDiagnosticError` である（SP-7。元の例外は `__cause__`）。開封前の検証、`_open_oos_record` 自体の例外（上限超過・台帳の入出力障害など）、KeyboardInterrupt などの BaseException は包まれず、そのまま伝わる。

押さえておく点：
- **2ファイル間の原子性は主張しない。** コードは巻き戻しをしない。台帳の `transaction` も直列化のための区間であり、区間内で追記した行は例外が起きても残る。
- 金庫に書いたあと台帳に書く前に失敗すると、金庫にだけ1件多く残る。次回の開封は 2.2 の件数照合で止まり、新しい枠は消費されない（止まる側に倒れる）。
- 金庫記録の欄：`kind="oos_unseal"`、`dataset_digest`、`strategy_family`、`open_index_total`、`open_index_family`、`opened_at`、`aux_dataset_digest`、`rolls_digest`、`evaluator_hash`、`rule_spec_hash`、`candidate_id`（None 可）。**`exit_variant` は金庫には記録されない**（台帳にのみ記録される）。
- 開封上限の件数は、金庫・台帳ともに `count_oos_unseals`（`kind=="oos_unseal"` かつ分足 `dataset_digest` が一致する行の数。系統を指定した場合はその系統だけ）で数える。aux・rolls・試行キーは件数のキーに含まれない。

## 2. 無条件の再試行は禁止。先に止めて証拠を残す

開封経路で例外が出たら、**同じコマンドを再実行しない。**

理由：
- 台帳の fsync で失敗した場合や開封後の段階（§1 の3）で失敗した場合、記録は両方のファイルに1件ずつ残っており件数は一致している。この状態で再試行すると照合を通過し、**新しい枠を1つ余分に消費する**（台帳と金庫の両方で2件目が計上される）。
- 件数が食い違っている間は次回の開封が止まるので安全側である。しかし、ファイルを直したりパスを変えたりと状態を変えてから再試行すると、すでに行った開封の上に**二重に開封する**おそれがある。
- 結果を得るために `run_layer` を OOS の日付に直接かけるのは、記録を伴わない OOS 実行にあたるため禁止する。

最初に行うこと（すべて読み取りのみ。ファイル本体は開かない・編集しない）：
1. 該当する `dataset_digest` について、OOS開封経路（`open_and_run_oos*` を呼ぶ処理すべて）を止める。
2. 金庫ファイルと台帳ファイルを、それぞれ読み取り専用のコピーとして残す（例：`cp --preserve=all <src> <incident_dir>/` のあと `chmod a-w`）。
3. 両方の原本とコピーについて `sha256sum` を取り、さらに `stat`（サイズ・mtime・inode）を記録する。
4. 例外のトレースバック全文、実行したコマンドと引数（金庫と台帳の実パスを含む）、発生時刻（JST）、ホスト名を記録する。
5. 原本の末尾バイトが改行かどうかを確認する（例：`tail -c 1 <file> | xxd`）。

## 3. 状態の切り分け

以下の判定は証拠コピーに対して行う。参照用の件数取得には公開 API の `OosVault(path).open_count(digest[, family])`、`TrialLedger(path).oos_open_counts(digest[, family])`、`TrialLedger.summary(digest)["k_oos"]` が使える（どれも読み取り専用。ただし (d)(e) の状態では同じ例外で失敗する）。

| 状態 | 次回開封で止める検査と実際の例外 |
|---|---|
| (a) 金庫だけ1件多い | 台帳の照合と上限判定は通過し、`vault._open` 内の件数照合で `ValueError: OOS vault/trial ledger count mismatch: vault total=N+1 family=…, trial ledger total=N family=…`。全体件数がずれているため、どの系統で試みても止まる（台帳側の上限に先に当たる場合は後述の `OosOpenLimitExceeded` になる）。 |
| (b) 台帳だけ1件多い | 同じ件数照合で `count mismatch`（金庫の total が台帳より小さい）。台帳側の件数が上限に達していれば、金庫に触れる前に `OosOpenLimitExceeded: OOS open limit reached in trial_ledger: total … >= 4`（系統の場合は `… in trial_ledger for family X: … >= 2`）。 |
| (c) 全体件数は同じで系統の配分が違う | 件数がずれている系統で開封を試みたときだけ `count mismatch` で止まる。**件数が一致している系統（まだ開封のない系統など）では照合を通過して開封できてしまう。** また件数がすべて一致していても、試行キーの食い違いはコードでは検出されない。コードでは止まらない部分があるため、運用で停止する。 |
| (d) 最終行に改行がない（部分行を含む） | 金庫の場合：`ValueError: vault does not end with a newline; refusing to append to a possibly incomplete final line`（`open_count` でも同じ）。台帳の場合：`ValueError: ledger does not end with a newline; refusing to append …`。台帳の検査は取引区間内の受入照合で行われ金庫より先なので、金庫には触れない。**台帳のこの状態は OOS だけでなく IS の記録（`record` すべて）も止める。** |
| (e) JSON オブジェクトでない行・壊れた JSON | `ValueError: vault line must be a JSON object`／`ValueError: ledger line must be a JSON object`。壊れた JSON は `json.JSONDecodeError`（ValueError の派生）。1行ずつ `json.loads` するため、メッセージ中の行番号は常に「line 1」で、ファイル上の行は示さない。該当行は証拠コピーを見て人手で特定する。 |
| (f) fsync の例外で書けたかどうか不明 | 金庫の fsync 失敗：`OSError` がそのまま上がり、台帳には書かれない。金庫の行が残っているかどうかは不明（後で読んで確かめる）。台帳の fsync 失敗：金庫には記録済みで、台帳の行は残っているかもしれないし、残っていないかもしれない。いずれも `run_layer` は実行されていない。確かめた結果に応じて「両側一致」「(a)」「(d)」のどれかへ振り分ける。 |
| (補) 両側とも記録済みだが結果がない（または一部しかない） | 台帳の fsync 失敗のあとに行が残っていた場合や、区間を出たあとの開封後の段階（§1 の3）で例外が出た場合。件数は一致しているので、**コードは何も止めない**。再試行すると新しい枠を消費する（§2）。 |

(a) は通常の経路で起こりうる（台帳への追記前後の入出力障害、プロセスの強制終了、内部 `_open` の直接呼び出し）。(b)(c) は現行の順序（金庫が先）では通常の経路で生じない。生じる可能性があるのは、金庫ファイルの喪失、別パスの金庫を指定したこと、バックアップからの巻き戻し、新規作成直後の電源断（ディレクトリを fsync していないため。未証明）。**(b) を見たら、まず別パスの金庫を使っていないかを確認する**（金庫の正規パスは未固定、§7）。

## 4. 保守の原則

1. 開封枠は**消費済みとして扱う**。片側にしか記録がない開封も、結果が得られなかった開封も1回として数える。
2. append-only の行は**削除しない・書き換えない**（壊れた行も含む）。
3. OOS の結果を見たかどうかで扱いを変えない（「見ていないから戻してよい」とはしない）。
4. 上限のカウンタを**戻す向きの修復はしない**。直すとしても件数が増える向き（足りない側を補う）に限る。
5. 内部の `OosVault._open` を直接呼ぶことは、通常の手順にしない（受入照合を迂回し、新しい開封行を書く）。

## 5. 状態ごとの復旧手順

### 現行コードのままで対処が完結する状態
- **(f) を確かめた結果、両側の記録が一致していた場合（両方に行がある、または両方にない）／(補)**：ファイルは直さない。両方に行がある場合、その開封は消費済みとして扱う。
  - ランナー経由の開封で、開封後の本体段階または診断段階が Exception で失敗した場合（SP-7）は、送出された `OosPostOpenError`（診断段階はサブクラス `OosDiagnosticError`）の `stage` で失敗した段階を確かめ、属性から開封記録 `record` と完了済みの段階の結果（`metrics`／`metrics2x`／`sensitivity`。未完了の段階は None、元の例外は `__cause__`）を回収する。回収した完了済みの結果は、トレースバックのフレーム局所変数を出力しない形で事故記録に残す。
  - **失敗した段階以降の結果は失われたものとして扱う。** 感度の途中結果は保持されない（`stage` が `sensitivity` なら感度は丸ごと None）。診断段階で失敗した場合、その診断と後段の診断は未計算のままで、値を補わない。(f) のように開封後の段階に入る前に止まった場合や、BaseException で止まった場合は、例外から回収できる結果はなく、その開封の結果はすべて失われたものとして扱う。
  - 例外を別プロセスから受け取る場合（pickle で運ばれる場合）、型・`stage`・`record`・`metrics`・`metrics2x`・`sensitivity`・文言は保たれるが、`__cause__`（元の例外）とトレースバックは運ばれない。元の例外の内容は送出した側のプロセスで記録する。
  - 記録済みの開封から、失われた段階の結果だけを再計算する公開経路は存在しない。改めて実行する場合は、**新しい枠を消費する新規の開封**としてユーザーの判断を得てから `open_and_run_oos_full_with_diagnostics` で行い、事故記録に「再開封」と明記する（消費した枠の数も §7 のとおり残す）。この経路は §1 の表のとおり `expected_oos_days`（確定済みの Locked OOS 窓）と `math_cfg.max_positions_npos` の開封前検証を要する。
- **(f) を確かめた結果が (a) または (d) だった場合**：それぞれの手順に従う。

### (a) 金庫だけ1件多い：既定は開封停止。限定的に、現行 API で台帳側を補える
- 既定の扱い：後述の専用修復経路ができるまで、その `dataset_digest` の開封を止めておく。現行コードのままでも安全側（件数不一致で止まる）にある。
- 限定手順（**ユーザーの明示承認が必要**）：公開 API の `TrialLedger.record("oos_unseal", ...)` で、台帳に足りない1件を補う。件数が増える向きで、append-only で、`record` が受入照合をもう一度行うので、受入条件を満たさない記録は拒否される。ただし次の制約があるため、通常の手順ではない。
  - 補った行が補完であることを示す欄を付けられない（監査の印がない）。`recorded_at` は補った時刻になる。
  - 冪等ではない（2回呼ぶと2件になる）。
  - 試行キーの照合は人手で行う。
  - 手順：①金庫の証拠コピーで、台帳に対応する行のない `oos_unseal` 行を、試行キー（`dataset_digest`／`evaluator_hash`／`rule_spec_hash`／`candidate_id`）、`aux_dataset_digest`／`rolls_digest`、`strategy_family` の一致で1件に特定する（位置で決めつけない）。②`exit_variant` は金庫にないため、台帳にある同じ試行キーの `candidate_eval` から取る。③`with ledger.transaction():` の中で `ledger.oos_open_counts(d)` と系統件数が、金庫の件数より1少ないことを確かめる。違っていたら中止する。確かめたらその区間内で `record` を1回だけ呼ぶ（`stage=3`、値は①②で得たもの）。④§6 の検証を行う。`record` が受入照合で拒否した場合（IS が後から rejected になった場合など）は、補わずに専用修復経路を待つ。

### (b)(c)(d)(e) は現行コードでは安全に復旧できない：専用修復経路の実装と独立レビューが前提で、それまで開封停止
- (b)：金庫に追記する公開 API はない（`_open` は内部専用で、新しい開封を書いてしまう）。
- (c)：コードでは止まらない系統があるため、その `dataset_digest` を運用で全面停止する。
- (d)(e)：ファイルを直すには、行の削除・書き換え・改行バイトの付加のどれかが必要で、append-only の原則に触れる。台帳の (d)(e) は IS の記録も止めるので、影響範囲を事故記録に残す。

専用修復経路が満たすべき条件：
1. 台帳の `transaction` と金庫の排他 flock を、開封経路と同じ順（台帳 → 金庫）で両方保持したまま判定と追記を行う。修復中は OOS の実行（`run_layer`）をしない。
2. 片側だけの記録を、試行キー＋digest 三つ組＋`strategy_family`（＋台帳の `exit_variant`）で特定し、反対側に対応する記録がないことを確認してから補う。補う行は `record` と同じ受入照合を通す。
3. 冪等であること：同じ修復を2回実行しても2件目を書かない（修復記録に元行を識別する情報を持たせ、すでにあれば何もしない）。
4. 監査記録：修復であることを示す欄、事故ID、元ファイルの sha256、実行者、時刻。件数を数えるのは引き続き `count_oos_unseals` の単一実装だけとし、修復行が件数から漏れないようにする（`kind` を変える場合は、集計規則を単一実装の中で同時に直す）。
5. 上限を戻さない：修復の前後で、全体件数・系統件数がどの `dataset_digest` についても減らないこと。判読できない行・部分行は、保守的に開封1件として数える。原本のバイト列は改変せずに保全する。
6. 既定は dry-run（判定と予定する追記の表示だけ）とし、実行は明示的なフラグと承認があるときに限る。
7. 修復後に §6 の検証を自動で行い、失敗したら停止する。
8. (a)〜(f) と (補) の各状態を再現する一時ファイルテストを用意し、独立レビューを通す。

## 6. 復旧後の検証

比較する対象は、§2 で残した**証拠コピー**と**現在の原本**。
1. 両方のファイルが改行で終わり、すべての行が JSON オブジェクトであること（`open_count`／`oos_open_counts`／`summary` が例外を出さずに返ること）。
2. 対象の `dataset_digest` について、金庫の `open_count(d)` と台帳の `oos_open_counts(d)`（＝`summary(d)["k_oos"]`）が一致し、出てくる全系統で `open_count(d, fam)` と `oos_open_counts(d, fam)` が一致すること。
3. `oos_unseal` 行の対応：試行キー（4欄）、`aux_dataset_digest`／`rolls_digest`、`strategy_family` の組を多重集合として比べ、金庫と台帳で一致すること（件数が一致しているだけでは試行キーの食い違いを検出できないため）。EIN-5① より前の形式で試行キーを持たない金庫記録があれば、照合できないことを事故記録に残す。
4. append-only が守られていること：証拠コピーのバイト列が、現在の原本の先頭部分とそのまま一致していること（`cmp -n <証拠のサイズ> <証拠> <原本>`）。
5. 件数が事故前より減っていないこと。
6. テスト：この環境では pytest 未導入のため `python3 -m unittest discover -s tests` で全体を実行する（対象は `tests/test_ein4_oos_wiring.py`／`test_ein4_ledger_transaction.py`／`test_ein4_trial_ledger_wiring.py`／`test_ein5_trial_identity.py`／`test_g1_runner.py` を含む）。これは**コードの退行確認であり、実ファイルの健全性の証明ではない**。実ファイルの確認は 1〜5 で行う。

## 7. 事故記録に残す項目

事故ID、発生時刻（JST）、ホスト、実行コマンドと引数、**金庫と台帳の実パス**、例外の全文、§3 の判定結果と根拠、証拠コピーの置き場所と sha256／stat、修復前後の全体件数・系統件数、補った行の全内容（どの手順で補ったか）、ユーザー承認の有無と日時、§6 の各項目の結果、再開封したかどうかと消費した枠の数、未解決の点。

正規パスについて：
- 台帳の正規パスはコードで決まっている：`TRIAL_LEDGER_RELATIVE_PATH = data/trial_ledger.jsonl`（`TrialLedger.for_project(project_root)` で開く）。
- **金庫の正規パスはまだ決まっていない。** `OosVault(ledger_path)` は呼び出し側が渡したパスをそのまま使い、src 内に `OosVault` を生成する CLI はない。EIN-5②（実データ用 OOS CLI の作成時に、台帳と金庫を正規パスへ固定する）は未完了である。そのため別パスの金庫を指定すると (b) と同じ形で止まりうる。逆に、台帳と金庫を両方とも新しいパスにした組み合わせでは、カウンタが実質的にリセットされることを防げない。②が終わるまでは、事故記録に必ず実パスを残す。

## 8. 未証明の事項

- 電源断の挙動。とくに新規作成したファイルについてはディレクトリの fsync をしていないため、ファイルそのものが消えうる。両ファイルが同時に消えた場合のリセットは防げない。
- 2ファイル間の原子性（主張しない）。
- fsync 失敗のあと、ページキャッシュ上の行がディスクに残るかどうか。
- 台帳の fsync 失敗後に再試行したときの冪等性（現行は冪等ではない。§2）。
- flock がネットワークファイルシステム上で効くかどうか。
- 試行キーの照合で防げるのは、記録の流用と試行が特定できなくなることまでである。`evaluate_g1` に渡す記録が本物かどうか（Mapping の実在証明）は主張しない。
- §5 (a) の限定手順は、実ファイルでも一時ファイルでも、まだ一度も実行・検証していない。
