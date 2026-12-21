"""
チャンネル操作まわりの共通処理: 個人チャンネルの検索・作成・権限復元、
チャンネル一覧indexの更新、embed生成ヘルパーなど。
"""
import asyncio
from datetime import datetime, timezone

import discord

from storage import (
    HIDDEN_DATA_LOCK,
    load_data,
    save_data,
    load_hidden_data,
    save_hidden_data,
    load_kept_data,
    save_kept_data,
    GRADE_CATEGORIES,
    EXTERNAL_CATEGORY_NAME,
    INDEX_CHANNEL_NAME,
    MAX_CHANNELS_PER_CATEGORY,
    HIDDEN_RETENTION_DAYS,
    RULES_TEXT,
    personal_category_bases,
)
from bot_core import ADMIN_ID, logger

_index_locks: dict[tuple[int, int], asyncio.Lock] = {}
_category_locks: dict[tuple[int, str], asyncio.Lock] = {}
_refresh_pending: set[tuple[int, int]] = set()
_refresh_tasks: dict[tuple[int, int], asyncio.Task] = {}


def bot_channel_overwrite() -> discord.PermissionOverwrite:
    """Administrator 権限なしの最小権限環境でもBot自身が操作できるよう明示許可する。"""
    return discord.PermissionOverwrite(
        view_channel=True,
        read_messages=True,
        send_messages=True,
        manage_channels=True,
        manage_messages=True,
        read_message_history=True,
    )


def _with_bot_overwrite(overwrites: dict, guild) -> dict:
    me = getattr(guild, "me", None)
    if me is not None:
        overwrites[me] = bot_channel_overwrite()
    return overwrites


def visible_to_index_audience(channel, index_channel):
    """一覧を見られる全ロール・メンバーが閲覧可能なチャンネルだけを掲載する。"""
    guild = channel.guild
    if any(not isinstance(target, discord.Role) and overwrite.view_channel is True
           and guild.get_member(target.id) is None
           for target, overwrite in index_channel.overwrites.items()):
        return False  # 一覧の個別閲覧者が未キャッシュなら公開範囲を確認できない。
    for role in guild.roles:
        if index_channel.permissions_for(role).view_channel and not channel.permissions_for(role).view_channel:
            return False
    for member in guild.members:
        if index_channel.permissions_for(member).view_channel and not channel.permissions_for(member).view_channel:
            return False
    # 未キャッシュのメンバーの個別拒否は、一覧の閲覧可否を確認できないため掲載しない。
    return not any(
        not isinstance(target, discord.Role) and overwrite.view_channel is False
        and guild.get_member(target.id) is None
        for target, overwrite in channel.overwrites.items()
    )


async def refresh_existing_channel_indexes(guild, categories=None):
    """既存の一覧のみを更新する。対象外カテゴリに新しい一覧は作らない。"""
    seen = set()
    for category in guild.categories if categories is None else categories:
        if category is None or category.id in seen:
            continue
        seen.add(category.id)
        if not any(isinstance(c, discord.TextChannel) and c.name == INDEX_CHANNEL_NAME for c in category.channels):
            continue
        try:
            await update_channel_index(guild, category)
        except Exception:
            logger.exception("チャンネル一覧の自動更新に失敗しました: guild_id=%s category_id=%s", guild.id, category.id)


def get_channel_owner_id(channel_id: int) -> int | None:
    """channel_data.json から、このチャンネルの所有者ユーザーIDを逆引きする"""
    data = load_data()
    for user_id_str, cid_str in data.items():
        if cid_str == str(channel_id):
            return int(user_id_str)
    return None


def make_guide_embed(member=None) -> discord.Embed:
    """参加時オンボーディング用のサーバー使い方ガイドembed（おみくじ・TLは記載しない）。"""
    grade_names = list(GRADE_CATEGORIES.values())
    if len(grade_names) >= 2:
        grade_range = f"`{grade_names[0]}`〜`{grade_names[-1]}`"
    elif grade_names:
        grade_range = f"`{grade_names[0]}`"
    else:
        grade_range = "学年カテゴリ"

    prefix = f"{member.mention} ようこそ！\n" if member is not None else ""
    embed = make_embed(
        step=1,
        title="📖 CCM サーバーガイド",
        description=(
            f"{prefix}"
            "参加手続きを進める前に、このサーバーの使い方・利用規約・データの取り扱いをご確認ください。\n"
            "下のボタンで同意すると、**参加区分選択 → 学年選択**（在学生・既卒生のみ）を経て個人チャンネルが用意されます。"
        ),
        color=0x5865F2,
    )
    embed.add_field(
        name="📝 個人チャンネル（日報・メモなど）",
        value=(
            f"・{grade_range} または `{EXTERNAL_CATEGORY_NAME}` に自分専用のチャンネルが作られます（既存チャンネルがある場合は復帰できます）。\n"
            f"・各カテゴリ先頭の **{INDEX_CHANNEL_NAME}** や `/find` で閲覧可能なチャンネルを探せます。\n"
            "・チャンネル名変更は `/rename` で行えます。"
        ),
        inline=False,
    )
    embed.add_field(
        name="📨 メンバーの招待（審査制）",
        value=(
            "・`/invite` から相手の名前と関係性を入力して申請します。\n"
            "・管理者の承認後、1回限り・24時間有効の招待リンクが申請者へDMされます（確認は `/invite_status`）。"
        ),
        inline=False,
    )
    embed.add_field(
        name="🎤 一時ステージ（通話・作業・配信）",
        value=(
            "・「ステージを作成」ボイスチャンネルに参加すると専用ステージが自動作成され、全員退出で自動削除されます。\n"
            "・公開／非公開・パスワード／チケット招待・サブ管理者・配信告知などが利用できます（詳細は `/stage-help`）。"
        ),
        inline=False,
    )
    embed.add_field(
        name="🚪 退出・データ管理",
        value=(
            f"・`/leave`：個人チャンネルを「削除」「非表示（{HIDDEN_RETENTION_DAYS}日後自動削除）」「そのまま残す（公開アーカイブ）」から選んで退出できます。\n"
            "・`/export_my_channel`（履歴DM受け取り）・`/delete_my_data`（在籍したまま削除）・`/mydata`・`/privacy`・`/help`"
        ),
        inline=False,
    )
    return embed


def make_rules_embed() -> discord.Embed:
    """利用規約embed。"""
    return discord.Embed(
        title="📋 利用規約",
        description=RULES_TEXT,
        color=0x5865F2,
    )


def make_privacy_embed() -> discord.Embed:
    """データの取り扱いについての説明embed。オンボーディング時と /privacy コマンドの両方で使う。"""
    embed = discord.Embed(title="🔒 データの取り扱いについて", color=0x57F287)
    embed.add_field(
        name="📌 保存する情報",
        value=(
            "・あなたのDiscordユーザーIDと個人チャンネルIDの紐付け\n"
            "・退出時のチャンネル管理記録（非表示化日時・公開アーカイブ登録日時）\n"
            "・`/invite` の招待申請記録（申請者ID・相手の名前・人物/関係性・審査結果・招待コード・有効期限）\n"
            "・一時ステージBot利用時の一時設定（作成者・サブ管理者・招待/ブロックID・パスワードはステージ終了時に削除）およびマイ・プリセット設定\n"
            "（個人チャンネルのメッセージ内容そのものはBot側のデータベースには保存されません。Discord上のチャンネルに残るのみです）"
        ),
        inline=False
    )
    embed.add_field(
        name="⏳ 保持期間",
        value=(
            "・通常利用中は個人チャンネルの紐付けを保持します。\n"
            f"・`/leave` で「非表示にする」を選んだ場合、非表示化から**{HIDDEN_RETENTION_DAYS}日後**にチャンネルごと自動的に完全削除されます。\n"
            "・`/leave` で「そのまま残す」を選んだ場合は、公開アーカイブとして保持され、再参加時に自動で復帰します。\n"
            f"・`/leave` を使わない退出・キック・除名の場合は非表示化され、管理者のみ閲覧可能な状態で保持後**{HIDDEN_RETENTION_DAYS}日後**に自動削除されます。"
        ),
        inline=False
    )
    embed.add_field(
        name="👀 アクセスできる人",
        value=(
            f"・通常時：本人／`member`・`ex_member`ロールを持つメンバー（閲覧制限のないチャンネルは `{INDEX_CHANNEL_NAME}` にも掲載されます）\n"
            "・非表示化後：管理者のみ\n"
            "・`/invite` の申請内容：審査を行う管理者のみ（承認後に申請者へ届く転送用メッセージに人物説明は含まれません）"
        ),
        inline=False
    )
    embed.add_field(
        name="🧰 本人が使えるセルフサービスコマンド",
        value=(
            "`/mydata` — 自分の登録状況を確認\n"
            "`/export_my_channel` — 自分のチャンネルの投稿内容をDMでファイル受け取り\n"
            "`/delete_my_data` — 在籍したまま自分のチャンネルと登録データを削除\n"
            "`/privacy` — この説明をいつでも再表示"
        ),
        inline=False
    )
    embed.add_field(
        name="🛠️ 管理者による操作について",
        value="・`/reset` が管理者によって実行された場合、事前と事後にDMで通知が届きます。",
        inline=False
    )
    embed.set_footer(text="ご不明点があれば管理者までお気軽にご連絡ください。")
    return embed


def make_onboarding_step1_embeds(member=None) -> list[discord.Embed]:
    """オンボーディングStep 1の3 Embed（①サーバーガイド → ②利用規約 → ③データの取り扱い）を返す。"""
    return [
        make_guide_embed(member),
        make_rules_embed(),
        make_privacy_embed(),
    ]


def make_embed(step: int, title: str, description: str, color: int = 0x5865F2) -> discord.Embed:
    steps = ["ルール確認", "参加区分選択", "学年選択"]
    step_str = " → ".join(
        f"**✅ {s}**" if i + 1 < step else f"**👉 {s}**" if i + 1 == step else s
        for i, s in enumerate(steps)
    )
    embed = discord.Embed(title=title, description=description, color=color)
    embed.set_footer(text=f"STEP {step}/3　{step_str}")
    return embed


def is_personal_channel_category(category_name, base_names):
    """カテゴリ名が個人チャンネル用のベース名、または細分化された「-2」「-3」等かを判定"""
    for base in base_names:
        if category_name == base or category_name.startswith(base + "-"):
            return True
    return False


async def get_existing_channel(guild, member):
    data = load_data()
    user_id = str(member.id)

    # jsonにチャンネルIDが記録されていればそれを優先
    if user_id in data:
        channel = guild.get_channel(int(data[user_id]))
        if channel:
            return channel
        else:
            # チャンネルが削除済みならjsonからも削除
            del data[user_id]
            save_data(data)

    # フォールバック検索（細分化カテゴリ「-2」「-3」なども対象）
    all_category_names = personal_category_bases()
    channel_name = member.name.lower().replace(" ", "-")

    target_categories = [
        c for c in guild.categories if is_personal_channel_category(c.name, all_category_names)
    ]

    # 他人に紐付いたチャンネル・他人の非表示/公開アーカイブチャンネルは候補にしない。
    claimed = {cid for uid, cid in data.items() if uid != user_id}
    claimed |= {cid for cid, info in load_hidden_data().items() if str(info.get("user_id")) != user_id}
    claimed |= {cid for cid, info in load_kept_data().items() if str(info.get("user_id")) != user_id}

    def candidates():
        for category in target_categories:
            for channel in category.channels:
                if channel.name != INDEX_CHANNEL_NAME and str(channel.id) not in claimed:
                    yield channel

    # 1st pass: 「manage_channels権限を持っている」＝本当の所有者だけが持つ権限で判定する。
    for channel in candidates():
        if channel.overwrites_for(member).manage_channels is True:
            data[user_id] = str(channel.id)
            save_data(data)
            return channel

    # 2nd pass: チャンネル名一致の最終手段（既に別の個人に manage_channels が付いているチャンネルは除外）
    for channel in candidates():
        overwrites = getattr(channel, "overwrites", None) or {}
        has_other_owner = any(
            not isinstance(target, discord.Role)
            and getattr(target, "id", None) not in (member.id, getattr(getattr(guild, "me", None), "id", None))
            and ow.manage_channels is True
            for target, ow in overwrites.items()
        )
        if has_other_owner:
            continue
        if channel.name == channel_name:
            data[user_id] = str(channel.id)
            save_data(data)
            return channel

    return None


async def restore_channel_permissions(channel, guild, member):
    """非表示状態や公開アーカイブ状態から復帰したユーザーの個人チャンネルに、
    通常時の閲覧権限（@everyone非表示・member/ex_memberロール閲覧可・本人フル権限・Bot権限）を再設定する"""
    member_role = discord.utils.get(guild.roles, name="member")
    ex_member_role = discord.utils.get(guild.roles, name="ex_member")

    overwrites = _with_bot_overwrite(
        {
            guild.default_role: discord.PermissionOverwrite(read_messages=False, send_messages=False),
            member: discord.PermissionOverwrite(
                read_messages=True,
                send_messages=True,
                manage_messages=True,
                manage_channels=True,
            ),
        },
        guild,
    )
    if member_role:
        overwrites[member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)
    if ex_member_role:
        overwrites[ex_member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

    # 1回の edit で一括反映し、イベント連鎖による一覧再構築嵐を避ける。
    if hasattr(channel, "edit"):
        await channel.edit(overwrites=overwrites, reason="個人チャンネル権限の復元")
    else:
        for target, ow in overwrites.items():
            await channel.set_permissions(target, overwrite=ow)

    # 非表示（自動削除待ち）または公開アーカイブ記録を解除する
    was_hidden = False
    async with HIDDEN_DATA_LOCK:
        hidden_data = load_hidden_data()
        if str(channel.id) in hidden_data:
            del hidden_data[str(channel.id)]
            save_hidden_data(hidden_data)
            was_hidden = True

    kept_data = load_kept_data()
    if str(channel.id) in kept_data:
        del kept_data[str(channel.id)]
        save_kept_data(kept_data)

    if was_hidden and channel.category:
        try:
            await update_channel_index(guild, channel.category)
        except Exception:
            pass


async def get_or_create_available_category(guild, base_name):
    """base_nameのカテゴリに空きがあればそれを、上限（49ch）に達していれば
    「base_name-2」「base_name-3」...という細分化カテゴリを自動的に作成/使用する"""
    lock = _category_locks.setdefault((guild.id, base_name), asyncio.Lock())
    async with lock:
        suffix = 1
        while True:
            name = base_name if suffix == 1 else f"{base_name}-{suffix}"
            category = discord.utils.get(guild.categories, name=name)
            if not category:
                category_overwrites = _with_bot_overwrite(
                    {guild.default_role: discord.PermissionOverwrite(read_messages=False)},
                    guild,
                )
                category = await guild.create_category(name, overwrites=category_overwrites)
                return category
            if len(category.channels) < MAX_CHANNELS_PER_CATEGORY:
                return category
            suffix += 1


async def update_channel_index(guild, category):
    # 権限イベントと手動更新が重なっても古い一覧が後から書き戻されないよう直列化する。
    lock = _index_locks.setdefault((guild.id, category.id), asyncio.Lock())
    async with lock:
        await _update_channel_index(guild, category)


async def _update_channel_index(guild, category):
    """カテゴリ内の個人チャンネル一覧をindexチャンネルに書き出す（ピン留め・先頭固定）"""
    member_role = discord.utils.get(guild.roles, name="member")
    ex_member_role = discord.utils.get(guild.roles, name="ex_member")

    index_channel = discord.utils.get(category.channels, name=INDEX_CHANNEL_NAME)
    if not index_channel:
        overwrites = _with_bot_overwrite(
            {guild.default_role: discord.PermissionOverwrite(read_messages=False, send_messages=False)},
            guild,
        )
        if member_role:
            overwrites[member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=False)
        if ex_member_role:
            overwrites[ex_member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=False)
        index_channel = await category.create_text_channel(INDEX_CHANNEL_NAME, overwrites=overwrites)

    try:
        await index_channel.edit(position=0)
    except Exception:
        pass

    # 古いリンクを残さない。削除済み以外の失敗は更新失敗として呼び出し元へ返す。
    async for msg in index_channel.history(limit=None):
        if msg.author == guild.me:
            try:
                await msg.delete()
            except discord.NotFound:
                pass

    # 履歴取得・削除中の権限変更も反映するため、掲載内容は最後に組み立てる。
    hidden_data = load_hidden_data()
    data = load_data()
    owner_by_channel = {v: k for k, v in data.items()}

    candidate_channels = [
        c for c in category.channels
        if c.id != index_channel.id
        and isinstance(c, discord.TextChannel)
        and str(c.id) not in hidden_data
        and visible_to_index_audience(c, index_channel)
    ]

    def sort_key(c):
        user_id = owner_by_channel.get(str(c.id))
        member = guild.get_member(int(user_id)) if user_id else None
        return (0, member.display_name.lower()) if member else (1, c.name.lower())

    channels = sorted(candidate_channels, key=sort_key)

    lines = []
    for c in channels:
        user_id = owner_by_channel.get(str(c.id))
        member = guild.get_member(int(user_id)) if user_id else None
        if member:
            lines.append(f"・{c.mention} — **{member.display_name}**")
        else:
            lines.append(f"・{c.mention} — （所有者不明。チャンネル名が変更されている場合は `/find` や `/check_channel` で確認できます）")

    header = f"📌 **{category.name} のチャンネル一覧**（{len(channels)}件）\n\n"

    chunks = []
    current = header
    for line in lines:
        if len(current) + len(line) + 1 > 1900:
            chunks.append(current)
            current = ""
        current += line + "\n"
    chunks.append(current)

    for chunk in chunks:
        sent = await index_channel.send(chunk)
        try:
            await sent.pin()
        except Exception:
            pass


async def create_personal_channel(guild, member, category_name):
    category = await get_or_create_available_category(guild, category_name)

    member_role = discord.utils.get(guild.roles, name="member")
    ex_member_role = discord.utils.get(guild.roles, name="ex_member")

    overwrites = _with_bot_overwrite(
        {
            guild.default_role: discord.PermissionOverwrite(read_messages=False),
            member: discord.PermissionOverwrite(
                read_messages=True,
                send_messages=True,
                manage_messages=True,
                manage_channels=True,
            ),
        },
        guild,
    )
    if member_role:
        overwrites[member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)
    if ex_member_role:
        overwrites[ex_member_role] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

    channel_name = member.name.lower().replace(" ", "-")
    channel = await guild.create_text_channel(channel_name, category=category, overwrites=overwrites)

    # jsonに保存
    data = load_data()
    data[str(member.id)] = str(channel.id)
    save_data(data)

    # 新規作成のお知らせ
    welcome_embed = discord.Embed(
        title="🎉 あなたの個人チャンネルができました！",
        description=(
            f"{member.mention} ここがあなた専用のチャンネルです👋\n"
            "日報などは自由にここに投稿してください。\n\n"
            "💡 チャンネル名の変更は `/rename`\n"
            "💡 コマンド一覧は `/help`（一時ステージは `/stage-help`）\n"
            "💡 データの取り扱いは `/privacy` でいつでも確認できます。"
        ),
        color=0x57F287
    )
    # 投稿・一覧更新は補助処理。登録済みチャンネルの返却を妨げない。
    try:
        await channel.send(content=member.mention, embed=welcome_embed)
    except discord.HTTPException:
        logger.exception("個人チャンネル %s の歓迎文投稿に失敗しました。", channel.id)
    try:
        await update_channel_index(guild, category)
    except discord.HTTPException:
        logger.exception("個人チャンネル %s の一覧更新に失敗しました。", channel.id)
    return channel


async def hide_channel_from_others(channel, guild, user_id):
    """管理者（ADMIN_ID）とBot以外の全ユーザー・ロールからチャンネルを見えなくし、
    非表示にした日時を記録する（HIDDEN_RETENTION_DAYS後に自動削除するため）"""
    overwrites = _with_bot_overwrite(
        {guild.default_role: discord.PermissionOverwrite(read_messages=False, send_messages=False)},
        guild,
    )
    admin_member = guild.get_member(ADMIN_ID)
    if admin_member:
        overwrites[admin_member] = discord.PermissionOverwrite(read_messages=True, send_messages=True)

    # 一括 edit で瞬間的な公開漏れとイベント連鎖による再構築嵐を防ぐ。
    if hasattr(channel, "edit"):
        await channel.edit(overwrites=overwrites, reason="退出に伴う個人チャンネル非表示化")
    else:
        for target in list(channel.overwrites.keys()):
            try:
                await channel.set_permissions(target, overwrite=None)
            except Exception:
                pass
        for target, ow in overwrites.items():
            await channel.set_permissions(target, overwrite=ow)

    # 保持期限管理用に非表示化した日時を排他ロック付きで記録
    async with HIDDEN_DATA_LOCK:
        hidden_data = load_hidden_data()
        hidden_data[str(channel.id)] = {
            "user_id": str(user_id),
            "hidden_at": datetime.now(timezone.utc).isoformat(),
        }
        save_hidden_data(hidden_data)

    # 非表示化により通常メンバーからは見えなくなるため、一覧indexからも外す
    if channel.category:
        try:
            await update_channel_index(guild, channel.category)
        except Exception:
            pass
