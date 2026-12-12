"""
汎用ヘルパー関数: ステージのチャットログ生成、チケットコード生成、
配信URLからのプラットフォーム判別。
"""
import io
import logging
import re
import secrets
import string
from typing import Optional
from urllib.parse import urlparse

import discord

log = logging.getLogger("stage-bot")

TICKET_LENGTH = 8  # トークンの文字数
TICKET_ALPHABET = string.ascii_uppercase + string.digits


async def generate_log_file(channel: discord.StageChannel) -> Optional[discord.File]:
    messages = []
    try:
        async for msg in channel.history(limit=200, oldest_first=True):
            if msg.author.bot:
                continue
            messages.append(msg)
    except discord.HTTPException:
        log.exception("ステージログの取得に失敗しました: channel_id=%s", getattr(channel, "id", None))
        return None

    if not messages:
        return None

    lines = ["━━━━━━━━━━━━━━━━━━━━━━━━", f" ステージチャット履歴: {channel.name}", "━━━━━━━━━━━━━━━━━━━━━━━━", ""]
    for msg in messages:
        time_str = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        lines.append(f"[{time_str}] {msg.author.display_name}: {msg.content}")

    log_content = "\n".join(lines)
    file_bytes = io.BytesIO(log_content.encode("utf-8"))
    safe_name = re.sub(r"[^\w\-]+", "_", channel.name).strip("_")[:60] or "stage"
    return discord.File(fp=file_bytes, filename=f"stage_log_{safe_name}.txt")


def generate_ticket() -> str:
    """英数字8文字のランダムトークンを生成する"""
    return "".join(secrets.choice(TICKET_ALPHABET) for _ in range(TICKET_LENGTH))


def validate_stream_url(url: str) -> bool:
    """Markdown注入や不正スキームを弾く配信URL検証"""
    if not url or any(ch.isspace() or ord(ch) < 32 or ch in "()<>" for ch in url):
        return False
    parsed = urlparse(url)
    return parsed.scheme in ("http", "https") and bool(parsed.hostname)


def _host_matches(host: str, *domains: str) -> bool:
    return any(host == d or host.endswith("." + d) for d in domains)


def detect_platform(url: str) -> tuple[str, str]:
    """URLのホスト名からプラットフォームを判別してアイコンと名前を返す"""
    host = (urlparse(url).hostname or "").lower()
    if _host_matches(host, "youtube.com", "youtu.be"):
        return "🔴", "YouTube"
    if _host_matches(host, "twitch.tv"):
        return "🟣", "Twitch"
    if _host_matches(host, "tiktok.com"):
        return "⬛", "TikTok"
    if _host_matches(host, "nicovideo.jp", "nico.ms"):
        return "⬜", "ニコニコ動画"
    if _host_matches(host, "openrec.tv"):
        return "🟦", "OPENREC"
    if _host_matches(host, "mirrativ.com"):
        return "🟧", "Mirrativ"
    if _host_matches(host, "showroom-live.com"):
        return "🟩", "SHOWROOM"
    return "📡", "配信"
