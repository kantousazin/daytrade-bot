# SOR2_API_SPEC.md — SOR-2 公開OpenAPI・公開約款の範囲での仕様照合（2026-12-19確定）

出典（2026-12-19 司令塔が一次取得して照合）:
- 公式OpenAPI v1.5 `kabu_STATION_API.yaml`（https://raw.githubusercontent.com/kabucom/kabusapi/master/reference/kabu_STATION_API.yaml、info.version="1.5"、取得ファイル sha256=d8440231874c0093ba9f51cce619428bccdb394e7c29a89f614721e1f4051985、照合用コピー `~/workspace/daytrade-bot-sor2-20261219/kabu_STATION_API_v1.5.yaml`）
- 公式「SOR取引・MSプール取引及びPTS取引約款」（https://kabu.com/pdf/Gmkpdf/info/press_20250829_2_02.pdf、5ページ）

未記載項目は推測で定義しない。本書の「未提供／未確認」は、公開資料の範囲で確定できないという意味であり、検証環境・説明書での確認（SOR-4）で更新されうる。

## 1. 執行先（約定市場）フィールド — 注文照会 `OrdersSuccess`

| 項目 | 確定内容 |
|---|---|
| トップレベル `Exchange` | integer。注文の市場コード（1=東証／3=名証／5=福証／6=札証／9=SOR／27=東証+／2=日通し／23=日中／24=夜間）。これは発注時に指定した市場区分であり、約定が実際に成立した市場（執行先）ではない |
| トップレベル `ExchangeName` | string。市場名（例のレスポンスでは Exchange=27 で「東証＋プ」） |
| 明細 `Details[].ExchangeID` | string。説明は「取引所番号」のみで、値の定義表・市場との対応表はOpenAPI内に存在しない。例示は受付明細（RecType=1）で全ゼロGUID。約定明細（RecType=8）で執行先を表すかは未記載のため、執行先フィールドとしては採用しない（推測定義禁止） |
| その他の執行先フィールド | OpenAPI全域に「約定市場」「執行先」を表す名前付きフィールドは存在しない。約款にもAPIフィールド定義はない（SOR／PTS／ダークプール／MSプールの定義のみ） |

確定結論: **約定ごとの実執行先（東証／ODX／JAX／JNX(X)／MSプール等）は、公開OpenAPI v1.5では取得可能なフィールドとして提供されていない（SOR-5では UNAVAILABLE として扱う）**。画面・帳票の「市場」欄自動化は従来裁定どおり不採用。

## 2. 約定価格の型 — 小数許容

| 項目 | 確定内容 |
|---|---|
| `OrdersSuccess.Price` | type=number, format=double |
| `Details[].Price` | type=number, format=double |
| `OrderQty` / `CumQty` / `Details[].Qty` | いずれも type=number, format=double |
| 例示 | 公式exampleの Price は 704.5（小数） |

確定結論: **約定価格はスキーマ上 double で小数が許容される**（整数制約なし）。したがって受入側は小数価格を前提に設計する（SOR-3の型点検対象）。ただし、実際にサブティック約定が発生するか・その刻みは、スキーマからは確定しない（SOR-4の検証環境確認事項のまま）。

## 3. 部分約定の明細表現

- 約定は明細 `Details[]` の `RecType=8`（約定）レコードで表され、レコードごとに `Price`／`Qty`／`ExecutionID`／`ExecutionDay`／`Commission`／`CommissionTax` を持つ。部分約定は RecType=8 レコードの複数出現で表現される。
- トップレベル `CumQty` が累計約定数量。残数量を表す専用フィールドは注文照会には無く、残数量 = `OrderQty` − `CumQty` で導出する（保有照会 `PositionsSuccess.LeavesQty` は建玉の残数量であり注文の残数量ではない）。
- 明細の生成順序は `SeqNum` の大小で保たれる（通番とは限らない旨が明記されている）。

## 4. IOC失効・期限切れの明細表現

- 執行条件は注文・明細とも `OrdType=6` が IOC。
- 失効は明細 `RecType=7`（失効）、期限切れは `RecType=3`（期限切れ）で表される。明細種別の全値: 1=受付／2=繰越／3=期限切れ／4=発注／5=訂正／6=取消／7=失効／8=約定。
- トップレベル `State`／`OrderState=5`（終了）は「発注エラー・取消済・全約定・失効・期限切れ」を全て含むため、**State=5 だけでは失効と全約定を区別できない**。区別は必ず Details の RecType で行う。
- **`OrderQty` は注文期限切れ・失効でもゼロにならない**（OpenAPIの OrderQty 説明に明記）。失効判定に OrderQty を使ってはならない。

## 5. 約款の範囲

約款は SOR（複数市場のうち最良価格で約定できると思われる市場を自動選択する注文形態）・PTS・ダークプール・MSプールの定義と障害時の取扱いを定めるのみで、注文種別ごとのルーティング細目・プルバック条件・APIレスポンス仕様は含まれない。これらは未確認のまま SOR-4（説明書・検証環境）へ残す。

## 6. 未確認事項の更新（SOR-2完了時点）

解消:
- APIに執行先フィールドがあるか → 公開OpenAPI v1.5には約定ごとの実執行先フィールドは無い（Exchange は指定市場、ExchangeID は定義表なしで採用不可）。SOR-5では執行先は UNAVAILABLE 前提で設計する。
- 約定価格の型 → double（小数許容）が確定。SOR-3はこの前提で実施する。
- 部分約定・IOC失効の明細表現 → RecType=8 の複数レコード／RecType=7 で確定。残数量は OrderQty−CumQty の導出。

残置（SOR-4等）:
- 注文種別・時間帯・気配状態ごとの実際のルーティング／プルバック／失効挙動（約款・OpenAPIでは確定不可）
- `Details[].ExchangeID` が約定明細で何を表すか（定義表が公開資料に無い）
- 本bot対象銘柄でサブティック約定が実際に発生するか、その刻み
- 6接続先の実稼働状況
