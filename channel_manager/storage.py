"""
永続化まわり: channel_data / hidden_channels / kept_channels のJSON読み書きと、
グレード（学年）カテゴリなどの静的な設定値。
"""
import asyncio
import json
import logging
import os
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

_log = logging.getLogger("channel_manager")

DATA_FILE = Path("channel_data.json")
HIDDEN_DATA_FILE = Path("hidden_channels.json")
KEPT_DATA_FILE = Path("kept_channels.json")
ERROR_LOG_FILE = Path("bot_errors.log")

HIDDEN_RETENTION_DAYS = 30

INVITE_DATA_FILE = Path("invite_requests.json")

HIDDEN_DATA_LOCK = asyncio.Lock()
CHANNEL_DATA_LOCK = asyncio.Lock()


def atomic_write_json(path: Path, data, *, prefix: str | None = None, **dump_kwargs):
    """一時ファイルへ書いてから置き換え、書き込み途中の停止でJSONを壊さない。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=prefix or f".{path.name}.", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(data, stream, **dump_kwargs)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
    finally:
        if os.path.exists(name):
            os.unlink(name)


def _load_dict_with_backup(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        with path.open("r", encoding="utf-8") as f:
            loaded = json.load(f)
        if not isinstance(loaded, dict):
            raise json.JSONDecodeError("Expected JSON object", "", 0)
        return loaded
    except (json.JSONDecodeError, UnicodeDecodeError):
        backup = path.with_name(f"{path.name}.corrupt-{int(time.time())}")
        try:
            os.replace(path, backup)
            _log.error("%s の読み込みに失敗しました。%s に退避し、初期値を使用します。", path, backup)
        except OSError:
            _log.exception("%s の読み込みと退避に失敗しました。初期値を使用します。", path)
        return {}


def load_invite_requests() -> dict:
    """破損時は空データに戻さず、招待処理を停止する。"""
    if not INVITE_DATA_FILE.exists():
        return {}
    with INVITE_DATA_FILE.open(encoding="utf-8") as stream:
        data = json.load(stream)
    if not isinstance(data, dict) or any(not isinstance(v, dict) for v in data.values()):
        raise ValueError("Invalid invite request storage")
    return data


@contextmanager
def edit_invite_requests():
    """短い同期トランザクション。await禁止。別プロセスの承認も直列化する。"""
    # 非POSIX環境でも既存のオンボーディング等のモジュール読み込みは維持する。
    import fcntl

    with INVITE_DATA_FILE.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            data = load_invite_requests()
            yield data
            atomic_write_json(INVITE_DATA_FILE, data, prefix=".invite-", ensure_ascii=False, indent=2)
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)


def load_data() -> dict:
    return _load_dict_with_backup(DATA_FILE)


def save_data(data: dict):
    atomic_write_json(DATA_FILE, data, ensure_ascii=False, indent=2)


def load_hidden_data() -> dict:
    """{channel_id(str): {"user_id": str, "hidden_at": iso8601}} を保持する"""
    return _load_dict_with_backup(HIDDEN_DATA_FILE)


def save_hidden_data(data: dict):
    atomic_write_json(HIDDEN_DATA_FILE, data, ensure_ascii=False, indent=2)


def load_kept_data() -> dict:
    """{channel_id(str): {"user_id": str, "kept_at": iso8601}} — /leaveで「そのまま残す」を選んだ公開アーカイブ"""
    return _load_dict_with_backup(KEPT_DATA_FILE)


def save_kept_data(data: dict):
    atomic_write_json(KEPT_DATA_FILE, data, ensure_ascii=False, indent=2)

GRADE_CATEGORIES = {
    "A21": "日報_A21",
    "A22": "日報_A22",
    "A23": "日報_A23",
    "A24": "日報_A24",
    "A25": "日報_A25",
    "A26": "日報_A26",
    "A27": "日報_A27",
}
EXTERNAL_CATEGORY_NAME = "日報_外部参加"


def personal_category_bases() -> tuple[str, ...]:
    """全個人チャンネル用カテゴリのベース名（学年カテゴリ＋外部参加）を返す。"""
    return tuple(GRADE_CATEGORIES.values()) + (EXTERNAL_CATEGORY_NAME,)


INDEX_CHANNEL_NAME = "📌チャンネル一覧"
# Discordの1カテゴリあたりのチャンネル上限は50。index分を1つ確保して49を上限とする。
MAX_CHANNELS_PER_CATEGORY = 49

RULES_TEXT = """・日報などは自分のチャンネルでお願いします　訪問・コメントは自由です。
・他人に見られてる意識をもち、不快になるような発言・表現は避けてください。
・自分以外のメンバーのチャンネルへの荒らし行為、またはそれに準ずるものは禁止です。
・このサーバーをbotなどの研究環境としての利用は禁止です。
・このサーバー内で起きた個人間のトラブルや問題行為に対して、管理者は責任を取らないものとします。
・ルールに反するような行為が見られる場合、対応処置をとります。
・下記【データの取り扱いについて】も含めて、参加ロール（member / ex_member）を取得したことで同意したものとみなします。
・なにかあれば <@421526096048291840> に連絡、もしくはhttps://discord.com/channels/1438017912492392501/1438497518735593524 をご利用ください。"""
