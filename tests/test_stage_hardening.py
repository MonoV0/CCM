"""stage_bot のセキュリティ・権限・レース・コマンド・UI 修正の回帰テスト。"""
import asyncio
import importlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from test_regressions import modules, interaction, stage, http_error  # noqa: F401
from test_stage_participants import guild_and_channel, member, apply_overwrites

pytestmark = [pytest.mark.asyncio, pytest.mark.parametrize('modules', ['stage_bot'], indirect=True)]


def stage_interaction(guild, channel, user):
    return NS(
        guild=guild,
        guild_id=guild.id if guild else None,
        channel=channel,
        user=user,
        message=NS(id=500, edit=AsyncMock()),
        response=NS(
            is_done=lambda: False,
            defer=AsyncMock(),
            send_message=AsyncMock(),
            send_modal=AsyncMock(),
            edit_message=AsyncMock(),
        ),
        followup=NS(send=AsyncMock()),
        edit_original_response=AsyncMock(),
    )


async def test_send_invite_panel_blocks_unauthorized_target_channel_and_disables_view(modules):
    m = modules
    ch = stage(m)
    ch.id = 1
    target = Mock(spec=discord.TextChannel)
    target.id = 200
    target.mention = '#announcements'
    target.send = AsyncMock(return_value=NS(id=999))
    target.permissions_for.return_value = NS(view_channel=True, send_messages=False)

    inter = stage_interaction(
        NS(id=9, get_channel=lambda cid: target if cid == 200 else (ch if cid == 1 else None)),
        ch,
        NS(id=7, mention='<@7>'),
    )
    stage_context = importlib.import_module('stage_context')
    view = m.views.SendInvitePanelView('1', target_channel=ch)
    assert isinstance(view, stage_context.StageView)
    select = view.children[0]
    select._values = [NS(id=200)]
    await select.callback(inter)
    target.send.assert_not_awaited()
    assert '権限' in inter.followup.send.call_args.args[0]

    # 送信権限ありなら送信し、元メッセージのセレクトを無効化する
    target.permissions_for.return_value = NS(view_channel=True, send_messages=True)
    await select.callback(inter)
    target.send.assert_awaited_once()
    inter.message.edit.assert_awaited_once()
    assert inter.message.edit.call_args.kwargs.get('view') is None


async def test_stream_announce_blocks_unauthorized_channel_and_validates_url_and_platform(modules):
    m = modules
    utils = importlib.import_module('utils')
    stage_context = importlib.import_module('stage_context')
    ch = stage(m)
    # 偽装URL・不正URLを拒否し、ホスト名ベースでプラットフォーム判別
    assert utils.detect_platform('https://phishing.example/youtube.com') == ('📡', '配信')
    assert utils.detect_platform('https://www.youtube.com/watch?v=abc') == ('🔴', 'YouTube')
    assert not utils.validate_stream_url('https://example.com/a) @everyone')
    assert not utils.validate_stream_url('https://example.com/\nfoo')
    assert utils.validate_stream_url('https://youtu.be/abc123')

    target = Mock(spec=discord.TextChannel)
    target.id = 201
    target.mention = '#secret'
    target.send = AsyncMock()
    target.permissions_for.return_value = NS(view_channel=False, send_messages=False)

    user = NS(id=7, mention='<@7>', display_name='Host', display_avatar=NS(url='https://cdn.discordapp.com/a.png'))
    inter = stage_interaction(
        NS(id=9, get_channel=lambda cid: target if cid == 201 else (ch if cid == 1 else None)),
        ch,
        user,
    )
    view = m.views.StreamAnnounceSendView(
        url='https://youtu.be/abc', icon='🔴', platform_name='YouTube',
        comment='hello', stage_channel=ch, host=user,
    )
    assert isinstance(view, stage_context.StageView)
    select = view.children[0]
    select._values = [NS(id=201)]
    await select.callback(inter)
    target.send.assert_not_awaited()
    assert '権限' in inter.followup.send.call_args.args[0]


async def test_child_views_inherit_stage_view_and_restrict_creator_only_actions(modules):
    m = modules
    ch = stage(m)
    m.storage.temp_channels['1']['creator_id'] = 7
    m.storage.temp_channels['1']['sub_admins'] = [8]

    # サブ管理者 (id=8) は manage_channels=False で sub_admins に入っている
    sub_user = NS(id=8, guild_permissions=NS(manage_guild=False, administrator=False))
    creator_user = NS(id=7, guild_permissions=NS(manage_guild=False, administrator=False))
    ch.permissions_for.side_effect = lambda u: NS(manage_channels=(u.id == 7))

    guild = NS(id=9, get_channel=lambda cid: ch if cid == 1 else None)
    sub_inter = stage_interaction(guild, ch, sub_user)
    creator_inter = stage_interaction(guild, ch, creator_user)

    # サブ管理者は BlockMenuView / TicketIssueView は使えるが DeleteConfirmView / SubAdminView は不可
    assert await m.views.BlockMenuView(ch).interaction_check(sub_inter)
    assert await m.views.TicketIssueView(ch).interaction_check(sub_inter)
    assert not await m.views.DeleteConfirmView(ch).interaction_check(sub_inter)
    assert not await m.views.SubAdminView(ch).interaction_check(sub_inter)

    # 作成者は DeleteConfirmView / SubAdminView を使える
    assert await m.views.DeleteConfirmView(ch).interaction_check(creator_inter)
    assert await m.views.SubAdminView(ch).interaction_check(creator_inter)

    # 解除されたサブ管理者は既存メニューでも拒否される
    m.storage.temp_channels['1']['sub_admins'] = []
    assert not await m.views.BlockMenuView(ch).interaction_check(sub_inter)


async def test_new_stage_restricts_everyone_and_grants_member_roles(modules, monkeypatch):
    m = modules
    guild, channel = guild_and_channel(m, role_names=('member', 'ex_member'))
    creator = member(guild, 7, discord.utils.get(guild.roles, name='member'))
    unonboarded = member(guild, 6)
    ex_user = member(guild, 8, discord.utils.get(guild.roles, name='ex_member'))

    create = AsyncMock(return_value=channel)
    monkeypatch.setattr(discord.Guild, 'create_stage_channel', create)

    async def move_to(destination):
        guild._add_channel(destination)
        guild._update_voice_state({'user_id': str(creator.id), 'session_id': 'test', 'deaf': False,
                                  'mute': False, 'self_deaf': False, 'self_mute': False,
                                  'suppress': True}, destination.id)

    monkeypatch.setattr(discord.Member, 'move_to', AsyncMock(side_effect=move_to))
    monkeypatch.setattr(discord.Member, 'edit', AsyncMock())
    monkeypatch.setattr(discord.StageChannel, 'create_instance', AsyncMock())
    monkeypatch.setattr(discord.StageChannel, 'send', AsyncMock())

    assert await m.events.create_temp_stage(creator, {}) is channel
    assert m.storage.temp_channels[str(channel.id)]['creator_id'] == creator.id
    apply_overwrites(channel, create.call_args.kwargs['overwrites'])

    # オンボーディング未完了者 (@everyone のみ) は閲覧も接続もできない
    assert not channel.permissions_for(unonboarded).view_channel
    assert not channel.permissions_for(unonboarded).connect
    # member / ex_member は閲覧・接続・チャット・挙手ができる
    ex_perms = channel.permissions_for(ex_user)
    assert ex_perms.view_channel and ex_perms.connect and ex_perms.send_messages and ex_perms.request_to_speak


async def test_move_failure_cleans_up_orphaned_empty_stage(modules, monkeypatch):
    m = modules
    guild, channel = guild_and_channel(m)
    creator = member(guild, 7, discord.utils.get(guild.roles, name='member'))
    monkeypatch.setattr(discord.Guild, 'create_stage_channel', AsyncMock(return_value=channel))
    monkeypatch.setattr(discord.Member, 'move_to', AsyncMock(side_effect=http_error(discord.HTTPException)))
    delete = AsyncMock()
    monkeypatch.setattr(discord.StageChannel, 'delete', delete)
    monkeypatch.setattr(discord.StageChannel, 'create_instance', AsyncMock())
    monkeypatch.setattr(discord.StageChannel, 'send', AsyncMock())

    result = await m.events.create_temp_stage(creator, {})
    assert result is None
    delete.assert_awaited_once()
    assert str(channel.id) not in m.storage.temp_channels


async def test_subadmin_add_grants_view_connect_without_manage_channels(modules):
    m = modules
    ch = stage(m)
    m.storage.temp_channels['1']['creator_id'] = 7
    target_member = Mock(spec=discord.Member)
    target_member.id = 8
    target_member.bot = False
    target_member.mention = '<@8>'
    target_member.guild_permissions = discord.Permissions.none()
    ch.permissions_for.side_effect = lambda u: NS(manage_channels=(u.id == 7))
    ch.overwrites_for.return_value = discord.PermissionOverwrite()

    inter = stage_interaction(
        NS(id=9, get_channel=lambda cid: ch if cid == 1 else None),
        ch,
        NS(id=7, guild_permissions=NS(manage_guild=False, administrator=False)),
    )
    view = m.views.SubAdminAddView(ch)
    select = view.children[0]
    select._values = [target_member]
    await select.callback(inter)

    ow = ch.set_permissions.call_args.kwargs['overwrite']
    assert ow.view_channel is True and ow.connect is True
    assert ow.manage_channels is not True
    assert 8 in m.storage.temp_channels['1']['sub_admins']


async def test_recent_errors_owner_only_and_lines_bounded(modules, monkeypatch):
    m = modules
    bot_core = importlib.import_module('bot_core')
    bot_core.BOT_OWNER_ID = 99
    bot_core.ERROR_LOG_PATH.write_text('line1\nline2\nline3\n', encoding='utf-8')
    non_owner = stage_interaction(NS(id=9), None, NS(id=7))
    await m.commands.stage_recent_errors.callback(non_owner, lines=2)
    assert '所有者' in non_owner.response.send_message.call_args.args[0]
    assert 'file' not in non_owner.response.send_message.call_args.kwargs

    # Range metadata 確認 (1..500)
    param = m.commands.stage_recent_errors._params['lines']
    assert param.min_value == 1 and param.max_value == 500


async def test_botstatus_validates_corrupt_json_readonly_and_handles_nan_latency(modules, monkeypatch):
    m = modules
    bot_core = importlib.import_module('bot_core')
    m.storage.TEMP_CHANNELS_PATH.write_text('{corrupt', encoding='utf-8')
    monkeypatch.setattr(type(bot_core.bot), 'latency', property(lambda self: float('nan')))
    inter = stage_interaction(NS(id=9), None, NS(id=99))
    await m.commands.stage_botstatus.callback(inter)
    embed = inter.response.send_message.call_args.kwargs['embed']
    fields = {f.name: f.value for f in embed.fields}
    assert 'エラー' in fields['temp_channels.json']
    # 読み取り専用チェックでありファイルを退避・変更していないこと
    assert m.storage.TEMP_CHANNELS_PATH.exists()
    assert not list(m.storage.DATA_DIR.glob('temp_channels.json.corrupt-*'))


async def test_ticket_format_alphanumeric_and_preset_validation(modules):
    m = modules
    utils = importlib.import_module('utils')
    for _ in range(50):
        t = utils.generate_ticket()
        assert len(t) == 8 and t.isalnum() and t.isupper()

    ch = stage(m)
    inter = stage_interaction(NS(id=9, get_channel=lambda cid: ch), ch, NS(id=7))
    modal = m.views.PresetSaveModal(target_channel=ch)
    modal.label_field._value = '   '
    modal.name_field._value = 'stage'
    modal.topic_field._value = ''
    modal.limit_field._value = ''
    await modal.on_submit(inter)
    assert '7' not in m.storage.user_presets
    assert 'プリセット名' in inter.followup.send.call_args.args[0]


async def test_guild_commands_have_guild_only_decorator(modules):
    m = modules
    for cmd_name in ('stage_setup', 'stage_join', 'stage_ticket', 'stage_panel',
                     'stage_reaction', 'stage_botstatus', 'stage_recent_errors'):
        cmd = getattr(m.commands, cmd_name)
        assert cmd.guild_only is True, f'{cmd_name} must be guild_only'
