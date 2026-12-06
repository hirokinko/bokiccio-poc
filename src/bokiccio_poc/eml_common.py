"""EMLを処理するスクリプトの共通処理。"""

import hashlib
from email.message import EmailMessage


def message_identity(message: EmailMessage, raw_message: bytes) -> str:
    """Message-IDを優先し、ヘッダーが空なら元のEML全体のハッシュを返す。"""
    message_id = str(message.get("Message-ID", "")).strip()
    if message_id:
        return f"message-id:{message_id}"
    return f"sha256:{hashlib.sha256(raw_message).hexdigest()}"
