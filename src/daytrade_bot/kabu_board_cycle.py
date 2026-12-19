"""読み取り専用の板 1 サイクル: KabuBoardClient.fetch → P-3 validate_board。

既存の KabuBoardClient (板取得) と P-3 の validate_board (BBO 妥当性検査)
の間だけを繋ぐ。実 HTTP transport・認証・ゲートウェイ宛先・タイムアウトは
後続の配線の責務であり、本モジュールは認証情報・宛先・タイムアウト値を
受け取らず保持もせず、本番値も持たない。

境界 (本モジュールがしないこと):
- 仮想・実発注をしない。発注・取消・登録・汎用リクエストの口を持たない。
- 分足ビルダーへの取り込みをしない。
- 異常板が後段で何を意味するか (シグナル無効化等) を決めない。verdict を
  返すだけで、異常板も理由コード付きでそのまま返す (黙って捨てない・補完しない)。
- リトライ・ポーリング・sleep をしない。壁時計を読まない (now は呼び出し側が渡す)。
- ネットワーク・time・broker・paper 系モジュールを import しない。

規約:
- 入力検証は fetch 前に fail-closed (ValueError): client は KabuBoardClient、
  now は tz-aware datetime、config は BoardGuardConfig (既定値には頼らない)。
  銘柄コードの検証はクライアント自身に委ねる (重複実装しない)。
- client.fetch(code) はちょうど 1 回。例外はそのまま伝播する。
- 返った board.snapshot.code が要求コードと異なれば ValueError
  (別銘柄の verdict を返さない)。
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from daytrade_bot.kabu_board_client import KabuBoardClient
from daytrade_bot.kabu_board_parser import KabuBoard
from daytrade_bot.p3_board_guard import (
    BoardGuardConfig,
    BoardVerdict,
    validate_board,
)

__all__ = ["BoardCycleResult", "fetch_and_validate_board"]


@dataclass(frozen=True)
class BoardCycleResult:
    board: KabuBoard
    verdict: BoardVerdict


def fetch_and_validate_board(
    client: KabuBoardClient,
    code: str,
    *,
    now: datetime,
    config: BoardGuardConfig,
) -> BoardCycleResult:
    """板を 1 回取得し P-3 で検査する。異常板も ok=False の verdict 付きで返す。"""
    if not isinstance(client, KabuBoardClient):
        raise ValueError("client must be a KabuBoardClient")
    if not isinstance(now, datetime) or now.utcoffset() is None:
        raise ValueError("now must be a tz-aware datetime")
    if not isinstance(config, BoardGuardConfig):
        raise ValueError("config must be a BoardGuardConfig")

    board = client.fetch(code)  # 例外はそのまま伝播 (リトライしない)
    if board.snapshot.code != code:
        raise ValueError(
            f"board code mismatch: requested {code!r}, "
            f"got {board.snapshot.code!r}")
    verdict = validate_board(board.snapshot, now=now, config=config)
    return BoardCycleResult(board=board, verdict=verdict)
