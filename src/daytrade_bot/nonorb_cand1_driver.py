"""SP-19 N4: CAND1 (RVOL×VWAP押し目ロング) の純粋な日次意図ドライバ。

SP-19 技術裁定 N4 だけを実装する。N3 の封印入力
(ein2_evaluation_inputs.Cand1TurnoverDayInput、1銘柄1営業日分) と
VwapPullbackParams (直接、または N1 の NonOrbBinding 経由) から
vwap_pullback.evaluate_day を回し、エントリー適格なシグナルだけを
PluginOrderIntent (現物ロング buy) に変換して返す。

入力の信頼境界:
  - 入力は必ず require_official_cand1_turnover_input を最初に通す。
    ビルダー (Ein2EvaluationInputBuilder.build_cand1_turnover_inputs) 以外で
    作られた入力・封印なし/外部封印の入力・無関係なオブジェクトは
    ValueError で拒否し、黙って受け入れることはしない (fail-closed)。
  - params は VwapPullbackParams のみ。candidate_id は CAND1-E0 / CAND1-E4 の
    完全一致に加え、vwap_pullback の台帳照合 (_cand1_spec) で CAND1 仕様として
    解決できることを要求する。CAND3 のパラメータ・バインディングは ValueError。

責務の範囲:
  - 本ドライバはシグナル層だけを担う。数量 (サイジング)・約定・決済・
    ポートフォリオ制約 (C-1、ヒート、Npos、出来高参加率キャップ) は
    すべてリプレイ側 (N6 で配線) の責務であり、ここでは扱わない。
  - 純粋関数のみ。リプレイ本体を import せず、市場データファイル・
    試行台帳 (ledger)・ファイル・ネットワークに一切触れない。
  - 適格性の判定は vwap_pullback 側 (_signal_from) が既に行っている
    (qmax_below_lot / signal_after_entry_cutoff / stop_not_positive)。
    本ドライバのフィルタは「entry_eligible が True のものを残し、
    to_order_intent で変換する」だけであり、独自の条件を足さない。
    evaluate_day・to_order_intent の ValueError は捕捉せずそのまま伝播させる。

先着1件への切り詰めをしない理由 (裁定事項):
  候補文書の「1銘柄1日1意図」ロックは約定時点 (fill 時点) のロックであり、
  シグナル層の制約ではない。ドライバ側で先頭シグナルだけに切り詰めると、
  先頭シグナルがリプレイ側で約定拒否 (C-1・ヒート・出来高キャップ等) された
  場合に、その日の後続シグナルまで消えてしまう。裁定はこの先着切り詰めを
  明示的に退けた。したがって本ドライバは適格シグナルを evaluate_day の順
  (シグナル時刻昇順) のまま全件返す。同日1回ロックの適用は N6 (凍結後) の
  リプレイ側の作業である。

未来参照の安全性:
  未来参照なしの性質は evaluate_day / _features_at に由来する。バー t の
  特徴量は当日の t までのバー (VWAP・sigma・tau* は t-1分まで) と、
  過去日の同じ時計時刻までのバーだけから作られる。本ドライバは
  シグナル列を順序を保ったまま絞り込み変換するだけで、独自の先読みを
  一切加えない (t より後のバーは t 以前の意図に影響しない)。

Replay への配線 (N6) は範囲外。replay.py ほか既存ファイルは変更しない。
"""
from __future__ import annotations

from . import vwap_pullback as vp
from .ein2_evaluation_inputs import require_official_cand1_turnover_input
from .nonorb_binding import NonOrbBinding
from .nonorb_preregistry import NONORB_REGISTRY
from .strategy_plugin import PluginOrderIntent
from .vwap_pullback import VwapPullbackParams

CAND1_CANDIDATE_IDS: tuple[str, str] = ("CAND1-E0", "CAND1-E4")


def _require_cand1_candidate_id(candidate_id: object, what: str) -> str:
    if not isinstance(candidate_id, str) or candidate_id not in CAND1_CANDIDATE_IDS:
        raise ValueError(f"{what} must be one of {CAND1_CANDIDATE_IDS}: "
                         f"{candidate_id!r}")
    return candidate_id


def cand1_intents_for_day(sealed_input,
                          params: VwapPullbackParams
                          ) -> tuple[PluginOrderIntent, ...]:
    """封印入力 1銘柄1日分から CAND1 の適格意図を evaluate_day 順で全件返す。

    先着1件への切り詰めはしない (同日1回ロックは約定時点のロックで N6 の責務)。
    非正式入力・不正 params は ValueError。evaluate_day / to_order_intent の
    ValueError は捕捉せず伝播させる (fail-closed)。
    """
    verified = require_official_cand1_turnover_input(sealed_input)
    if not isinstance(params, VwapPullbackParams):
        raise ValueError(f"params must be VwapPullbackParams: "
                         f"{type(params).__name__}")
    cid = _require_cand1_candidate_id(params.candidate_id, "params.candidate_id")
    # 台帳照合: candidate_id が事前登録どおりの CAND1 仕様に解決できること。
    vp._cand1_spec(cid, NONORB_REGISTRY)

    signals = vp.evaluate_day(params, verified.code, verified.evaluation_day,
                              verified.today_bars, verified.past_days)
    # SP-19 N6: CAND1 のストップ規約は候補登録どおり終値確定→次バー open。
    # to_order_intent の既定 (intrabar_low) を close_confirm へ差し替える。
    from dataclasses import replace as _replace
    return tuple(_replace(vp.to_order_intent(s), stop_trigger="close_confirm")
                 for s in signals if s.entry_eligible)


def cand1_intents_for_binding(sealed_input,
                              binding: NonOrbBinding
                              ) -> tuple[PluginOrderIntent, ...]:
    """N1 バインディング (CAND1-E0 / CAND1-E4) 経由の入口。cand1_intents_for_day へ委譲する。"""
    if not isinstance(binding, NonOrbBinding):
        raise ValueError(f"binding must be NonOrbBinding: {type(binding).__name__}")
    cid = _require_cand1_candidate_id(binding.candidate_id, "binding candidate_id")
    if not isinstance(binding.params, VwapPullbackParams):
        raise ValueError(f"binding params must be VwapPullbackParams: "
                         f"{type(binding.params).__name__}")
    if binding.params.candidate_id != cid:
        raise ValueError(f"binding params candidate_id {binding.params.candidate_id!r} "
                         f"!= binding candidate_id {cid!r}")
    return cand1_intents_for_day(sealed_input, binding.params)
