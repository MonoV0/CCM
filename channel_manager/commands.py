"""
スラッシュコマンド定義まとめ。
"""
import io
import math
import time
from datetime import datetime, timedelta

import discord
from discord import app_commands

from bot_core import bot, ADMIN_ID, START_TIME
from events import cleanup_expired_hidden_channels
from invitations import status_text
from storage import (
    INDEX_CHANNEL_NAME,
    HIDDEN_RETENTION_DAYS,
    ERROR_LOG_FILE,
    personal_category_bases,
    load_data,
    save_data,
    load_hidden_data,
    load_kept_data,
    load_invite_requests,
)
from updater import request_update
from utils import (
    get_existing_channel,
    restore_channel_permissions,
    update_channel_index,
    is_personal_channel_category,
    make_privacy_embed,
)
from views import (
    ResetConfirmView,
    InviteModal,
    RenameModal,
    LeaveConfirmView,
    DeleteMyDataConfirmView,
)

DM_EXPORT_MAX_BYTES = 8 * 1024 * 1024


@bot.tree.command(name="update", description="mainから両Botを更新・再起動します（管理者本人専用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.checks.cooldown(1, 60, key=lambda interaction: interaction.user.id)
async def update(interaction: discord.Interaction):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return
    # systemdは即時にBotを停止し得るため、Discordへの応答を先に完了する。
    await interaction.response.send_message(
        "更新を要求します。個人チャンネル管理BotとステージBotを停止し、mainからpullして両方を起動します。"
        "起動DMは再起動の目安です。更新の成否はRaspberry Piの更新ログで確認してください。",
        ephemeral=True,
    )
    try:
        accepted = await request_update()
    except OSError:
        accepted = False
    if not accepted:
        await interaction.followup.send(
            "更新サービスの起動を確認できませんでした。Raspberry Piのsystemd設定とログを確認してください。"
            "受付結果が不明な場合があるため、自動再試行はしません。", ephemeral=True,
        )


@bot.tree.command(name="reset", description="メンバーのロールと個人チャンネルをリセットします（管理者用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def reset(interaction: discord.Interaction, member: discord.Member):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    existing = await get_existing_channel(interaction.guild, member)

    if existing:
        content = (
            f"⚠️ **{member.display_name}** のリセットを実行します。\n"
            f"削除対象チャンネル：{existing.mention}\n\n"
            "このチャンネルは削除され、内容は復元できません。本当に実行しますか？"
        )
    else:
        content = (
            f"⚠️ **{member.display_name}** のリセットを実行します。\n"
            "（紐付けられたチャンネルは見つかりませんでした）\n\n"
            "本当に実行しますか？"
        )

    await interaction.response.send_message(
        content,
        view=ResetConfirmView(target_member=member, existing_channel=existing),
        ephemeral=True
    )


@bot.tree.command(name="sync_channels", description="既存メンバーの個人チャンネルを一括で紐付けます（管理者用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(notify="対象チャンネルに同期完了の一言通知を投稿するか（デフォルト：しない）")
async def sync_channels(interaction: discord.Interaction, notify: bool = False):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    matched = []
    unmatched = []

    async for member in guild.fetch_members(limit=None):
        if member.bot:
            continue
        channel = await get_existing_channel(guild, member)
        if channel:
            await restore_channel_permissions(channel, guild, member)
            matched.append(f"{member.display_name} → {channel.mention}")
            if notify:
                try:
                    await channel.send("🔄 権限情報が管理者操作により同期されました。")
                except Exception:
                    pass
        else:
            unmatched.append(member.display_name)

    result = f"✅ 紐付け成功（管理権限も付与済み）：{len(matched)}人\n❌ 未検出：{len(unmatched)}人\n"
    if unmatched:
        result += "\n**未検出のメンバー：**\n" + "\n".join(unmatched[:30])
        if len(unmatched) > 30:
            result += f"\n...ほか{len(unmatched) - 30}人"

    if len(result) > 1900:
        result = result[:1900] + "\n...(省略)"

    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(name="link_channel", description="メンバーと個人チャンネルを手動で紐付けます（管理者用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def link_channel(interaction: discord.Interaction, member: discord.Member, channel: discord.TextChannel):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    if channel.name == INDEX_CHANNEL_NAME:
        await interaction.response.send_message("⚠️ チャンネル一覧用チャンネルは紐付けできません。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    data = load_data()
    data[str(member.id)] = str(channel.id)
    save_data(data)

    await restore_channel_permissions(channel, interaction.guild, member)

    await interaction.followup.send(
        f"✅ {member.display_name} と {channel.mention} を紐付けました（管理権限も付与済みです）。",
        ephemeral=True
    )


@bot.tree.command(name="check_channel", description="指定したメンバーの個人チャンネルの紐付け状況を確認します（管理者用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def check_channel(interaction: discord.Interaction, member: discord.Member):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    data = load_data()
    user_id = str(member.id)

    if user_id in data:
        channel = interaction.guild.get_channel(int(data[user_id]))
        if channel:
            await interaction.followup.send(
                f"✅ {member.display_name} は {channel.mention} に紐付け済みです（登録済み）。",
                ephemeral=True
            )
        else:
            await interaction.followup.send(
                f"⚠️ {member.display_name} はJSON上に記録がありますが、該当チャンネルが見つかりません（削除済みの可能性）。",
                ephemeral=True
            )
        return

    channel = await get_existing_channel(interaction.guild, member)
    if channel:
        await interaction.followup.send(
            f"🔍 {member.display_name} はJSON未登録でしたが、{channel.mention} が見つかったため紐付けました。",
            ephemeral=True
        )
    else:
        await interaction.followup.send(
            f"❌ {member.display_name} の個人チャンネルは見つかりませんでした。",
            ephemeral=True
        )


@bot.tree.command(name="help", description="このBotで使えるコマンド一覧を表示します")
async def help_command(interaction: discord.Interaction):
    embed = discord.Embed(
        title="🤖 チャンネル管理Bot ヘルプ",
        description="このBotは、メンバーごとの個人チャンネル作成・管理をサポートします。",
        color=0x5865F2
    )
    embed.add_field(
        name="👤 メンバー用コマンド",
        value=(
            "`/rename` — 自分の個人チャンネル名を変更します\n"
            "`/invite` — 相手の名前・人物や関係性を入力して招待を申請します\n"
            "`/invite_status` — 招待申請の状態を確認します\n"
            "`/leave` — 個人チャンネルの扱いを選んでからサーバーを退出します\n"
            "`/find` — 名前の一部から閲覧可能な個人チャンネルを検索します\n"
            "`/diary_gacha` — ランダムな日報を1件引きます（自分だけに表示）\n"
            "`/reaction_search` — リアクションの付いた最近の投稿を検索します\n"
            "`/mydata` — Botに登録されている自分のデータを確認します\n"
            "`/export_my_channel` — 自分のチャンネルの投稿内容をDMで受け取ります\n"
            "`/delete_my_data` — 在籍したまま自分のチャンネルと登録データを削除します\n"
            "`/privacy` — データの取り扱いについての説明を表示します\n"
            "`/help` — このヘルプを表示します"
        ),
        inline=False
    )

    if interaction.user.id == ADMIN_ID:
        embed.add_field(
            name="🛠️ 管理者用コマンド",
            value=(
                "`/reset` — メンバーのロールと個人チャンネルをリセットします\n"
                "`/sync_channels` — 既存メンバーの個人チャンネルを一括で紐付けます\n"
                "`/link_channel` — メンバーと個人チャンネルを手動で紐付けます\n"
                "`/check_channel` — 指定メンバーの紐付け状況を確認します\n"
                "`/update` — mainから両Botを更新・再起動します（ADMIN_ID本人のみ）\n"
                "`/update_index` — 全カテゴリのチャンネル一覧indexを再生成します\n"
                "`/tl_setup` / `/tl_interval` / `/tl_boundary` / `/tl_notify` / `/tl_post` / `/tl_stop` — TL設定・配信管理\n"
                "`/omikuji_export` — おみくじ候補を収集してExcel出力します\n"
                "`/cleanup_ghost_permissions` — 退出済みメンバーの権限設定を検出・削除します\n"
                "`/audit_data` — 記録データと実際の状態の不整合を検出します\n"
                "`/botstatus` — Botの稼働状況（レイテンシ・タスク・データファイル）を確認します\n"
                "`/recent_errors` — 直近のエラーログを確認します"
            ),
            inline=False
        )

    embed.set_footer(text="サーバー参加時に案内される手順に沿って進めると、自動で個人チャンネルが作成されます。")

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="privacy", description="Botが保存するデータの取り扱いについて説明します")
async def privacy(interaction: discord.Interaction):
    await interaction.response.send_message(embed=make_privacy_embed(), ephemeral=True)


@bot.tree.command(name="find", description="名前の一部からメンバーの個人チャンネルを検索します")
@app_commands.guild_only()
async def find(interaction: discord.Interaction, name: str):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    data = load_data()
    hidden_data = load_hidden_data()
    query = name.lower()

    matches = []
    for user_id, channel_id in data.items():
        if str(channel_id) in hidden_data:
            continue
        member = guild.get_member(int(user_id))
        if not member:
            continue
        if query in member.display_name.lower() or query in member.name.lower():
            channel = guild.get_channel(int(channel_id))
            if channel and channel.permissions_for(interaction.user).view_channel:
                matches.append(f"{member.mention} → {channel.mention}")

    if not matches:
        await interaction.followup.send(
            f"「{discord.utils.escape_mentions(name)}」に一致する閲覧可能なメンバーは見つかりませんでした。",
            ephemeral=True,
            allowed_mentions=discord.AllowedMentions.none(),
        )
        return

    result = "\n".join(matches[:20])
    if len(matches) > 20:
        result += f"\n...ほか{len(matches) - 20}件"

    await interaction.followup.send(
        f"🔍 検索結果：\n{result}",
        ephemeral=True,
        allowed_mentions=discord.AllowedMentions.none(),
    )


@bot.tree.command(name="update_index", description="全カテゴリのチャンネル一覧indexを再生成します（管理者用）")
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def update_index(interaction: discord.Interaction):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    base_names = personal_category_bases()
    updated = []
    for category in guild.categories:
        if is_personal_channel_category(category.name, base_names):
            await update_channel_index(guild, category)
            updated.append(category.name)

    await interaction.followup.send(
        "✅ 以下のカテゴリのチャンネル一覧を更新しました：\n" + ("\n".join(updated) or "（対象カテゴリなし）"),
        ephemeral=True
    )


@bot.tree.command(
    name="cleanup_ghost_permissions",
    description="退出済みメンバーの権限設定が残っているチャンネルを検出・削除します（管理者用）"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
@app_commands.describe(dry_run="実際には削除せず対象一覧だけ確認する（デフォルト：確認のみ）")
async def cleanup_ghost_permissions(interaction: discord.Interaction, dry_run: bool = True):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not getattr(guild, "chunked", True):
        await guild.chunk(cache=True)

    kept_data = load_kept_data()
    base_names = personal_category_bases()
    found = []

    for category in guild.categories:
        if not is_personal_channel_category(category.name, base_names):
            continue
        for channel in category.channels:
            if not isinstance(channel, discord.TextChannel):
                continue
            kept_owner = kept_data.get(str(channel.id), {}).get("user_id")
            for target, _overwrite in list(channel.overwrites.items()):
                if isinstance(target, discord.Object):
                    # 公開アーカイブとして明示保持中の退出者IDは再参加復帰用に温存する
                    if kept_owner and str(target.id) == str(kept_owner):
                        continue
                    found.append((channel, target.id))
                    if not dry_run:
                        try:
                            await channel.set_permissions(target, overwrite=None)
                        except Exception:
                            pass

    if not found:
        await interaction.followup.send("✅ ゴースト権限は見つかりませんでした。", ephemeral=True)
        return

    lines = [f"・{c.mention} （残っていたID: {gid}）" for c, gid in found[:30]]
    header = f"{'🔍 検出のみ（dry_run）' if dry_run else '🧹 削除しました'}：{len(found)}件\n\n"
    result = header + "\n".join(lines)
    if len(found) > 30:
        result += f"\n...ほか{len(found) - 30}件"
    if dry_run:
        result += "\n\n実際に削除するには `/cleanup_ghost_permissions dry_run:False` を実行してください。"

    if len(result) > 1900:
        result = result[:1900] + "\n...(省略)"

    await interaction.followup.send(result, ephemeral=True)


@bot.tree.command(
    name="audit_data",
    description="Botの記録データ（JSON）と実際のDiscordの状態を突き合わせて不整合を検出します（管理者用）"
)
@app_commands.guild_only()
@app_commands.default_permissions(administrator=True)
async def audit_data(interaction: discord.Interaction):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    if not getattr(guild, "chunked", True):
        await guild.chunk(cache=True)

    data = load_data()
    hidden_data = load_hidden_data()
    kept_data = load_kept_data()
    base_names = personal_category_bases()

    issues = []

    # 1. channel_data.json：存在しないチャンネル／退出済みユーザーの記録が残っていないか
    for user_id, channel_id in data.items():
        channel = guild.get_channel(int(channel_id))
        member = guild.get_member(int(user_id))
        if not channel:
            issues.append(f"⚠️ <@{user_id}> の記録先チャンネル(ID:{channel_id})が存在しません")
        if not member and str(channel_id) not in kept_data and str(channel_id) not in hidden_data:
            issues.append(f"⚠️ チャンネルID:{channel_id} の所有者(ID:{user_id})はサーバーに在籍していません")

    # 2. hidden_channels.json：存在しないチャンネル／記録上は非表示なのに一般ロールから見える設定のもの
    member_role = discord.utils.get(guild.roles, name="member")
    ex_member_role = discord.utils.get(guild.roles, name="ex_member")
    for channel_id, info in hidden_data.items():
        channel = guild.get_channel(int(channel_id))
        if not channel:
            issues.append(f"⚠️ 非表示記録があるチャンネルID:{channel_id} が実際には存在しません（記録だけ残留）")
            continue
        everyone_ow = channel.overwrites_for(guild.default_role)
        if everyone_ow.read_messages is not False:
            issues.append(f"⚠️ {channel.mention} は非表示記録がありますが、実際は@everyoneから見える設定のままです")
        for role in (member_role, ex_member_role):
            if role and channel.overwrites_for(role).read_messages is True:
                issues.append(f"⚠️ {channel.mention} は非表示記録がありますが、ロール `{role.name}` から閲覧可能なままです")

    # 3. 実際に存在する個人チャンネルのうち、channel_data.jsonに未登録のもの
    linked_channel_ids = set(data.values())
    for category in guild.categories:
        if not is_personal_channel_category(category.name, base_names):
            continue
        for channel in category.channels:
            if channel.name == INDEX_CHANNEL_NAME or not isinstance(channel, discord.TextChannel):
                continue
            if str(channel.id) not in linked_channel_ids:
                issues.append(f"⚠️ {channel.mention} は channel_data.json に未登録です（`/check_channel` で確認できます）")

    if not issues:
        await interaction.followup.send("✅ 不整合は見つかりませんでした。", ephemeral=True)
        return

    result = f"🔍 {len(issues)}件の不整合を検出しました：\n\n" + "\n".join(issues[:30])
    if len(issues) > 30:
        result += f"\n...ほか{len(issues) - 30}件"
    if len(result) > 1900:
        result = result[:1900] + "\n...(省略)"

    await interaction.followup.send(result, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="invite", description="招待申請フォームを開きます")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 60, key=lambda i: (i.guild_id, i.user.id))
async def invite(interaction: discord.Interaction):
    await interaction.response.send_modal(InviteModal())


@bot.tree.command(name="invite_status", description="自分の招待申請の状態・承認済みリンクを確認します")
@app_commands.guild_only()
async def invite_status(interaction: discord.Interaction, request_id: str | None = None):
    records = load_invite_requests()
    visible = {
        key: record for key, record in records.items()
        if record["guild_id"] == interaction.guild.id
        and (record["applicant_id"] == interaction.user.id or interaction.user.id == ADMIN_ID)
    }
    if request_id:
        record = visible.get(request_id)
        message = status_text(request_id, record) if record else "申請が見つからないか、閲覧権限がありません。"
    else:
        latest = sorted(visible.items(), key=lambda item: item[1]["created_at"], reverse=True)[:3]
        message = "\n\n".join(status_text(key, record) for key, record in latest) or "申請はありません。"
    await interaction.response.send_message(message, ephemeral=True, allowed_mentions=discord.AllowedMentions.none())


@bot.tree.command(name="rename", description="自分の個人チャンネル名を変更します")
@app_commands.guild_only()
async def rename(interaction: discord.Interaction):
    await interaction.response.send_modal(RenameModal())


@bot.tree.command(name="leave", description="サーバーを退出する前にチャンネルの処理を選択します")
@app_commands.guild_only()
async def leave(interaction: discord.Interaction):
    existing = await get_existing_channel(interaction.guild, interaction.user)

    if not existing:
        await interaction.response.send_message(
            "個人チャンネルは見つかりませんでした。そのままサーバーを退出してください。",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        f"あなたの個人チャンネル {existing.mention} をどうしますか？",
        view=LeaveConfirmView(channel=existing),
        ephemeral=True
    )


@bot.tree.command(name="mydata", description="Botに登録されている自分のデータを確認します")
@app_commands.guild_only()
async def mydata(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    guild = interaction.guild
    member = interaction.user
    user_id = str(member.id)

    data = load_data()
    hidden_data = load_hidden_data()

    embed = discord.Embed(title="🗂️ あなたのデータ", color=0x5865F2)

    if user_id in data:
        channel = guild.get_channel(int(data[user_id]))
        if channel:
            embed.add_field(name="個人チャンネル", value=channel.mention, inline=False)

            hidden_info = hidden_data.get(str(channel.id))
            if hidden_info:
                hidden_at = datetime.fromisoformat(hidden_info["hidden_at"])
                delete_at = hidden_at + timedelta(days=HIDDEN_RETENTION_DAYS)
                embed.add_field(
                    name="状態",
                    value=(
                        f"🙈 非表示中（管理者のみ閲覧可）\n"
                        f"非表示化日時：{hidden_at.strftime('%Y-%m-%d %H:%M')} UTC\n"
                        f"自動削除予定日：{delete_at.strftime('%Y-%m-%d %H:%M')} UTC"
                    ),
                    inline=False
                )
            else:
                embed.add_field(name="状態", value="✅ 通常公開中（あなた・member/ex_memberロールが閲覧可能）", inline=False)
        else:
            embed.add_field(name="個人チャンネル", value="記録はありますが、チャンネル自体は既に削除されています。", inline=False)
    else:
        embed.add_field(name="個人チャンネル", value="登録されているチャンネルは見つかりませんでした。", inline=False)

    embed.add_field(
        name="保存されている情報",
        value=(
            "個人チャンネル管理では、DiscordユーザーIDと個人チャンネルIDの紐付け・"
            "退出時の非表示/公開アーカイブ記録を保持します（詳細は `/privacy` をご確認ください）。"
        ),
        inline=False
    )
    embed.set_footer(text="自分のチャンネル内容の受け取りは /export_my_channel、記録の削除は /delete_my_data から行えます。")

    await interaction.followup.send(embed=embed, ephemeral=True)


@bot.tree.command(name="export_my_channel", description="自分の個人チャンネルの投稿内容をDMでファイル受け取りします")
@app_commands.guild_only()
@app_commands.checks.cooldown(1, 300, key=lambda i: (i.guild_id, i.user.id))
async def export_my_channel(interaction: discord.Interaction):
    await interaction.response.defer(ephemeral=True)

    existing = await get_existing_channel(interaction.guild, interaction.user)
    if not existing:
        await interaction.followup.send("個人チャンネルが見つかりませんでした。", ephemeral=True)
        return

    lines = []
    async for msg in existing.history(limit=None, oldest_first=True):
        timestamp = msg.created_at.strftime("%Y-%m-%d %H:%M:%S")
        author = msg.author.display_name
        content = msg.content or "(添付ファイルまたは埋め込みのみ)"
        lines.append(f"[{timestamp}] {author}: {content}")
        for attachment in msg.attachments:
            lines.append(f"    添付: {attachment.url}")

    if not lines:
        await interaction.followup.send("チャンネルにメッセージが見つかりませんでした。", ephemeral=True)
        return

    raw_bytes = "\n".join(lines).encode("utf-8")
    if len(raw_bytes) > DM_EXPORT_MAX_BYTES:
        await interaction.followup.send(
            f"❌ 履歴サイズがDMの添付上限（{DM_EXPORT_MAX_BYTES // (1024 * 1024)}MB）を超えました。管理者に相談してください。",
            ephemeral=True,
        )
        return

    buffer = io.BytesIO(raw_bytes)
    filename = f"{existing.name}_export.txt"

    try:
        await interaction.user.send(
            content=f"📦 {existing.mention} のエクスポートです。",
            file=discord.File(fp=buffer, filename=filename)
        )
        await interaction.followup.send("DMにエクスポートを送信しました。", ephemeral=True)
    except discord.Forbidden:
        await interaction.followup.send(
            "DMを送信できませんでした。DMを受け取れるよう設定を確認してから、もう一度お試しください。",
            ephemeral=True
        )
    except discord.HTTPException:
        await interaction.followup.send(
            "❌ エクスポートのDM送信に失敗しました。時間を置いて再試行してください。",
            ephemeral=True
        )


@bot.tree.command(name="delete_my_data", description="サーバーに残ったまま、自分の個人チャンネルと登録データを削除します")
@app_commands.guild_only()
async def delete_my_data(interaction: discord.Interaction):
    existing = await get_existing_channel(interaction.guild, interaction.user)
    if not existing:
        await interaction.response.send_message("削除対象のデータが見つかりませんでした。", ephemeral=True)
        return

    await interaction.response.send_message(
        (
            f"⚠️ {existing.mention} と、それに紐づく登録データを完全に削除します。\n"
            "この操作は取り消せません。事前に内容が必要な場合は `/export_my_channel` を先にお使いください。\n\n"
            "本当に削除しますか？"
        ),
        view=DeleteMyDataConfirmView(channel=existing),
        ephemeral=True
    )


@bot.tree.command(name="botstatus", description="Botの稼働状況を確認します（管理者用）")
@app_commands.default_permissions(administrator=True)
async def botstatus(interaction: discord.Interaction):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    uptime_seconds = int(time.time() - START_TIME)
    hours, remainder = divmod(uptime_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)

    latency_text = f"{round(bot.latency * 1000)}ms" if math.isfinite(bot.latency) else "計測中"

    embed = discord.Embed(title="🩺 Bot稼働状況", color=0x5865F2)
    embed.add_field(name="Discord APIレイテンシ", value=latency_text, inline=True)
    embed.add_field(name="起動からの経過時間", value=f"{hours}時間{minutes}分{seconds}秒", inline=True)
    embed.add_field(
        name="非表示チャンネル自動削除タスク",
        value="✅ 稼働中" if cleanup_expired_hidden_channels.is_running() else "❌ 停止中（要確認）",
        inline=False
    )

    try:
        load_data()
        data_status = "✅ 読み込み可能"
    except Exception as e:
        data_status = f"❌ エラー：{e}"
    try:
        load_hidden_data()
        hidden_status = "✅ 読み込み可能"
    except Exception as e:
        hidden_status = f"❌ エラー：{e}"

    embed.add_field(name="channel_data.json", value=data_status, inline=True)
    embed.add_field(name="hidden_channels.json", value=hidden_status, inline=True)
    embed.set_footer(text="直近のエラーは /recent_errors で確認できます。")

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="recent_errors", description="直近のエラーログを表示します（管理者用）")
@app_commands.default_permissions(administrator=True)
@app_commands.describe(lines="表示する行数（1〜500、デフォルト：40）")
async def recent_errors(interaction: discord.Interaction, lines: app_commands.Range[int, 1, 500] = 40):
    if interaction.user.id != ADMIN_ID:
        await interaction.response.send_message("管理者のみ使用できます。", ephemeral=True)
        return

    if not ERROR_LOG_FILE.exists():
        await interaction.response.send_message("エラーログはまだありません（記録されたエラーがありません）。", ephemeral=True)
        return

    with open(ERROR_LOG_FILE, "r", encoding="utf-8", errors="replace") as f:
        all_lines = f.readlines()

    if not all_lines:
        await interaction.response.send_message("エラーログはまだありません（記録されたエラーがありません）。", ephemeral=True)
        return

    recent = "".join(all_lines[-lines:])
    safe_preview = recent.replace("```", "'''")
    preview = safe_preview[-1850:] if len(safe_preview) > 1850 else safe_preview

    await interaction.response.send_message(
        content=f"直近{min(lines, len(all_lines))}行：\n```\n{preview}\n```",
        file=discord.File(fp=io.BytesIO(recent.encode("utf-8")), filename="recent_errors.log"),
        ephemeral=True
    )
