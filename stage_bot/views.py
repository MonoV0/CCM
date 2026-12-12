"""
discord.ui のモーダル・ビュー定義まとめ。
コントロールパネル、プリセット、ブロック/サブ管理者、チケット招待、
配信告知、リアクションパネルなど、UIコンポーネント全般をここに置く。
"""
import time

import discord

from bot_core import log
from operations import (
    apply_stage_privacy,
    is_blocked,
    is_stage_private,
    maybe_delete_temp_channel,
    register_cleanup_callback,
    toggle_privacy,
)
from stage_context import StageModal, StageView, can_manage_stage, handle_ui_error, is_stage_creator_or_admin
from storage import save_presets, save_temp_channels, temp_channels, user_presets
from utils import detect_platform, generate_log_file, generate_ticket, validate_stream_url


# 認証試行レート制限: {(kind, user_id): [monotonic_timestamps]}
_auth_attempts: dict[tuple[str, int], list[float]] = {}
AUTH_WINDOW_SECS = 60.0
AUTH_MAX_ATTEMPTS = 5


def _check_auth_rate_limit(kind: str, user_id: int) -> float:
    """許容内なら0.0、超過時は残り秒数を返す。"""
    now = time.monotonic()
    key = (kind, user_id)
    recent = [ts for ts in _auth_attempts.get(key, []) if now - ts < AUTH_WINDOW_SECS]
    if len(recent) >= AUTH_MAX_ATTEMPTS:
        _auth_attempts[key] = recent
        return max(1.0, AUTH_WINDOW_SECS - (now - recent[0]))
    recent.append(now)
    _auth_attempts[key] = recent
    return 0.0


def _clear_stage_state(channel_id: int) -> None:
    stale = [key for key in _reaction_cooldowns if key[0] == channel_id]
    for key in stale:
        _reaction_cooldowns.pop(key, None)


register_cleanup_callback(_clear_stage_state)


class ErrorAwareView(discord.ui.View):
    async def on_error(self, interaction: discord.Interaction, error: Exception, item: discord.ui.Item) -> None:
        await handle_ui_error(interaction, error, type(self).__name__)


class ErrorAwareModal(discord.ui.Modal):
    async def on_error(self, interaction: discord.Interaction, error: Exception) -> None:
        await handle_ui_error(interaction, error, type(self).__name__)


async def _invite_selected_members(interaction: discord.Interaction, channel: discord.StageChannel, members) -> None:
    """通常・簡易パネル共通の直接招待処理。ブロック済みユーザーは除外する。"""
    await interaction.response.defer(ephemeral=True)
    added_users = []
    blocked_users = []
    for user in members:
        if not isinstance(user, discord.Member):
            continue
        if is_blocked(channel.id, user.id):
            blocked_users.append(user.mention)
            continue
        overwrite = channel.overwrites_for(user)
        overwrite.view_channel = True
        overwrite.connect = True
        overwrite.stream = True
        try:
            await channel.set_permissions(user, overwrite=overwrite)
            added_users.append(user.mention)
        except discord.HTTPException:
            pass

    lines = []
    if added_users:
        lines.append(f"✅ 以下のメンバーを招待しました！\n{', '.join(added_users)}")
        try:
            await channel.send(
                f"🔔 {', '.join(added_users)} さん！\n{interaction.user.mention} さんからステージに招待されました！"
            )
        except discord.HTTPException:
            pass
    if blocked_users:
        lines.append(f"🚫 ブロック済みのため招待できませんでした: {', '.join(blocked_users)}")
    if not lines:
        lines.append("❌ 招待に失敗しました。")
    await interaction.followup.send("\n".join(lines), ephemeral=True)


async def _open_console_panel(interaction: discord.Interaction) -> None:
    channel = interaction.channel
    data = temp_channels.get(str(channel.id)) if isinstance(channel, discord.StageChannel) else None
    if data is None:
        await interaction.response.send_message("このボタンは現在無効です。", ephemeral=True)
        return
    if not can_manage_stage(channel, interaction.user, data):
        await interaction.response.send_message("⚠️ パネルを開けるのはステージ作成者またはサブ管理者のみです。", ephemeral=True)
        return
    embed = discord.Embed(
        title="🎛️ ステージ・コントロールパネル",
        description="以下のボタンをクリックすると設定を変更できます。\n*(※このパネルはあなたにしか見えていません)*",
        color=discord.Color.blurple()
    )
    await interaction.response.send_message(embed=embed, view=StageConsoleView(target_channel=channel), ephemeral=True)


async def _disable_select_message(interaction: discord.Interaction) -> None:
    msg = getattr(interaction, "message", None)
    if msg is not None and hasattr(msg, "edit"):
        try:
            await msg.edit(view=None)
        except Exception:
            pass


# ==========================================
# パスワード用の招待パネルUI
# ==========================================
class JoinPasswordModal(ErrorAwareModal, title="パスワード入力"):
    def __init__(self, target_channel: discord.StageChannel):
        super().__init__()
        self.target_channel = target_channel
        self.pwd_field = discord.ui.TextInput(
            label="パスワード",
            style=discord.TextStyle.short,
            placeholder="パスワードを入力してください",
            required=True
        )
        self.add_item(self.pwd_field)

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        channel_id_str = str(self.target_channel.id)

        entry = temp_channels.get(channel_id_str)
        if entry is None:
            await interaction.followup.send("❌ このステージは既に終了しているか、無効です。", ephemeral=True)
            return

        if is_blocked(self.target_channel.id, interaction.user.id):
            await interaction.followup.send("❌ このステージへの参加はブロックされています。", ephemeral=True)
            return

        wait = _check_auth_rate_limit("password", interaction.user.id)
        if wait > 0:
            await interaction.followup.send(f"⏳ 試行回数が多すぎます。約 {int(wait)} 秒後にお試しください。", ephemeral=True)
            return

        correct_pwd = entry.get("password")
        if not correct_pwd:
            await interaction.followup.send("ℹ️ このステージには現在パスワードが設定されていません。", ephemeral=True)
            return

        if self.pwd_field.value.strip() == correct_pwd:
            overwrite = self.target_channel.overwrites_for(interaction.user)
            overwrite.view_channel = True
            overwrite.connect = True
            overwrite.stream = True
            try:
                await self.target_channel.set_permissions(interaction.user, overwrite=overwrite, reason="パスワード認証成功")
                await interaction.followup.send(f"✅ パスワードが一致しました！\n{self.target_channel.mention} をクリックしてご入室ください。", ephemeral=True)
            except discord.HTTPException:
                await interaction.followup.send("❌ 権限の付与に失敗しました。", ephemeral=True)
        else:
            await interaction.followup.send("❌ パスワードが間違っています。", ephemeral=True)


class JoinPromptView(ErrorAwareView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="パスワードを入力して参加", style=discord.ButtonStyle.primary, emoji="🔑", custom_id="join_stage_prompt_btn")
    async def btn_join(self, interaction: discord.Interaction, button: discord.ui.Button):
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ サーバー内で操作してください。", ephemeral=True)
            return
        msg_id = interaction.message.id
        target_stage_id = None

        for ch_id_str, data in temp_channels.items():
            if msg_id in data.get("invite_msg_ids", []):
                target_stage_id = int(ch_id_str)
                break

        if target_stage_id:
            channel = interaction.guild.get_channel(target_stage_id)
            if channel and isinstance(channel, discord.StageChannel) and str(target_stage_id) in temp_channels:
                if not temp_channels[str(target_stage_id)].get("password"):
                    await interaction.response.send_message("ℹ️ このステージのパスワードロックは現在解除されています。そのままご参加ください！", ephemeral=True)
                    return
                await interaction.response.send_modal(JoinPasswordModal(channel))
            else:
                await interaction.response.send_message("❌ このステージは既に終了しました。", ephemeral=True)
        else:
            await interaction.response.send_message("❌ この招待パネルは無効です。", ephemeral=True)


class SendInvitePanelView(StageView):
    def __init__(self, stage_id_str: str, target_channel=None):
        super().__init__(timeout=300, target_channel=target_channel)
        self.stage_id_str = stage_id_str

    def get_channel(self, interaction):
        if self.target_channel is not None:
            return super().get_channel(interaction)
        if interaction.guild is None:
            return None
        return interaction.guild.get_channel(int(self.stage_id_str))

    @discord.ui.select(cls=discord.ui.ChannelSelect, channel_types=[discord.ChannelType.text], placeholder="招待パネルを送信するチャンネルを選択...")
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await interaction.response.defer(ephemeral=True)

        target_channel_id = select.values[0].id
        target_channel = interaction.guild.get_channel(target_channel_id)
        stage_channel = self.get_channel(interaction)

        if not target_channel:
            await interaction.followup.send("❌ 送信先のチャンネルが見つかりませんでした。", ephemeral=True)
            return

        if not stage_channel or self.stage_id_str not in temp_channels:
            await interaction.followup.send("❌ ステージは既に終了しているか、見つかりません。", ephemeral=True)
            return

        user_perms = target_channel.permissions_for(interaction.user)
        if not (user_perms.view_channel and user_perms.send_messages):
            await interaction.followup.send("❌ あなたに閲覧・送信権限のないチャンネルへは招待パネルを送れません。", ephemeral=True)
            return

        embed = discord.Embed(
            title=f"🔒 プライベートステージ: {stage_channel.name}",
            description=(
                f"{interaction.user.mention} さんがパスワード付きのステージを作成しました。\n"
                "参加するには、下のボタンを押してパスワードを入力してください。"
            ),
            color=discord.Color.red()
        )

        try:
            msg = await target_channel.send(embed=embed, view=JoinPromptView(), allowed_mentions=discord.AllowedMentions.none())
            entry = temp_channels.get(self.stage_id_str)
            if entry is not None:
                entry.setdefault("invite_msg_ids", []).append(msg.id)
                save_temp_channels()
            self.stop()
            await _disable_select_message(interaction)
            await interaction.followup.send(f"✅ {target_channel.mention} に招待パネルを送信しました！", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ 指定されたチャンネルにメッセージを送信する権限がありません。", ephemeral=True)
        except Exception:
            log.exception("招待パネル送信エラー")
            await interaction.followup.send("❌ パネルの送信中に予期せぬエラーが発生しました。", ephemeral=True)


# ==========================================
# コンソール用 UI (Modal)
# ==========================================
class StageEditModal(StageModal):
    def __init__(self, edit_type: str, target_channel=None):
        title = "チャンネル名の変更" if edit_type == "name" else "トピックの変更"
        super().__init__(title=title, target_channel=target_channel)
        self.edit_type = edit_type
        self.input_field = discord.ui.TextInput(
            label="新しい名前" if edit_type == "name" else "新しいトピック",
            style=discord.TextStyle.short,
            required=True,
            max_length=100 if edit_type == "name" else 120
        )
        self.add_item(self.input_field)

    async def on_submit(self, interaction: discord.Interaction):
        channel = self.get_channel(interaction)
        new_val = self.input_field.value.strip()
        if not new_val:
            await interaction.response.send_message("❌ 空白のみは設定できません。", ephemeral=True)
            return
        await interaction.response.defer(ephemeral=True)
        try:
            if self.edit_type == "name":
                is_private = is_stage_private(channel)
                if is_private and not new_val.startswith("🔒"):
                    new_val = f"🔒{new_val}"
                elif not is_private and new_val.startswith("🔒"):
                    new_val = new_val.replace("🔒", "", 1).strip()

                await channel.edit(name=new_val[:100], reason=f"{interaction.user} が変更")
                await interaction.followup.send(f"✅ チャンネル名を「{new_val}」に変更しました。", ephemeral=True)
            else:
                instance = channel.instance
                if instance:
                    await instance.edit(topic=new_val)
                else:
                    await channel.create_instance(topic=new_val)
                await interaction.followup.send(f"✅ トピックを「{new_val}」に変更しました。", ephemeral=True)
        except discord.HTTPException:
            if self.edit_type == "name":
                await interaction.followup.send("❌ 変更に失敗しました。※Discordの制限により名前の変更は10分間に2回までです。", ephemeral=True)
            else:
                await interaction.followup.send("❌ トピックの変更に失敗しました。", ephemeral=True)


class StageLimitModal(StageModal, title="参加人数の制限"):
    input_field = discord.ui.TextInput(
        label="最大人数 (0 で無制限)", style=discord.TextStyle.short, required=True, max_length=5
    )

    async def on_submit(self, interaction: discord.Interaction):
        try:
            limit = int(self.input_field.value.strip())
            if limit < 0 or limit > 10000:
                raise ValueError
        except ValueError:
            await interaction.response.send_message("❌ 0から10000までの半角数字で入力してください。", ephemeral=True)
            return

        await interaction.response.defer(ephemeral=True)
        try:
            await self.get_channel(interaction).edit(user_limit=limit)
            msg = f"✅ 参加人数制限を「{limit}人」に設定しました。" if limit > 0 else "✅ 参加人数制限を「無制限」にしました。"
            await interaction.followup.send(msg, ephemeral=True)
        except discord.HTTPException:
            log.exception("人数制限の変更に失敗しました")
            await interaction.followup.send("❌ エラーが発生しました。", ephemeral=True)


class StagePasswordModal(StageModal, title="パスワードの設定"):
    pwd_field = discord.ui.TextInput(
        label="パスワード (空欄でロック解除)",
        style=discord.TextStyle.short,
        placeholder="例: 1234, secret",
        required=False,
        max_length=20
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        new_pwd = self.pwd_field.value.strip()
        channel_id_str = str(channel.id)

        entry = temp_channels.get(channel_id_str)
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return

        if not new_pwd:
            entry["password"] = None
            save_temp_channels()
            await interaction.followup.send("🔓 パスワードロックを解除しました。（※ステージ自体は現在の公開/非公開状態を維持します）", ephemeral=True)
            return

        privacy_failed = False
        name_failed = False

        if not is_stage_private(channel):
            try:
                await apply_stage_privacy(channel, make_public=False, reason="パスワード設定により非公開化")
            except discord.HTTPException:
                privacy_failed = True

            if not privacy_failed:
                new_name = channel.name
                if not new_name.startswith("🔒"):
                    new_name = f"🔒{new_name}"
                try:
                    await channel.edit(name=new_name[:100])
                except discord.HTTPException:
                    name_failed = True

        if privacy_failed:
            await interaction.followup.send(
                "❌ 権限の変更に失敗したため、パスワードを設定できませんでした。\n"
                "ステージは現在も公開状態のままです。時間を置くか、Botの権限をご確認の上もう一度お試しください。",
                ephemeral=True
            )
            return

        entry = temp_channels.get(channel_id_str)
        if entry is None:
            await interaction.followup.send("❌ 処理中にステージが終了しました。", ephemeral=True)
            return

        entry["password"] = new_pwd
        save_temp_channels()

        view = SendInvitePanelView(channel_id_str, target_channel=channel)
        note = "\n\n⚠️ ただしチャンネル名への🔒マーク付与には失敗しました（表示上の見た目のみの問題です）。" if name_failed else ""
        await interaction.followup.send(
            f"🔐 パスワードを「{new_pwd}」に設定し、非公開にしました！{note}\n\n"
            "他のメンバーが簡単に参加できるようにするための「招待パネル」を送信します。\n"
            "送信先のテキストチャンネルを下から選んでください。",
            view=view,
            ephemeral=True
        )


# ==========================================
# コマンドからの参加用 UI（フォールバック）
# ==========================================
class JoinStageSelect(discord.ui.Select):
    def __init__(self, stage_options):
        super().__init__(placeholder="参加したいステージを選択...", min_values=1, max_values=1, options=stage_options)

    async def callback(self, interaction: discord.Interaction):
        if interaction.guild is None:
            await interaction.response.send_message("⚠️ サーバー内で操作してください。", ephemeral=True)
            return
        channel_id = int(self.values[0])
        channel = interaction.guild.get_channel(channel_id)
        if isinstance(channel, discord.StageChannel) and str(channel.id) in temp_channels:
            await interaction.response.send_modal(JoinPasswordModal(channel))
        else:
            await interaction.response.send_message("❌ ステージが見つかりません。", ephemeral=True)


class JoinStageView(ErrorAwareView):
    def __init__(self, stage_options):
        super().__init__(timeout=120)
        self.add_item(JoinStageSelect(stage_options))


# ==========================================
# 終了確認 View（作成者・サーバー管理者専用）
# ==========================================
class DeleteConfirmView(StageView):
    def __init__(self, target_channel: discord.StageChannel):
        super().__init__(timeout=60, target_channel=target_channel, creator_only=True)

    @discord.ui.button(label="ログをダウンロードして終了", style=discord.ButtonStyle.primary, emoji="📥")
    async def btn_download_and_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        if channel is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        log_file = await generate_log_file(channel)

        if log_file:
            try:
                await interaction.user.send(f"ステージ「{channel.name}」のチャットログです。", file=log_file)
                await interaction.followup.send("✅ DMにチャットログを送信しました。ステージを終了します...", ephemeral=True)
            except discord.Forbidden:
                await interaction.followup.send("❌ DMがブロックされているため送信できませんでした。そのままステージを終了します...", ephemeral=True)
            except discord.HTTPException:
                log.exception("ログDM送信に失敗しました: channel_id=%s", channel.id)
                await interaction.followup.send("❌ DMの送信に失敗しました。そのままステージを終了します...", ephemeral=True)
        else:
            await interaction.followup.send("ℹ️ 保存するチャット履歴がありませんでした。ステージを終了します...", ephemeral=True)

        if not await maybe_delete_temp_channel(channel, force=True):
            await interaction.followup.send("❌ ステージを削除できませんでした。時間を置くかBotの権限を確認して再試行してください。", ephemeral=True)

    @discord.ui.button(label="そのまま終了", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def btn_delete_only(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        if channel is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        await interaction.followup.send("✅ ステージを終了します...", ephemeral=True)
        if not await maybe_delete_temp_channel(channel, force=True):
            await interaction.followup.send("❌ ステージを削除できませんでした。時間を置くかBotの権限を確認して再試行してください。", ephemeral=True)


# ==========================================
# メインのコントロールパネル（隠しメニュー）
# ==========================================
class StageConsoleView(StageView):
    def __init__(self, target_channel=None):
        super().__init__(timeout=None, target_channel=target_channel)

    @discord.ui.button(label="名前を変更", style=discord.ButtonStyle.primary, custom_id="console_btn_name", emoji="📝", row=0)
    async def btn_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StageEditModal("name", target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="トピックを変更", style=discord.ButtonStyle.success, custom_id="console_btn_topic", emoji="📢", row=0)
    async def btn_topic(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StageEditModal("topic", target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="人数制限", style=discord.ButtonStyle.secondary, custom_id="console_btn_limit", emoji="👥", row=0)
    async def btn_limit(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StageLimitModal(target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="公開/非公開", style=discord.ButtonStyle.secondary, custom_id="console_btn_private", emoji="🔒", row=1)
    async def btn_private(self, interaction: discord.Interaction, button: discord.ui.Button):
        await toggle_privacy(interaction, self.get_channel(interaction))

    @discord.ui.button(label="パスワード", style=discord.ButtonStyle.secondary, custom_id="console_btn_password", emoji="🔐", row=1)
    async def btn_password(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StagePasswordModal(target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="ステージ終了", style=discord.ButtonStyle.danger, custom_id="console_btn_delete", emoji="🗑️", row=1)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = self.get_channel(interaction)
        data = temp_channels.get(str(channel.id), {})
        if not is_stage_creator_or_admin(channel, interaction.user, data):
            await interaction.response.send_message("⚠️ ステージを終了できるのはステージ作成者またはサーバー管理者のみです。", ephemeral=True)
            return
        embed = discord.Embed(
            title="⚠️ ステージの終了確認",
            description="本当にステージを終了して削除しますか？\n終了する前にチャット履歴をダウンロードできます。",
            color=discord.Color.red()
        )
        await interaction.response.send_message(embed=embed, view=DeleteConfirmView(channel), ephemeral=True)

    @discord.ui.button(label="ブロック＆キック", style=discord.ButtonStyle.danger, custom_id="console_btn_block", emoji="🚫", row=2)
    async def btn_block(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "## 🚫 ブロック＆キック管理\nキックしたメンバーはステージから退出させられ、再入室が禁止されます。",
            view=BlockMenuView(self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="マイ・プリセット", style=discord.ButtonStyle.primary, custom_id="console_btn_preset", emoji="📌", row=2)
    async def btn_preset(self, interaction: discord.Interaction, button: discord.ui.Button):
        user_id_str = str(interaction.user.id)
        presets = user_presets.get(user_id_str, [])
        count_text = f"（現在 {len(presets)}/{MAX_PRESETS} 件保存中）"
        await interaction.response.send_message(
            f"## 📌 マイ・プリセット {count_text}\nステージ名・トピック・人数制限のセットを保存して、ワンクリックで適用できます。",
            view=PresetMenuView(user_id_str, target_channel=self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="サブ管理者", style=discord.ButtonStyle.secondary, custom_id="console_btn_subadmin", emoji="👑", row=2)
    async def btn_subadmin(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = self.get_channel(interaction)
        data = temp_channels.get(str(channel.id), {})
        if not is_stage_creator_or_admin(channel, interaction.user, data):
            await interaction.response.send_message("⚠️ サブ管理者を変更できるのはステージ作成者またはサーバー管理者のみです。", ephemeral=True)
            return
        sub_admins = data.get("sub_admins", [])
        guild = interaction.guild
        mentions = []
        for uid in sub_admins:
            m = guild.get_member(uid)
            mentions.append(m.mention if m else f"ID:{uid}")
        current = f"\n現在のサブ管理者: {', '.join(mentions)}" if mentions else "\n現在サブ管理者はいません。"
        await interaction.response.send_message(
            f"## 👑 サブ管理者（共同ホスト）管理{current}\nサブ管理者は終了・サブ管理者変更を除くコントロールパネル操作が可能です。",
            view=SubAdminView(channel), ephemeral=True
        )

    @discord.ui.button(label="簡易パネル", style=discord.ButtonStyle.secondary, custom_id="console_btn_simple", emoji="📲", row=3)
    async def btn_simple(self, interaction: discord.Interaction, button: discord.ui.Button):
        embed = discord.Embed(
            title="📲 簡易コントロールパネル",
            description="よく使う操作だけをまとめたシンプルモードです。\n*(※このパネルはあなたにしか見えていません)*",
            color=discord.Color.green()
        )
        await interaction.response.send_message(embed=embed, view=SimplePanelView(target_channel=self.get_channel(interaction)), ephemeral=True)

    @discord.ui.button(label="チケット招待", style=discord.ButtonStyle.primary, custom_id="console_btn_ticket", emoji="🎟️", row=3)
    async def btn_ticket(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel_id_str = str(self.get_channel(interaction).id)
        ticket_count = len(temp_channels.get(channel_id_str, {}).get("tickets", {}))
        await interaction.response.send_message(
            f"## 🎟️ 使い捨てチケット招待\n"
            f"特定の人だけを招待する「使い捨てチケット」を発行できます。\n"
            f"相手は `/stage-ticket` コマンドでコードを入力するだけで入室できます。\n"
            f"現在の発行枚数: **{ticket_count}/20**",
            view=TicketIssueView(self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="配信告知", style=discord.ButtonStyle.success, custom_id="console_btn_stream", emoji="📺", row=3)
    async def btn_stream(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StreamAnnounceModal(target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="リアクションパネル再送", style=discord.ButtonStyle.secondary, custom_id="console_btn_reaction_resend", emoji="🎉", row=3)
    async def btn_reaction_resend(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        try:
            await self.get_channel(interaction).send(
                "🎉 **リアクションパネル**\n好きなタイミングでボタンを押してください！",
                view=SummonAndReactionView()
            )
            await interaction.followup.send("✅ リアクションパネルを再送しました。", ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send("❌ 再送に失敗しました。", ephemeral=True)

    @discord.ui.select(
        cls=discord.ui.UserSelect, placeholder="👤 ここから招待するメンバーを選択 (複数可)",
        min_values=1, max_values=25, row=4, custom_id="console_select_invite"
    )
    async def select_invite(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await _invite_selected_members(interaction, self.get_channel(interaction), select.values)


# ==========================================
# ブロック＆キック UI
# ==========================================
class BlockKickView(StageView):
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="🚫 キック＆ブロックするメンバーを選択...",
        min_values=1, max_values=10
    )
    async def select_block(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        channel_id_str = str(channel.id)
        entry = temp_channels.get(channel_id_str)
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        blocked = entry.setdefault("blocked_users", [])

        kicked = []
        already_blocked = []
        failed = []

        for user in select.values:
            if not isinstance(user, discord.Member):
                continue
            if user.bot or is_stage_creator_or_admin(channel, user, entry) or channel.permissions_for(user).manage_channels:
                failed.append(user.mention)
                continue
            if user.id in blocked:
                already_blocked.append(user.mention)
                continue

            overwrite = channel.overwrites_for(user)
            overwrite.view_channel = False
            overwrite.connect = False
            try:
                await channel.set_permissions(user, overwrite=overwrite, reason="ブロック＆キック")
            except discord.HTTPException:
                failed.append(user.mention)
                continue

            # 権限拒否が成功した時点でブロック済みとして記録（move_to 失敗時に整合性を崩さない）
            blocked.append(user.id)
            if user.voice and user.voice.channel == channel:
                try:
                    await user.move_to(None, reason="ブロックによるキック")
                except discord.HTTPException:
                    log.warning("ブロック後のボイス退出に失敗: channel_id=%s user_id=%s", channel.id, user.id)
            kicked.append(user.mention)

        save_temp_channels()

        lines = []
        if kicked:
            lines.append(f"🚫 キック＆ブロック完了: {', '.join(kicked)}")
        if already_blocked:
            lines.append(f"⚠️ 既にブロック済み: {', '.join(already_blocked)}")
        if failed:
            lines.append(f"❌ 処理できませんでした: {', '.join(failed)}")

        await interaction.followup.send("\n".join(lines) or "❌ 対象メンバーがいません。", ephemeral=True)


class UnblockView(StageView):
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="🔓 ブロックを解除するメンバーを選択...",
        min_values=1, max_values=10
    )
    async def select_unblock(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        channel_id_str = str(channel.id)
        entry = temp_channels.get(channel_id_str)
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        blocked = entry.setdefault("blocked_users", [])

        unblocked = []
        not_blocked = []

        for user in select.values:
            if not isinstance(user, discord.Member):
                continue
            if user.id not in blocked:
                not_blocked.append(user.mention)
                continue
            try:
                await channel.set_permissions(user, overwrite=None, reason="ブロック解除")
                blocked.remove(user.id)
                unblocked.append(user.mention)
            except discord.HTTPException:
                pass

        save_temp_channels()

        lines = []
        if unblocked:
            lines.append(f"🔓 ブロック解除: {', '.join(unblocked)}")
        if not_blocked:
            lines.append(f"ℹ️ ブロックされていません: {', '.join(not_blocked)}")

        await interaction.followup.send("\n".join(lines) or "❌ 対象メンバーがいません。", ephemeral=True)


class BlockMenuView(StageView):
    """ブロック操作の選択メニュー"""
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel)

    @discord.ui.button(label="キック＆ブロック", style=discord.ButtonStyle.danger, emoji="🚫")
    async def btn_block(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "ブロックするメンバーを選択してください。\n（選択したメンバーはステージから退出させられ、再入室が禁止されます）",
            view=BlockKickView(self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="ブロック解除", style=discord.ButtonStyle.secondary, emoji="🔓")
    async def btn_unblock(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = self.get_channel(interaction)
        blocked_ids = temp_channels.get(str(channel.id), {}).get("blocked_users", [])
        if not blocked_ids:
            await interaction.response.send_message("ℹ️ 現在ブロックしているメンバーはいません。", ephemeral=True)
            return
        await interaction.response.send_message(
            "ブロックを解除するメンバーを選択してください。",
            view=UnblockView(channel), ephemeral=True
        )


# ==========================================
# マイ・プリセット UI
# ==========================================
MAX_PRESETS = 5


class PresetSaveModal(StageModal, title="プリセットを保存"):
    label_field = discord.ui.TextInput(
        label="プリセット名（例: 雑談ステージ）",
        style=discord.TextStyle.short, required=True, max_length=30
    )
    name_field = discord.ui.TextInput(
        label="ステージ名（空欄で現在の名前を使用）",
        style=discord.TextStyle.short, required=False, max_length=100
    )
    topic_field = discord.ui.TextInput(
        label="トピック（空欄でスキップ）",
        style=discord.TextStyle.short, required=False, max_length=120
    )
    limit_field = discord.ui.TextInput(
        label="人数制限（0=無制限、空欄でスキップ）",
        style=discord.TextStyle.short, required=False, max_length=5
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        user_id_str = str(interaction.user.id)
        channel = self.get_channel(interaction)

        label = self.label_field.value.strip()
        if not label:
            await interaction.followup.send("❌ プリセット名を入力してください（空白のみは不可）。", ephemeral=True)
            return

        presets = user_presets.get(user_id_str, [])
        if len(presets) >= MAX_PRESETS:
            await interaction.followup.send(
                f"❌ プリセットは最大{MAX_PRESETS}件まで保存できます。\n不要なプリセットを削除してから再度お試しください。",
                ephemeral=True
            )
            return

        limit = None
        if self.limit_field.value.strip():
            try:
                limit = int(self.limit_field.value.strip())
                if limit < 0 or limit > 10000:
                    raise ValueError
            except ValueError:
                await interaction.followup.send("❌ 人数制限は0〜10000の数字で入力してください。", ephemeral=True)
                return

        preset = {
            "label": label,
            "name": self.name_field.value.strip() or channel.name,
            "topic": self.topic_field.value.strip() or None,
            "limit": limit,
        }
        presets.append(preset)
        user_presets[user_id_str] = presets
        save_presets()

        summary = f"📌 **{preset['label']}** を保存しました！\n"
        summary += f"　ステージ名: {preset['name']}\n"
        if preset["topic"]:
            summary += f"　トピック: {preset['topic']}\n"
        if preset["limit"] is not None:
            summary += f"　人数制限: {preset['limit']}人\n"
        await interaction.followup.send(summary, ephemeral=True)


class PresetApplySelect(discord.ui.Select):
    def __init__(self, presets: list):
        options = [
            discord.SelectOption(
                label=(p.get("label") or "無題")[:100],
                value=str(i),
                description=(f"名前: {p['name'][:40]}" + (f" | {p['limit']}人" if p.get("limit") is not None else ""))[:100],
                emoji="📌"
            )
            for i, p in enumerate(presets)
        ]
        super().__init__(placeholder="適用するプリセットを選択...", min_values=1, max_values=1, options=options)
        self.presets = presets

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        idx = int(self.values[0])
        if not (0 <= idx < len(self.presets)):
            await interaction.followup.send("❌ プリセットが見つかりません。", ephemeral=True)
            return
        preset = self.presets[idx]
        channel = self.view.get_channel(interaction)

        results = []
        try:
            new_name = preset["name"]
            is_private = is_stage_private(channel)
            if is_private and not new_name.startswith("🔒"):
                new_name = f"🔒{new_name}"
            elif not is_private and new_name.startswith("🔒"):
                new_name = new_name.replace("🔒", "", 1).strip()
            await channel.edit(name=new_name[:100])
            results.append(f"✅ 名前を「{new_name}」に変更")
        except discord.HTTPException:
            results.append("⚠️ 名前の変更に失敗 (10分制限の可能性)")

        if preset.get("topic"):
            try:
                instance = channel.instance
                if instance:
                    await instance.edit(topic=preset["topic"])
                else:
                    await channel.create_instance(topic=preset["topic"])
                results.append(f"✅ トピックを「{preset['topic']}」に変更")
            except discord.HTTPException:
                results.append("⚠️ トピックの変更に失敗")

        if preset.get("limit") is not None:
            try:
                await channel.edit(user_limit=preset["limit"])
                label = f"{preset['limit']}人" if preset["limit"] > 0 else "無制限"
                results.append(f"✅ 人数制限を「{label}」に設定")
            except discord.HTTPException:
                results.append("⚠️ 人数制限の変更に失敗")

        await interaction.followup.send(
            f"📌 プリセット「{preset['label']}」を適用しました！\n" + "\n".join(results),
            ephemeral=True
        )


class PresetDeleteSelect(discord.ui.Select):
    def __init__(self, user_id_str: str, presets: list):
        self.user_id_str = user_id_str
        self.snapshot = list(presets)
        options = [
            discord.SelectOption(label=(p.get("label") or "無題")[:100], value=str(i), emoji="🗑️")
            for i, p in enumerate(self.snapshot)
        ]
        super().__init__(placeholder="削除するプリセットを選択...", min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        idx = int(self.values[0])
        if not (0 <= idx < len(self.snapshot)):
            await interaction.followup.send("❌ プリセットが見つかりません。", ephemeral=True)
            return
        target = self.snapshot[idx]
        live = user_presets.get(self.user_id_str, [])
        if target not in live:
            await interaction.followup.send("ℹ️ そのプリセットは既に削除されています。", ephemeral=True)
            return
        live.remove(target)
        user_presets[self.user_id_str] = live
        save_presets()
        self.view.stop()
        await _disable_select_message(interaction)
        await interaction.followup.send(f"🗑️ プリセット「{target['label']}」を削除しました。", ephemeral=True)


class PresetMenuView(StageView):
    """プリセット操作の選択メニュー"""
    def __init__(self, user_id_str: str, target_channel=None):
        super().__init__(timeout=120, target_channel=target_channel)
        self.user_id_str = user_id_str

    @discord.ui.button(label="プリセットを保存", style=discord.ButtonStyle.primary, emoji="💾")
    async def btn_save(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(PresetSaveModal(target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="プリセットを適用", style=discord.ButtonStyle.success, emoji="▶️")
    async def btn_apply(self, interaction: discord.Interaction, button: discord.ui.Button):
        presets = user_presets.get(self.user_id_str, [])
        if not presets:
            await interaction.response.send_message("ℹ️ 保存されているプリセットがありません。先に保存してください。", ephemeral=True)
            return
        view = StageView(timeout=120, target_channel=self.get_channel(interaction))
        view.add_item(PresetApplySelect(presets))
        await interaction.response.send_message("適用するプリセットを選択してください：", view=view, ephemeral=True)

    @discord.ui.button(label="プリセットを削除", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        presets = user_presets.get(self.user_id_str, [])
        if not presets:
            await interaction.response.send_message("ℹ️ 削除できるプリセットがありません。", ephemeral=True)
            return
        view = StageView(timeout=120, target_channel=self.get_channel(interaction))
        view.add_item(PresetDeleteSelect(self.user_id_str, presets[:]))
        await interaction.response.send_message("削除するプリセットを選択してください：", view=view, ephemeral=True)


# ==========================================
# サブ管理者（共同ホスト）指名 UI（作成者・サーバー管理者専用）
# ==========================================
class SubAdminView(StageView):
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel, creator_only=True)

    @discord.ui.button(label="サブ管理者を追加", style=discord.ButtonStyle.primary, emoji="👑")
    async def btn_add(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "サブ管理者として追加するメンバーを選択してください。\n（選択されたメンバーは終了・サブ管理者変更を除くコントロールパネル操作が可能になります）",
            view=SubAdminAddView(self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="サブ管理者を解除", style=discord.ButtonStyle.secondary, emoji="🔧")
    async def btn_remove(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = self.get_channel(interaction)
        sub_admins = temp_channels.get(str(channel.id), {}).get("sub_admins", [])
        if not sub_admins:
            await interaction.response.send_message("ℹ️ 現在サブ管理者はいません。", ephemeral=True)
            return

        guild = interaction.guild
        mentions = []
        for uid in sub_admins:
            m = guild.get_member(uid)
            mentions.append(m.mention if m else f"ID:{uid}")

        await interaction.response.send_message(
            f"現在のサブ管理者: {', '.join(mentions)}\n解除するメンバーを選択してください。",
            view=SubAdminRemoveView(channel), ephemeral=True
        )


class SubAdminAddView(StageView):
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel, creator_only=True)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👑 サブ管理者にするメンバーを選択...",
        min_values=1, max_values=10
    )
    async def select_add(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        entry = temp_channels.get(str(channel.id))
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        sub_admins = entry.setdefault("sub_admins", [])

        added = []
        already = []
        failed = []

        for user in select.values:
            if not isinstance(user, discord.Member) or user.bot:
                continue
            if is_stage_creator_or_admin(channel, user, entry):
                already.append(user.mention)
                continue
            if user.id in sub_admins:
                already.append(user.mention)
                continue
            # サブ管理者には閲覧・接続・配信権限のみ付与し、manage_channels は付与しない（作成者権限との分離）
            overwrite = channel.overwrites_for(user)
            overwrite.view_channel = True
            overwrite.connect = True
            overwrite.stream = True
            try:
                await channel.set_permissions(user, overwrite=overwrite, reason="サブ管理者指名")
                sub_admins.append(user.id)
                added.append(user.mention)
            except discord.HTTPException:
                failed.append(user.mention)

        save_temp_channels()

        lines = []
        if added:
            lines.append(f"👑 サブ管理者に追加しました: {', '.join(added)}")
            try:
                await channel.send(
                    f"👑 {', '.join(added)} さんがサブ管理者（共同ホスト）に指名されました！\n"
                    "「コントロールパネルを開く」ボタンからステージの設定が可能です。"
                )
            except discord.HTTPException:
                pass
        if already:
            lines.append(f"ℹ️ 既にサブ管理者またはオーナーです: {', '.join(already)}")
        if failed:
            lines.append(f"❌ 追加に失敗: {', '.join(failed)}")

        await interaction.followup.send("\n".join(lines) or "❌ 対象メンバーがいません。", ephemeral=True)


class SubAdminRemoveView(StageView):
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel, creator_only=True)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="🔧 解除するサブ管理者を選択...",
        min_values=1, max_values=10
    )
    async def select_remove(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        entry = temp_channels.get(str(channel.id))
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        sub_admins = entry.setdefault("sub_admins", [])

        removed = []
        not_found = []

        for user in select.values:
            if not isinstance(user, discord.Member):
                continue
            if user.id not in sub_admins:
                not_found.append(user.mention)
                continue
            overwrite = channel.overwrites_for(user)
            overwrite.manage_channels = None
            try:
                await channel.set_permissions(user, overwrite=overwrite, reason="サブ管理者解除")
                sub_admins.remove(user.id)
                removed.append(user.mention)
            except discord.HTTPException:
                pass

        save_temp_channels()

        lines = []
        if removed:
            lines.append(f"🔧 サブ管理者を解除しました: {', '.join(removed)}")
        if not_found:
            lines.append(f"ℹ️ サブ管理者ではありません: {', '.join(not_found)}")

        await interaction.followup.send("\n".join(lines) or "❌ 対象メンバーがいません。", ephemeral=True)


# ==========================================
# 📲 モバイル向け簡易パネル
# ==========================================
class SimplePanelView(StageView):
    """ボタン4つに絞ったシンプルモード。モバイルでも押しやすい。"""
    def __init__(self, target_channel=None):
        super().__init__(timeout=None, target_channel=target_channel)

    @discord.ui.button(label="名前を変更", style=discord.ButtonStyle.primary, custom_id="simple_btn_name", emoji="📝", row=0)
    async def btn_name(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_modal(StageEditModal("name", target_channel=self.get_channel(interaction)))

    @discord.ui.button(label="公開 / 非公開", style=discord.ButtonStyle.secondary, custom_id="simple_btn_private", emoji="🔒", row=0)
    async def btn_private(self, interaction: discord.Interaction, button: discord.ui.Button):
        await toggle_privacy(interaction, self.get_channel(interaction))

    @discord.ui.button(label="メンバーを招待", style=discord.ButtonStyle.success, custom_id="simple_btn_invite", emoji="👤", row=1)
    async def btn_invite(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.send_message(
            "招待するメンバーを選んでください。",
            view=SimpleInviteView(self.get_channel(interaction)), ephemeral=True
        )

    @discord.ui.button(label="ステージ終了", style=discord.ButtonStyle.danger, custom_id="simple_btn_delete", emoji="🗑️", row=1)
    async def btn_delete(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = self.get_channel(interaction)
        data = temp_channels.get(str(channel.id), {})
        if not is_stage_creator_or_admin(channel, interaction.user, data):
            await interaction.response.send_message("⚠️ ステージを終了できるのはステージ作成者またはサーバー管理者のみです。", ephemeral=True)
            return
        embed = discord.Embed(
            title="⚠️ ステージの終了確認",
            description="本当にステージを終了して削除しますか？",
            color=discord.Color.red()
        )
        await interaction.response.send_message(embed=embed, view=DeleteConfirmView(channel), ephemeral=True)


class SimpleInviteView(StageView):
    """簡易パネル用の招待セレクト（別Viewに分離してシンプルパネルのrow制限を回避）"""
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel)

    @discord.ui.select(
        cls=discord.ui.UserSelect,
        placeholder="👤 招待するメンバーを選択...",
        min_values=1, max_values=25
    )
    async def select_invite(self, interaction: discord.Interaction, select: discord.ui.UserSelect):
        await _invite_selected_members(interaction, self.get_channel(interaction), select.values)


# ==========================================
# 🔏 エンドツーエンド招待（使い捨てトークン）
# ==========================================
class TicketIssueView(StageView):
    """トークン発行＆管理メニュー"""
    def __init__(self, channel: discord.StageChannel):
        super().__init__(timeout=120, target_channel=channel)

    @discord.ui.button(label="新しいチケットを発行", style=discord.ButtonStyle.primary, emoji="🎟️")
    async def btn_issue(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        entry = temp_channels.get(str(channel.id))
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        tickets: dict = entry.setdefault("tickets", {})

        active_count = sum(1 for info in tickets.values() if not info.get("used"))
        if active_count >= 20:
            await interaction.followup.send("❌ 未使用チケットは最大20枚までです。不要なチケットを削除してください。", ephemeral=True)
            return

        token = generate_ticket()
        while token in tickets:
            token = generate_ticket()

        tickets[token] = {"used": False, "issued_by": interaction.user.id}
        save_temp_channels()

        await interaction.followup.send(
            f"🎟️ **使い捨て招待チケットを発行しました！**\n\n"
            f"```\n{token}\n```\n"
            f"このコードを招待したい相手に渡してください。\n"
            f"相手は `/stage-ticket` コマンドで入力するだけで入室できます。\n"
            f"⚠️ このチケットは**1回限り**有効です。",
            ephemeral=True
        )

    @discord.ui.button(label="発行済みチケット一覧", style=discord.ButtonStyle.secondary, emoji="📋")
    async def btn_list(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        tickets: dict = temp_channels.get(str(channel.id), {}).get("tickets", {})

        if not tickets:
            await interaction.followup.send("ℹ️ 現在発行済みのチケットはありません。", ephemeral=True)
            return

        lines = ["**🎟️ 発行済みチケット一覧**\n"]
        for token, info in tickets.items():
            status = "✅ 使用済み" if info.get("used") else "🟡 未使用"
            lines.append(f"`{token}` — {status}")

        await interaction.followup.send("\n".join(lines)[:1950], ephemeral=True)

    @discord.ui.button(label="チケットを全削除", style=discord.ButtonStyle.danger, emoji="🗑️")
    async def btn_clear(self, interaction: discord.Interaction, button: discord.ui.Button):
        await interaction.response.defer(ephemeral=True)
        channel = self.get_channel(interaction)
        entry = temp_channels.get(str(channel.id))
        if entry is None:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return
        count = len(entry.get("tickets", {}))
        entry["tickets"] = {}
        save_temp_channels()
        await interaction.followup.send(f"🗑️ チケットを {count} 件すべて削除しました。", ephemeral=True)


class TicketJoinModal(ErrorAwareModal, title="チケットで入室"):
    token_field = discord.ui.TextInput(
        label="チケットコード（8文字）",
        style=discord.TextStyle.short,
        placeholder="例: AB3XY7KZ",
        required=True,
        max_length=10,
        min_length=6
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if interaction.guild is None:
            await interaction.followup.send("⚠️ サーバー内で実行してください。", ephemeral=True)
            return

        wait = _check_auth_rate_limit("ticket", interaction.user.id)
        if wait > 0:
            await interaction.followup.send(f"⏳ 試行回数が多すぎます。約 {int(wait)} 秒後にお試しください。", ephemeral=True)
            return

        token = self.token_field.value.strip().upper()
        guild = interaction.guild

        matched_channel = None
        matched_ch_id_str = None
        ticket_info = None
        for ch_id_str, data in temp_channels.items():
            if data.get("guild_id") != guild.id:
                continue
            tickets = data.get("tickets", {})
            if token in tickets:
                matched_ch_id_str = ch_id_str
                matched_channel = guild.get_channel(int(ch_id_str))
                ticket_info = tickets[token]
                break

        if not matched_channel or not isinstance(matched_channel, discord.StageChannel):
            await interaction.followup.send("❌ チケットが見つかりません。コードを確認してください。", ephemeral=True)
            return

        if is_blocked(matched_channel.id, interaction.user.id):
            await interaction.followup.send("❌ このステージへの参加はブロックされています。", ephemeral=True)
            return

        if ticket_info.get("used"):
            await interaction.followup.send("❌ このチケットは既に使用済みです。", ephemeral=True)
            return

        temp_channels[matched_ch_id_str]["tickets"][token]["used"] = True
        save_temp_channels()

        overwrite = matched_channel.overwrites_for(interaction.user)
        overwrite.view_channel = True
        overwrite.connect = True
        overwrite.stream = True
        try:
            await matched_channel.set_permissions(interaction.user, overwrite=overwrite, reason="チケット認証成功")
            await interaction.followup.send(
                f"✅ チケット認証に成功しました！\n{matched_channel.mention} をクリックして入室してください。",
                ephemeral=True
            )
        except discord.NotFound:
            await interaction.followup.send("❌ 対象ステージは既に終了しました。", ephemeral=True)
        except discord.HTTPException:
            if matched_ch_id_str in temp_channels and token in temp_channels[matched_ch_id_str].get("tickets", {}):
                temp_channels[matched_ch_id_str]["tickets"][token]["used"] = False
                save_temp_channels()
            await interaction.followup.send("❌ 権限の付与に失敗しました。チケットは再利用できます。", ephemeral=True)


# ==========================================
# 📺 同時配信告知連携
# ==========================================
class StreamAnnounceModal(StageModal, title="同時配信の告知"):
    url_field = discord.ui.TextInput(
        label="配信URL",
        style=discord.TextStyle.short,
        placeholder="例: https://www.youtube.com/watch?v=xxxxx",
        required=True,
        max_length=200
    )
    comment_field = discord.ui.TextInput(
        label="コメント（空欄でも可）",
        style=discord.TextStyle.paragraph,
        placeholder="例: アーカイブも残します！チャット欄でも絡んでください🎉",
        required=False,
        max_length=300
    )

    async def on_submit(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        url = self.url_field.value.strip()

        if not validate_stream_url(url):
            await interaction.followup.send("❌ 正しい `https://` または `http://` のURLを入力してください（空白・括弧不可）。", ephemeral=True)
            return

        icon, platform_name = detect_platform(url)
        comment = self.comment_field.value.strip()
        channel = self.get_channel(interaction)

        view = StreamAnnounceSendView(
            url=url, icon=icon, platform_name=platform_name,
            comment=comment, stage_channel=channel,
            host=interaction.user,
        )
        preview_text = (
            f"**{icon} {platform_name} で同時配信中！**\n"
            f"URL: {url}\n"
            + (f"コメント: {discord.utils.escape_mentions(comment)}\n" if comment else "")
            + "\n送信先のチャンネルを選んでください👇"
        )
        await interaction.followup.send(preview_text, view=view, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


class StreamAnnounceSendView(StageView):
    def __init__(self, url: str, icon: str, platform_name: str, comment: str,
                 stage_channel: discord.StageChannel, host: discord.Member):
        super().__init__(timeout=300, target_channel=stage_channel)
        self.url = url
        self.icon = icon
        self.platform_name = platform_name
        self.comment = comment
        self.stage_channel = stage_channel
        self.host = host

    @discord.ui.select(
        cls=discord.ui.ChannelSelect,
        channel_types=[discord.ChannelType.text],
        placeholder="📢 告知を送信するチャンネルを選択..."
    )
    async def select_channel(self, interaction: discord.Interaction, select: discord.ui.ChannelSelect):
        await interaction.response.defer(ephemeral=True)
        target_channel = interaction.guild.get_channel(select.values[0].id)
        if not target_channel:
            await interaction.followup.send("❌ チャンネルが見つかりません。", ephemeral=True)
            return

        user_perms = target_channel.permissions_for(interaction.user)
        if not (user_perms.view_channel and user_perms.send_messages):
            await interaction.followup.send("❌ あなたに閲覧・送信権限のないチャンネルへは配信告知を送れません。", ephemeral=True)
            return

        stage_channel = self.get_channel(interaction)
        if not stage_channel or str(stage_channel.id) not in temp_channels:
            await interaction.followup.send("❌ 対象ステージは既に終了しています。", ephemeral=True)
            return

        safe_comment = discord.utils.escape_mentions(self.comment)
        embed = discord.Embed(
            title=f"{self.icon} {self.platform_name} で同時配信中！",
            url=self.url,
            description=(
                f"{self.host.mention} さんが **{stage_channel.name}** と同時配信しています！\n\n"
                + (f"💬 {safe_comment}\n\n" if safe_comment else "")
                + f"▶️ [配信はこちら]({self.url})"
            ),
            color=(
                discord.Color.red() if self.platform_name == "YouTube"
                else discord.Color.purple() if self.platform_name == "Twitch"
                else discord.Color.blurple()
            )
        )
        embed.set_author(name=self.host.display_name, icon_url=self.host.display_avatar.url)
        embed.set_footer(text=f"Discord ステージ: {stage_channel.name}")

        try:
            await target_channel.send(embed=embed, allowed_mentions=discord.AllowedMentions.none())
            try:
                await stage_channel.send(
                    f"📺 {self.icon} **{self.platform_name}** でも配信中です！ → {self.url}",
                    allowed_mentions=discord.AllowedMentions.none(),
                )
            except discord.HTTPException:
                pass
            self.stop()
            await _disable_select_message(interaction)
            await interaction.followup.send(f"✅ {target_channel.mention} に配信告知を送信しました！", ephemeral=True)
        except discord.Forbidden:
            await interaction.followup.send("❌ そのチャンネルへの送信権限がありません。", ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send("❌ 送信中にエラーが発生しました。", ephemeral=True)


# ==========================================
# 🎉 リアクション送信（エフェメラル絵文字ピッカー）
# ==========================================

# クールダウン管理: {(channel_id, user_id): 最終送信時刻}
_reaction_cooldowns: dict[tuple[int, int], float] = {}
REACTION_COOLDOWN_SECS = 30

REACTION_EMOJIS = [
    ("👋", "ハロー"),
    ("🎉", "いえーい"),
    ("👍", "いいね"),
    ("😂", "笑"),
    ("🔥", "熱い"),
    ("❤️", "ありがとう"),
    ("👏", "拍手"),
    ("😮", "おお"),
]


class ReactionPickerView(ErrorAwareView):
    """自分だけに見えるエフェメラル絵文字ピッカー。ボタンを押すとメインチャットに投稿される。"""

    def __init__(self, stage_channel: discord.StageChannel):
        super().__init__(timeout=60)
        self.stage_channel = stage_channel
        for emoji, label in REACTION_EMOJIS:
            self.add_item(ReactionPickerButton(emoji=emoji, label=label, stage_channel=stage_channel))


class ReactionPickerButton(discord.ui.Button):
    def __init__(self, emoji: str, label: str, stage_channel: discord.StageChannel):
        super().__init__(
            style=discord.ButtonStyle.secondary,
            emoji=emoji,
            label=label,
        )
        self.stage_channel = stage_channel

    async def callback(self, interaction: discord.Interaction):
        await interaction.response.defer(ephemeral=True)
        if str(self.stage_channel.id) not in temp_channels:
            await interaction.followup.send("❌ このステージは既に終了しています。", ephemeral=True)
            return
        if is_blocked(self.stage_channel.id, interaction.user.id):
            await interaction.followup.send("❌ このステージへの参加はブロックされています。", ephemeral=True)
            return

        now = time.monotonic()
        key = (self.stage_channel.id, interaction.user.id)
        last = _reaction_cooldowns.get(key, 0)
        remaining = REACTION_COOLDOWN_SECS - (now - last)
        if remaining > 0:
            await interaction.followup.send(
                f"⏳ あと **{int(remaining)+1}秒** 待ってから送れます。",
                ephemeral=True
            )
            return

        try:
            safe_name = discord.utils.escape_mentions(interaction.user.display_name)
            await self.stage_channel.send(
                f"# {self.emoji}\n-# {safe_name} より",
                allowed_mentions=discord.AllowedMentions.none(),
            )
            _reaction_cooldowns[key] = now
            await interaction.followup.send("✅ 送信しました！", ephemeral=True)
        except discord.HTTPException:
            await interaction.followup.send("❌ 送信に失敗しました。", ephemeral=True)


class ReactionTriggerView(ErrorAwareView):
    """チャットに常駐する『リアクションを送る』ボタン1つだけのView。流れても再送できる。"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(
        label="リアクションを送る",
        style=discord.ButtonStyle.success,
        emoji="🎉",
        custom_id="reaction_trigger_btn"
    )
    async def btn_reaction(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.StageChannel) or str(channel.id) not in temp_channels:
            await interaction.response.send_message("❌ このボタンは現在無効です。", ephemeral=True)
            return
        await interaction.response.send_message(
            "送りたい絵文字を選んでください👇\n*(この画面はあなたにしか見えていません)*",
            view=ReactionPickerView(channel),
            ephemeral=True
        )


# ==========================================
# パネル呼び出し用ボタン（チャットに常駐）
# ==========================================
class SummonPanelView(ErrorAwareView):
    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="コントロールパネルを開く", style=discord.ButtonStyle.secondary, custom_id="summon_panel_btn", emoji="🎛️")
    async def btn_summon(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _open_console_panel(interaction)


class SummonAndReactionView(ErrorAwareView):
    """ウェルカムメッセージに使う。コントロールパネルとリアクション送信を1つに統合。"""

    def __init__(self):
        super().__init__(timeout=None)

    @discord.ui.button(label="コントロールパネルを開く", style=discord.ButtonStyle.secondary, custom_id="summon_and_reaction_panel_btn", emoji="🎛️")
    async def btn_summon(self, interaction: discord.Interaction, button: discord.ui.Button):
        await _open_console_panel(interaction)

    @discord.ui.button(label="リアクションを送る", style=discord.ButtonStyle.success, custom_id="summon_and_reaction_react_btn", emoji="🎉")
    async def btn_reaction(self, interaction: discord.Interaction, button: discord.ui.Button):
        channel = interaction.channel
        if not isinstance(channel, discord.StageChannel) or str(channel.id) not in temp_channels:
            await interaction.response.send_message("❌ このボタンは現在無効です。", ephemeral=True)
            return
        await interaction.response.send_message(
            "送りたい絵文字を選んでください👇\n*(この画面はあなたにしか見えていません)*",
            view=ReactionPickerView(channel),
            ephemeral=True
        )
