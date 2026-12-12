"""UIとイベントが共有するステージ操作。UIモジュールには依存しない。"""
import discord
import logging

from storage import temp_channels, save_temp_channels

log = logging.getLogger("stage-bot")
PARTICIPANT_ROLE_NAMES = ("member", "ex_member")
PARTICIPANT_PERMISSIONS = {
    "send_messages": True,
    "read_message_history": True,
    "request_to_speak": True,
}
PUBLIC_ACCESS_PERMISSIONS = {
    "view_channel": True,
    "connect": True,
    "stream": True,
}
_cleanup_callbacks = []


def register_cleanup_callback(callback) -> None:
    if callback not in _cleanup_callbacks:
        _cleanup_callbacks.append(callback)


def participant_roles(guild) -> list:
    roles = getattr(guild, "roles", ()) or ()
    return [role for role in roles if getattr(role, "name", None) in PARTICIPANT_ROLE_NAMES]


def participant_overwrites(guild, *, include_access: bool = False):
    perms = dict(PARTICIPANT_PERMISSIONS)
    if include_access:
        perms.update(PUBLIC_ACCESS_PERMISSIONS)
    return {
        role: discord.PermissionOverwrite(**perms)
        for role in participant_roles(guild)
    }


def is_stage_private(channel) -> bool:
    """@everyone 非公開かつ member/ex_member にも閲覧許可がない場合を非公開と判定する。"""
    roles = participant_roles(channel.guild)
    everyone_ow = channel.overwrites_for(channel.guild.default_role)
    if roles:
        if everyone_ow.view_channel is True:
            return False
        return not any(channel.overwrites_for(role).view_channel is True for role in roles)
    return everyone_ow.view_channel is False


async def apply_stage_privacy(channel, *, make_public: bool, reason: str | None = None) -> None:
    """公開=member/ex_member許可(@everyoneは常に拒否)、非公開=ロール閲覧・接続拒否。"""
    roles = participant_roles(channel.guild)
    default_role = channel.guild.default_role
    everyone_ow = channel.overwrites_for(default_role)
    if roles:
        everyone_ow.view_channel = False
        everyone_ow.connect = False
        everyone_ow.stream = None
        await channel.set_permissions(default_role, overwrite=everyone_ow, reason=reason)
        for role in roles:
            ow = channel.overwrites_for(role)
            if make_public:
                ow.view_channel = True
                ow.connect = True
                ow.stream = True
            else:
                ow.view_channel = None
                ow.connect = None
                ow.stream = None
            await channel.set_permissions(role, overwrite=ow, reason=reason)
    else:
        everyone_ow.view_channel = make_public
        everyone_ow.connect = True if make_public else False
        everyone_ow.stream = True if make_public else None
        await channel.set_permissions(default_role, overwrite=everyone_ow, reason=reason)


async def repair_participant_permissions(channel):
    """旧バージョンの稼働中ステージを補正する。無関係な権限・個人設定は維持する。"""
    for role in participant_overwrites(channel.guild):
        overwrite = channel.overwrites_for(role)
        if all(getattr(overwrite, key) is True for key in PARTICIPANT_PERMISSIONS):
            continue
        overwrite.update(**PARTICIPANT_PERMISSIONS)
        try:
            await channel.set_permissions(role, overwrite=overwrite, reason="ステージ参加者のチャット・発言リクエスト権限を補正")
        except discord.HTTPException:
            log.exception("ステージ参加権限の補正に失敗しました: channel_id=%s role_id=%s", channel.id, role.id)


def is_blocked(channel_id: int, user_id: int) -> bool:
    return user_id in temp_channels.get(str(channel_id), {}).get("blocked_users", [])


async def maybe_delete_temp_channel(channel, force: bool = False) -> bool:
    """削除成功・既に削除済みの場合だけ管理記録を消す。失敗時は再試行可能にする。"""
    key = str(channel.id)
    if key not in temp_channels or not isinstance(channel, discord.StageChannel):
        return False
    if not force and channel.members:
        return False
    try:
        await channel.delete(reason="一時ステージの自動削除または終了ボタン")
    except discord.NotFound:
        pass
    except discord.HTTPException:
        log.exception("一時ステージの削除に失敗しました: channel_id=%s", channel.id)
        return False
    temp_channels.pop(key, None)
    save_temp_channels()
    for callback in _cleanup_callbacks:
        try:
            callback(channel.id)
        except Exception:
            pass
    return True


async def toggle_privacy(interaction, channel):
    """通常・簡易パネル共通の公開切り替え。権限変更を名前変更より優先する。"""
    await interaction.response.defer(ephemeral=True)
    make_public = is_stage_private(channel)
    try:
        await apply_stage_privacy(channel, make_public=make_public, reason="公開/非公開の切り替え")
    except discord.HTTPException:
        await interaction.followup.send("❌ 公開状態の変更に失敗しました。", ephemeral=True)
        return
    if make_public:
        entry = temp_channels.get(str(channel.id))
        if entry and entry.get("password") is not None:
            entry["password"] = None
            save_temp_channels()
    name = channel.name.removeprefix("🔒").strip() if make_public else (
        channel.name if channel.name.startswith("🔒") else f"🔒{channel.name}"
    )
    note = ""
    try:
        await channel.edit(name=name[:100])
    except discord.HTTPException:
        note = "（チャンネル名の更新には失敗しました）"
    label = "🔓 公開" if make_public else "🔒 非公開"
    await interaction.followup.send(f"{label}に変更しました。{note}", ephemeral=True)
