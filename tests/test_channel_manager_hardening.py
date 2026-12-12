"""channel_manager のセキュリティ・最小権限・レース・退出アーカイブ・⭐廃止・TL/おみくじ修正の回帰テスト。"""
import asyncio
import importlib
import io
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest
from openpyxl import load_workbook

from test_regressions import modules, interaction, http_error  # noqa: F401
from test_stage_participants import guild_and_channel, member, apply_overwrites

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize('modules', ['channel_manager'], indirect=True)]


async def test_private_overwrites_include_guild_me_without_administrator(modules, monkeypatch):
    m = modules
    utils = importlib.import_module('utils')
    guild, _ = guild_and_channel(m)
    user = member(guild, 7, discord.utils.get(guild.roles, name='member'))
    guild._add_member(user)

    category = discord.CategoryChannel(state=guild._state, guild=guild,
                                       data={'id': '40', 'name': '日報_A26', 'position': 0, 'permission_overwrites': []})
    created_cat = AsyncMock(return_value=category)
    monkeypatch.setattr(discord.Guild, 'create_category', created_cat)
    await utils.get_or_create_available_category(guild, '日報_A26')
    assert guild.me in created_cat.call_args.kwargs['overwrites']
    assert created_cat.call_args.kwargs['overwrites'][guild.me].view_channel is True

    ch = discord.TextChannel(state=guild._state, guild=guild, data={
        'id': '60', 'name': 'user7', 'type': 0, 'position': 0, 'parent_id': '40', 'permission_overwrites': [],
    })
    guild._add_channel(category)
    guild._add_channel(ch)

    create_text = AsyncMock(return_value=ch)
    monkeypatch.setattr(discord.Guild, 'create_text_channel', create_text)
    monkeypatch.setattr(discord.TextChannel, 'set_permissions', AsyncMock())
    monkeypatch.setattr(discord.TextChannel, 'send', AsyncMock())
    monkeypatch.setattr(utils, 'update_channel_index', AsyncMock())

    await utils.create_personal_channel(guild, user, '日報_A26')
    ow = create_text.call_args.kwargs['overwrites']
    assert guild.me in ow and ow[guild.me].view_channel is True
    apply_overwrites(ch, ow)
    assert ch.permissions_for(guild.me).view_channel is True

    # hide_channel_from_others も edit(overwrites=...) で guild.me を維持する
    edited = AsyncMock()
    monkeypatch.setattr(discord.TextChannel, 'edit', edited)
    await utils.hide_channel_from_others(ch, guild, user.id)
    edited.assert_awaited_once()
    hidden_ow = edited.call_args.kwargs['overwrites']
    assert guild.me in hidden_ow and hidden_ow[guild.me].view_channel is True


async def test_find_filters_hidden_and_unreadable_channels(modules):
    m = modules
    guild, _ = guild_and_channel(m)
    m_role = discord.utils.get(guild.roles, name='member')
    caller = member(guild, 7, m_role)
    owner_pub = member(guild, 8, m_role)
    owner_priv = member(guild, 10, m_role)
    owner_hid = member(guild, 11, m_role)
    for u in (caller, owner_pub, owner_priv, owner_hid):
        guild._add_member(u)

    def make_ch(cid, name, ow):
        ch = discord.TextChannel(state=guild._state, guild=guild, data={
            'id': str(cid), 'name': name, 'type': 0, 'position': 0, 'permission_overwrites': [],
        })
        apply_overwrites(ch, ow)
        guild._add_channel(ch)
        return ch

    make_ch(60, 'pub', {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        m_role: discord.PermissionOverwrite(view_channel=True)})
    make_ch(61, 'priv', {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                         owner_priv: discord.PermissionOverwrite(view_channel=True)})
    make_ch(62, 'hid', {guild.default_role: discord.PermissionOverwrite(view_channel=False),
                        m_role: discord.PermissionOverwrite(view_channel=True)})

    m.storage.save_data({'8': '60', '10': '61', '11': '62'})
    m.storage.save_hidden_data({'62': {'user_id': '11', 'hidden_at': datetime.now(timezone.utc).isoformat()}})

    inter = NS(guild=guild, user=caller, response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))
    await m.commands.find.callback(inter, name='user')
    text = inter.followup.send.call_args.args[0]
    assert '<#60>' in text
    assert '<#61>' not in text
    assert '<#62>' not in text


async def test_cleanup_expired_hidden_preserves_concurrent_hides(modules, monkeypatch):
    m = modules
    old_ts = (datetime.now(timezone.utc) - timedelta(days=35)).isoformat()
    new_ts = datetime.now(timezone.utc).isoformat()
    m.storage.save_hidden_data({'1': {'user_id': '7', 'hidden_at': old_ts}})

    async def slow_delete(**kwargs):
        # 削除待機中に別ユーザーが非表示化された状況を再現
        data = m.storage.load_hidden_data()
        data['2'] = {'user_id': '8', 'hidden_at': new_ts}
        m.storage.save_hidden_data(data)

    ch1 = NS(delete=AsyncMock(side_effect=slow_delete))
    monkeypatch.setattr(m.events.bot, 'get_channel', lambda cid: ch1 if cid == 1 else None)
    await m.events.cleanup_expired_hidden_channels()
    remaining = m.storage.load_hidden_data()
    assert '1' not in remaining
    assert '2' in remaining


async def test_leave_delete_cleans_json_and_keep_archives_without_hiding(modules, monkeypatch):
    m = modules
    utils = importlib.import_module('utils')
    # 1. 削除して退出 -> channel_data.json から消える
    ch = NS(id=60, category=None, delete=AsyncMock())
    guild = NS(
        me=NS(guild_permissions=NS(kick_members=True)),
        kick=AsyncMock(),
        categories=[],
        get_channel=lambda cid: ch if cid == 60 else None,
    )
    user = NS(id=7, name='taro.yamada')
    m.storage.save_data({'7': '60'})
    view = m.views.KickCancelView(member=user, guild=guild, channel=ch)
    await view.on_timeout()
    assert '7' not in m.storage.load_data()
    guild.kick.assert_awaited_once()

    # 2. そのまま残す -> kept_channels.json に記録され on_member_remove で非表示化されない
    ch2 = NS(id=61, category=None, delete=AsyncMock())
    guild2 = NS(
        me=NS(guild_permissions=NS(kick_members=True)),
        kick=AsyncMock(),
        categories=[],
        get_channel=lambda cid: ch2 if cid == 61 else None,
    )
    user2 = NS(id=8, name='hanako', guild=guild2)
    m.storage.save_data({'8': '61'})
    view2 = m.views.KickCancelView(member=user2, guild=guild2, channel=None, hide_channel=None, keep_channel=ch2)
    await view2.on_timeout()
    assert '61' in m.storage.load_kept_data()

    hide_mock = AsyncMock()
    monkeypatch.setattr(m.events, 'hide_channel_from_others', hide_mock)
    monkeypatch.setattr(m.events, 'get_existing_channel', AsyncMock(return_value=ch2))
    await m.events.on_member_remove(user2)
    hide_mock.assert_not_awaited()


async def test_favorites_feature_is_removed(modules):
    m = modules
    utils = importlib.import_module('utils')
    assert not hasattr(m.commands, 'setup_selfpanel')
    assert not hasattr(m.views, 'ChannelSettingsView')
    assert not hasattr(m.storage, 'load_starred_data')
    assert not hasattr(utils, 'rebuild_favorites_index')


async def test_invite_target_channel_skips_welcome_and_personal_channels(modules):
    inv = importlib.import_module('invitations')
    guild = NS(me=NS(id=2))
    def ch(cid, name, cat_name):
        return NS(id=cid, name=name, category=NS(name=cat_name) if cat_name else None,
                  permissions_for=lambda _: NS(create_instant_invite=True))

    welcome = ch(1, 'ようこそ-new', 'ようこそ')
    personal = ch(2, 'taro', '日報_A26')
    general = ch(3, 'お知らせ', '案内')
    guild.text_channels = [welcome, personal, general]
    assert inv.select_invite_channel(guild) is general


async def test_on_member_remove_matches_welcome_by_overwrite_and_skips_bots(modules, monkeypatch):
    m = modules
    welcome_ch = Mock(spec=discord.TextChannel)
    welcome_ch.name = 'ようこそ-taroyamada'  # Discord がドット除去した実名
    welcome_ch.overwrites_for.return_value = discord.PermissionOverwrite(view_channel=True)
    welcome_ch.delete = AsyncMock()
    welcome_cat = NS(name='ようこそ', channels=[welcome_ch])
    guild = NS(categories=[welcome_cat])
    departed = NS(id=7, name='Taro.Yamada', bot=False, guild=guild)
    monkeypatch.setattr(m.events, 'get_existing_channel', AsyncMock(return_value=None))

    await m.events.on_member_remove(departed)
    welcome_ch.delete.assert_awaited_once()

    # Bot はスキップ
    welcome_ch.delete.reset_mock()
    bot_member = NS(id=99, name='stage-bot', bot=True, guild=guild)
    await m.events.on_member_remove(bot_member)
    welcome_ch.delete.assert_not_awaited()


async def test_delete_my_data_survives_not_found_after_channel_deleted(modules):
    m = modules
    ch = NS(id=1, category=None, delete=AsyncMock())
    m.storage.save_data({'7': '1'})
    inter = interaction(ch)
    inter.edit_original_response = AsyncMock(side_effect=http_error(discord.NotFound))
    await m.views.DeleteMyDataConfirmView(ch).confirm.callback(inter)
    assert '7' not in m.storage.load_data()


async def test_manual_gacha_history_is_separated_from_auto_tl(modules, monkeypatch, tmp_path):
    t = importlib.import_module('timeline')
    c = importlib.import_module('timeline_commands')
    monkeypatch.setattr(t, 'STATE_FILE', tmp_path / 'state.json')
    post_msg = NS(
        id=101, content='今日の日報', attachments=[], embeds=[],
        author=NS(id=7, bot=False, display_name='taro', display_avatar=NS(url='https://cdn.discordapp.com/a.png')),
        reactions=[], created_at=datetime.now(timezone.utc),
        channel=NS(id=10, name='diary', category=NS(id=1, name='日報_A26')),
        jump_url='https://discord.com/channels/1/10/101',
    )
    post_msg.channel.fetch_message = AsyncMock(return_value=post_msg)
    monkeypatch.setattr(t, 'collect', AsyncMock(return_value=([post_msg], 0)))
    monkeypatch.setattr(t, 'source_channels', lambda *a, **kw: [NS(id=10)])
    inter = NS(guild=NS(id=1), user=NS(id=7), response=NS(defer=AsyncMock()), followup=NS(send=AsyncMock()))

    await c.diary_gacha.callback(inter)
    state = t.load_state()['1']
    # 自動TLの recent_picks は消費されない
    assert '101' not in state.get('recent_picks', {})
    # ガチャ自身の履歴には記録される
    assert '101' in state.get('gacha_recent_picks', {})


async def test_timeline_shared_audience_fails_closed_on_uncached_member_deny(modules):
    t = importlib.import_module('timeline')
    guild, _ = guild_and_channel(modules)
    m_role = discord.utils.get(guild.roles, name='member')
    dest = discord.TextChannel(state=guild._state, guild=guild, data={
        'id': '50', 'name': 'tl', 'type': 0, 'position': 0, 'permission_overwrites': [],
    })
    src = discord.TextChannel(state=guild._state, guild=guild, data={
        'id': '60', 'name': 'diary', 'type': 0, 'position': 0, 'permission_overwrites': [],
    })
    base = {guild.default_role: discord.PermissionOverwrite(view_channel=False),
            m_role: discord.PermissionOverwrite(view_channel=True, read_message_history=True)}
    apply_overwrites(dest, base)
    src_ow = dict(base)
    src_ow[discord.Object(id=777, type=discord.Member)] = discord.PermissionOverwrite(read_message_history=False)
    apply_overwrites(src, src_ow)
    assert not t.shared_audience(src, dest)


async def test_omikuji_sets_quote_prefix_and_skips_bot_messages(modules):
    m = importlib.import_module('omikuji')
    bot_msg = NS(id=1, content='bot text', author=NS(name='bot', bot=True), jump_url='u1',
                 reactions=[NS(emoji=NS(name='Ni_logo2W'), count=1)])
    human_msg = NS(id=2, content='=SUM(A1:A2)', author=NS(name='monovo', bot=False), jump_url='u2',
                   reactions=[NS(emoji=NS(name='Ni_logo2W'), count=1)])

    class Ch:
        id = 10
        def history(self, **kw):
            async def stream():
                yield bot_msg
                yield human_msg
            return stream()

    rows, errors = await m.collect([Ch()], {'done': 0})
    assert [r[0] for r in rows] == [2]
    book = load_workbook(io.BytesIO(m.workbook_bytes(rows, errors, 1)))
    cell = book['おみくじ']['B2']
    assert cell.value == '=SUM(A1:A2)'
    assert cell.quotePrefix is True


async def test_channel_manager_guild_only_and_recent_errors_range(modules):
    m = modules
    for name in ('reset', 'sync_channels', 'link_channel', 'check_channel', 'find',
                 'update_index', 'cleanup_ghost_permissions', 'audit_data', 'rename',
                 'leave', 'mydata', 'export_my_channel', 'delete_my_data'):
        cmd = getattr(m.commands, name)
        assert cmd.guild_only is True, f'{name} must be guild_only'
    param = m.commands.recent_errors._params['lines']
    assert param.min_value == 1 and param.max_value == 500
