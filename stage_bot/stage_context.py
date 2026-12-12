"""操作対象を固定し、パネル・モーダルで共通の権限検証とエラー捕捉を行う。"""
import discord
from bot_core import notify_owner_error
from storage import temp_channels


def is_stage_creator_or_admin(channel: discord.StageChannel, user, data: dict) -> bool:
    """ステージ作成者またはサーバー管理者かを判定する。サブ管理者は含まない。"""
    creator_id = data.get("creator_id")
    if creator_id is not None:
        if user.id == creator_id:
            return True
        guild_perms = getattr(user, "guild_permissions", None)
        if guild_perms and (getattr(guild_perms, "administrator", False) is True or getattr(guild_perms, "manage_guild", False) is True):
            return True
        return False
    # creator_id 未記録の旧データでは manage_channels かつサブ管理者でない場合に作成者扱い
    if user.id in data.get("sub_admins", []):
        return False
    return bool(channel.permissions_for(user).manage_channels)


def can_manage_stage(channel: discord.StageChannel, user, data: dict) -> bool:
    return bool(
        is_stage_creator_or_admin(channel, user, data)
        or channel.permissions_for(user).manage_channels
        or user.id in data.get("sub_admins", [])
    )


async def handle_ui_error(interaction: discord.Interaction, error: Exception, source_name: str) -> None:
    guild_name = interaction.guild.name if interaction.guild else "DM"
    await notify_owner_error(f"UIエラー：{source_name}（実行者：{interaction.user} / サーバー：{guild_name}）", error)
    try:
        message = "⚠️ 操作中にエラーが発生しました。開発者に自動で通知されています。"
        if interaction.response.is_done():
            await interaction.followup.send(message, ephemeral=True)
        else:
            await interaction.response.send_message(message, ephemeral=True)
    except Exception:
        pass


class StageContext:
    def __init__(self, *args, target_channel=None, creator_only: bool = False, **kwargs):
        self.target_channel = target_channel
        self.creator_only = creator_only
        super().__init__(*args, **kwargs)

    def get_channel(self, interaction):
        # 常駐パネルは投稿先、スラッシュコマンドのパネルは明示されたステージ。
        if self.target_channel is None:
            return interaction.channel
        if interaction.guild is None:
            return None
        return interaction.guild.get_channel(self.target_channel.id)

    async def interaction_check(self, interaction):
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ サーバー内で操作してください。", ephemeral=True)
            return False
        channel = self.get_channel(interaction)
        data = temp_channels.get(str(channel.id)) if isinstance(channel, discord.StageChannel) else None
        if data is None:
            await interaction.response.send_message("❌ 対象ステージは既に終了しているか、無効です。", ephemeral=True)
            return False
        if self.creator_only:
            if not is_stage_creator_or_admin(channel, interaction.user, data):
                await interaction.response.send_message("⚠️ この操作を行えるのはステージ作成者またはサーバー管理者のみです。", ephemeral=True)
                return False
            return True
        if not can_manage_stage(channel, interaction.user, data):
            await interaction.response.send_message("⚠️ この操作を行えるのはステージ作成者またはサブ管理者のみです。", ephemeral=True)
            return False
        return True


class StageView(StageContext, discord.ui.View):
    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await handle_ui_error(interaction, error, type(self).__name__)


class StageModal(StageContext, discord.ui.Modal):
    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(interaction, error, type(self).__name__)
