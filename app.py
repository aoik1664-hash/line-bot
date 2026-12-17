# app.py
#
# LINE ボット（Flask / line-bot-sdk v3）。Render で公開する。
#
#   GET  /          : ヘルスチェック（"OK"）。UptimeRobot などの監視用
#   POST /callback  : LINE の Webhook。友だちが「ID」と送ると、そのユーザーIDを返信する
#   POST /notify    : タブレットやラズパイから通知を受け取り、LINE に push 送信する（今回追加）
#
# 環境変数（Render の Environment に設定する）
#   LINE_CHANNEL_SECRET        … 既存
#   LINE_CHANNEL_ACCESS_TOKEN  … 既存
#   NOTIFY_TOKEN               … 新規。/notify を呼ぶ側と同じ秘密の文字列（長いランダムな文字列にする）
#   LINE_USER_IDS              … 新規。通知を送る相手のユーザーID。複数ならカンマ区切り（例: Uaaa...,Ubbb...）
#
# 無料プラン（コミュニケーションプラン）のメッセージは月200通まで。
# push は「リクエスト数 × 送る人数」で数えられる（返信 reply は数えられない）。
import hmac
import logging
import os
from datetime import datetime, timedelta, timezone

from flask import Flask, abort, jsonify, request
from linebot.v3 import WebhookHandler
from linebot.v3.exceptions import InvalidSignatureError
from linebot.v3.messaging import (
    ApiClient,
    Configuration,
    MessagingApi,
    PushMessageRequest,
    ReplyMessageRequest,
    TextMessage,
)
from linebot.v3.webhooks import MessageEvent, TextMessageContent

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 64 * 1024   # /notify に大きなデータを送られないようにする
logging.basicConfig(level=logging.INFO)
log = logging.getLogger("linebot-notify")

handler = WebhookHandler(os.environ["LINE_CHANNEL_SECRET"])
config = Configuration(access_token=os.environ["LINE_CHANNEL_ACCESS_TOKEN"])

JST = timezone(timedelta(hours=9))
LINE_TEXT_MAX = 5000   # LINE のテキストメッセージの上限


def _notify_token() -> str:
    return os.environ.get("NOTIFY_TOKEN", "")


def _user_ids() -> list:
    return [x.strip() for x in os.environ.get("LINE_USER_IDS", "").split(",") if x.strip()]


@app.route("/")
def health():
    return "OK"


# ----------------------------------------------------------------------
# LINE の Webhook（友だちからのメッセージ）
# ----------------------------------------------------------------------
@app.route("/callback", methods=["POST"])
def callback():
    signature = request.headers.get("X-Line-Signature")
    if not signature:
        abort(400)
    body = request.get_data(as_text=True)
    try:
        handler.handle(body, signature)
    except InvalidSignatureError:
        abort(400)
    return "OK"


@handler.add(MessageEvent, message=TextMessageContent)
def on_message(event):
    text = event.message.text.strip()
    if text.lower() == "id":
        # 通知の送り先に登録するためのユーザーIDを、本人に教える
        user_id = getattr(event.source, "user_id", None) or "（取得できませんでした）"
        reply = f"あなたのユーザーID:\n{user_id}\n\nRender の環境変数 LINE_USER_IDS にこの文字列を設定すると、通知が届きます。"
    else:
        reply = f"受信: {text}\n（ユーザーIDを知りたい時は「ID」と送ってください）"
    with ApiClient(config) as api_client:
        MessagingApi(api_client).reply_message(
            ReplyMessageRequest(reply_token=event.reply_token, messages=[TextMessage(text=reply)])
        )


# ----------------------------------------------------------------------
# 通知の受け口（タブレット / ラズパイ → ここ → LINE）
# ----------------------------------------------------------------------
def push_text(text: str) -> list:
    """LINE_USER_IDS の全員に push 送信する。戻り値は (ユーザーID, 成功したか, エラー内容) の一覧"""
    results = []
    text = text[:LINE_TEXT_MAX]
    with ApiClient(config) as api_client:
        api = MessagingApi(api_client)
        for uid in _user_ids():
            try:
                api.push_message(PushMessageRequest(to=uid, messages=[TextMessage(text=text)]))
                results.append((uid, True, ""))
            except Exception as e:   # 上限超過・ブロックされている等。他の人への送信は続ける
                log.error("push 失敗 (%s...): %s", uid[:6], e)
                results.append((uid, False, str(e)[:200]))
    return results


def _valid_point(p) -> bool:
    try:
        lat, lon = float(p[0]), float(p[1])
    except (TypeError, ValueError, IndexError, KeyError):
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def build_text(data: dict) -> str:
    """通知の種類(event)ごとの文面を作る。不正な内容なら ValueError"""
    event = data.get("event")
    source = str(data.get("source") or "")[:30]
    now = datetime.now(JST).strftime("%Y-%m-%d %H:%M:%S")   # 送信側の時計に頼らず、サーバーの時刻（日本時間）を使う
    head_src = f"（{source}）" if source else ""

    if event == "area_selected":
        points = data.get("points")
        if not isinstance(points, list) or not (3 <= len(points) <= 5) or not all(_valid_point(p) for p in points):
            raise ValueError("points は緯度経度の組を3〜5個、指定してください")
        pts = [(float(p[0]), float(p[1])) for p in points]
        lines = [f"📍 範囲を指定しました{head_src}", now]
        mode = data.get("mode")
        if mode == "drag":
            lines.append(f"方法: ドラッグ（四角形・{len(pts)}点）")
        elif mode == "points":
            lines.append(f"方法: 点指定（{len(pts)}点）")
        area = data.get("area_m2")
        if isinstance(area, (int, float)) and area >= 0:
            lines.append(f"面積: 約{area:.1f}㎡")
        robot_sent = data.get("robot_sent")
        if robot_sent is True:
            lines.append("ロボットへの送信: 成功")
        elif robot_sent is False:
            lines.append("ロボットへの送信: 失敗（ロボットには届いていません）")
        for i, (lat, lon) in enumerate(pts, 1):
            lines.append(f"点{i}: {lat:.6f}, {lon:.6f}")
        clat = sum(p[0] for p in pts) / len(pts)
        clon = sum(p[1] for p in pts) / len(pts)
        lines.append(f"地図: https://www.google.com/maps?q={clat:.6f},{clon:.6f}")
        return "\n".join(lines)

    # 今後、ロボットの状態が取れるようになったら、この形で送ってもらう
    templates = {
        "emergency_stop": "🚨 緊急停止しました",
        "emergency_release": "✅ 緊急停止を解除しました",
        "auto_start": "▶️ 自動走行を開始しました",
        "auto_end": "⏹️ 自動走行を終了しました",
    }
    if event in templates:
        lines = [f"{templates[event]}{head_src}", now]
        detail = data.get("detail")
        if detail:
            lines.append(str(detail)[:500])
        return "\n".join(lines)

    if event == "text":
        text = str(data.get("text") or "").strip()
        if not text:
            raise ValueError("text が空です")
        return text

    raise ValueError(f"未対応の event です: {event!r}")


@app.route("/notify", methods=["POST"])
def notify():
    token = _notify_token()
    given = request.headers.get("X-Notify-Token", "")
    # NOTIFY_TOKEN が未設定のまま誰でも送れる状態にならないよう、未設定なら受け付けない
    if not token or not hmac.compare_digest(given.encode(), token.encode()):
        abort(401)
    if not _user_ids():
        return jsonify(ok=False, error="LINE_USER_IDS が設定されていません"), 503

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify(ok=False, error="JSON の本文が必要です"), 400
    try:
        text = build_text(data)
    except ValueError as e:
        return jsonify(ok=False, error=str(e)), 400

    results = push_text(text)
    sent = sum(1 for _, ok, _ in results if ok)
    if sent == 0:
        # 全員に送れなかった（月の上限超過など）
        return jsonify(ok=False, error="LINE への送信に失敗しました", detail=[r[2] for r in results]), 502
    return jsonify(ok=True, sent=sent, failed=len(results) - sent)


if __name__ == "__main__":
    app.run(port=5001)
