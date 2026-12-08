# daytrade-bot — 日本株デイトレbot（フェーズ0土台）

## 目的
日本株（東証プライム高流動性銘柄）専用のデイトレードbotを、**決定論的コードのみ**で構築する。
LLM（agy / Claude / Muse）は設計・実装・監査・引け後の分析にだけ使い、**発注ホットパスには一切入れない**。
対象外：暗号資産（ユーザー裁定 2026-12-07 で恒久的に対象外）、米国株、FX。

調査の正：`~/workspace/daytrade-bot-research-20261207/REPORT.md`／判断記録：同 `DECISIONS.md`
公式裏取り：[VERIFY.md](VERIFY.md)／計画：[PLAN.md](PLAN.md)

## アーキテクチャ分離（重要）
| 層 | 置き場所 | 内容 |
|---|---|---|
| 売買コア / バックテスト / Paper / 監視・Watchdog | **Linux（Muse VM）側** | 本リポジトリの全コード。戦略・Risk Gate・状態機械・監査ログはここで完結 |
| kabuステーション常駐＋localhost API中継 | **Windows（ユーザーの既存Windows PC）側** | kabuステーション本体と、localhost:18080/18081 への中継だけを行う薄いゲートウェイ。VM側からは Tailscale 経由で叩く想定 |

- VM 内に Windows アプリを入れる前提にはしない。
- **Windows が要るのはフェーズ1（実データPaper）以降**。フェーズ0（バックテスト基盤）は Linux のみで完結する。
- `broker_kabu.py` はゲートウェイ境界のインターフェース定義のみ。実発注コードは存在せず、フェーズ0/1用クライアントは無効化実装（呼ぶと即エラー）。

## 取引の前提（裏取り済み）
- 証券：三菱UFJ eスマート証券 kabuステーションAPI（Professionalプラン）
- 現物・通常信用の手数料0円条件は **SOR指定（Exchange=9）**。デイトレ信用（`CashMargin=2/3, MarginTradeType=3`）はAPI発注可
- データ：J-Quants API（日足はプラン内。**分足は ¥5,500/月のアドオン** — 要判断、PLAN参照）
- 時間帯：15:25–15:30 プレ・クロージング（約定なし）→ 新規停止 15:18／強制決済 15:20／ノーポジ確認 15:23

## ブラックリスト（二重防御）
ユーザー裁定（2026-12-07）：**ソフトバンク及びその系列会社は恒久除外**。
- 正：[config/blacklist.yaml](config/blacklist.yaml)（9984 ソフトバンクグループ、9434 ソフトバンク、4689 LINEヤフー、4498 サイバートラスト、2148 アイティメディア、7036 イーエムネットジャパン、3092 ZOZO、2678 アスクル）
- 1層目：`universe.filter_universe()` がユニバース選定で除外
- 2層目：`risk_gate` が発注直前に再チェック（決済注文でも通さない）
- YAMLが読めない環境でも組み込みフォールバックで必ず弾く（fail-closed）

## リスク上限（割合ベース、金額は後決め可能）
| 項目 | 既定 | ハードシーリング |
|---|---|---|
| 1トレード最大損失 | 資金の 0.5% | 1% |
| 日次最大損失 | 1.5%（到達でキルスイッチ） | 3% |
| 月次最大損失 | 5%（到達で全面停止） | 10% |
| 1注文の最大名目 | 50% | 100% |
| 同時保有総額 | 100% | 150% |

## フェーズとゲート
- **フェーズ0**：基盤＋バックテスト（実資金0円、Linuxのみ）
- **フェーズ1**：リアルタイムPaper（実資金0円、Windowsゲートウェイ要）
- **フェーズ2**：マイクロ本番（現物最小単元、最大許容損失15,000円）
- **フェーズ3**：定常運用 — **資金額は未決定**（フェーズ2結果を見て判断）

| ゲート | 移行条件（要約） |
|---|---|
| G1（→Paper） | OOS（直近1年以上・150–300トレード以上）で、コスト2倍負荷でも純益>0、PF≧1.25、最大DD<8%。パラメータ±20%で急落しない |
| G2（→マイクロ本番） | Paper最低20営業日・100トレード以上、クラッシュ0、Reconciler不整合0、15:23残建玉0、レート制限エラー0、損益分布がOOSから大きく劣化しない |
| G3（→定常資金） | マイクロ本番100約定以上、実測スリッページを反映した再計算でも期待値>0（平均純期待値 > 往復実コストの1.5倍） |

## 実行方法（フェーズ0）
```bash
cd ~/workspace/daytrade-bot
python3 -m unittest discover -s tests -v   # pytest 未導入環境でも動く構成 (pytest でも実行可)
```

## ディレクトリ
- `src/daytrade_bot/config.py` — 割合ベース設定＋ハードシーリング、コスト前提、呼値のJPX公式表（TOPIX500区分付き）
- `src/daytrade_bot/blacklist.py` — ブラックリスト読み込み（fail-closed）
- `src/daytrade_bot/universe.py` — ユニバース入口フィルタ
- `src/daytrade_bot/risk_gate.py` — 発注前チェック＋キルスイッチ＋強制決済タイマー（動作する中核）
- `src/daytrade_bot/strategy_orb.py` — ORBシグナル（純粋関数、パラメータ3個）
- `src/daytrade_bot/backtester.py` — 保守的コスト/約定モデル（動作する中核）
- `src/daytrade_bot/paper.py` — LivePaperAdapter インターフェース＋インメモリ実装
- `src/daytrade_bot/broker_kabu.py` — Windows薄ゲートウェイ境界のインターフェースのみ（実発注なし）
- `config/blacklist.yaml` — 取引禁止銘柄の正
- `tests/` — risk_gate / backtester / blacklist の最小テスト（各テストに退行条件コメント付き）
