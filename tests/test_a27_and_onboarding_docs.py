"""日報_A27 追加・GradeSelectView 動的配置・参加時3 Embed同意文書（TL/おみくじ除外）の回帰テスト。"""
import importlib
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, Mock

import discord
import pytest

from test_regressions import modules, interaction, welcome_interaction  # noqa: F401

FORBIDDEN_ONBOARDING_TERMS = (
    "おみくじ",
    "omikuji",
    "TL",
    "タイムライン",
    "ガチャ",
    "diary_gacha",
    "reaction_search",
)


def _embed_text(embed: discord.Embed) -> str:
    parts = [embed.title or "", embed.description or "", embed.footer.text or ""]
    for field in embed.fields:
        parts.append(field.name or "")
        parts.append(field.value or "")
    return "\n".join(parts)


def _embed_char_count(embed: discord.Embed) -> int:
    total = len(embed.title or "") + len(embed.description or "") + len(embed.footer.text or "")
    for field in embed.fields:
        total += len(field.name or "") + len(field.value or "")
    return total


@pytest.mark.parametrize("modules", ["channel_manager"], indirect=True)
def test_a27_registered_across_storage_timeline_and_invites(modules):
    storage = modules.storage
    timeline = importlib.import_module("timeline")
    invitations = importlib.import_module("invitations")

    assert storage.GRADE_CATEGORIES["A27"] == "日報_A27"
    assert list(storage.GRADE_CATEGORIES.keys()) == ["A21", "A22", "A23", "A24", "A25", "A26", "A27"]

    bases = storage.personal_category_bases()
    assert "日報_A27" in bases
    assert storage.EXTERNAL_CATEGORY_NAME in bases

    settings = timeline.load_settings()
    assert "日報_A27" in settings["source_category_names"]
    assert set(bases).issubset(set(settings["source_category_names"]))

    guild = NS(me=NS(id=2))

    def ch(cid, name, cat_name):
        return NS(
            id=cid,
            name=name,
            category=NS(name=cat_name) if cat_name else None,
            permissions_for=lambda _: NS(create_instant_invite=True),
        )

    a27_ch = ch(1, "freshman", "日報_A27")
    a27_split_ch = ch(2, "freshman2", "日報_A27-2")
    general = ch(3, "お知らせ", "案内")
    guild.text_channels = [a27_ch, a27_split_ch, general]
    assert invitations.select_invite_channel(guild) is general


@pytest.mark.asyncio
@pytest.mark.parametrize("modules", ["channel_manager"], indirect=True)
async def test_grade_select_view_layout_persistence_and_a27_creation(modules, monkeypatch):
    v = modules.views
    view = v.GradeSelectView()
    assert view.is_persistent()

    grade_buttons = [item for item in view.children if isinstance(item, v.GradeButton)]
    back_buttons = [item for item in view.children if isinstance(item, v.BackToRoleButton)]

    assert [b.label for b in grade_buttons] == ["A21", "A22", "A23", "A24", "A25", "A26", "A27"]
    assert [b.row for b in grade_buttons] == [0, 0, 0, 0, 1, 1, 1]
    assert [b.custom_id for b in grade_buttons] == [f"ccm:onboarding:grade:{g}" for g in ["A21", "A22", "A23", "A24", "A25", "A26", "A27"]]
    assert len(back_buttons) == 1
    assert back_buttons[0].row == 2
    assert back_buttons[0].custom_id == "ccm:onboarding:back_to_role"

    a27_button = grade_buttons[-1]
    assert a27_button.category_name == "日報_A27"

    personal = NS(id=77, mention="<#77>", category=NS(name="日報_A27"), send=AsyncMock())
    create = AsyncMock(return_value=personal)
    monkeypatch.setattr(v, "get_existing_channel", AsyncMock(return_value=None))
    monkeypatch.setattr(v, "create_personal_channel", create)
    finish = AsyncMock()
    monkeypatch.setattr(v, "finish_onboarding", finish)

    member_role = NS(name="member")
    ex_member_role = NS(name="ex_member")
    inter = welcome_interaction()
    inter.guild.roles = [member_role, ex_member_role]
    inter.user.roles = [ex_member_role]
    inter.user.add_roles = AsyncMock()
    inter.user.remove_roles = AsyncMock()

    await a27_button.callback(inter)
    create.assert_awaited_once_with(inter.guild, inter.user, "日報_A27")
    inter.user.remove_roles.assert_awaited_once_with(ex_member_role)
    inter.user.add_roles.assert_awaited_once_with(member_role)
    finish.assert_awaited_once_with(inter, personal, restored=False)

    # Discord 5行上限（学年最大4行×4個＝16個）超過時の安全ガード
    monkeypatch.setattr(v, "GRADE_CATEGORIES", {f"A{i}": f"日報_A{i}" for i in range(17)})
    with pytest.raises(ValueError):
        v.GradeSelectView()


def _assert_valid_step1_embeds(embeds, *, expect_mention: str | None):
    assert len(embeds) == 3
    guide, rules, privacy = embeds
    assert "サーバーガイド" in (guide.title or "")
    assert "利用規約" in (rules.title or "")
    assert "データの取り扱い" in (privacy.title or "")

    assert "STEP 1/3" in (guide.footer.text or "")
    if expect_mention:
        assert expect_mention in (guide.description or "")

    guide_text = _embed_text(guide)
    assert "日報_A21" in guide_text and "日報_A27" in guide_text
    assert "日報_外部参加" in guide_text
    assert "/invite" in guide_text
    assert "/stage-help" in guide_text
    assert "/leave" in guide_text

    rules_text = _embed_text(rules)
    assert "member / ex_member" in rules_text
    assert "<@421526096048291840>" in rules_text
    assert "https://discord.com/channels/1438017912492392501/1438497518735593524" in rules_text

    privacy_text = _embed_text(privacy)
    assert "/invite" in privacy_text
    assert "公開アーカイブ" in privacy_text
    assert "30日後" in privacy_text
    assert "一時ステージ" in privacy_text

    total_chars = sum(_embed_char_count(e) for e in embeds)
    assert total_chars < 6000
    for embed in embeds:
        assert len(embed.description or "") <= 4096
        for field in embed.fields:
            assert len(field.value or "") <= 1024

    combined = "\n".join(_embed_text(e) for e in embeds)
    for term in FORBIDDEN_ONBOARDING_TERMS:
        assert term not in combined, f"禁止語 {term!r} がStep 1 Embedに含まれています"


@pytest.mark.asyncio
@pytest.mark.parametrize("modules", ["channel_manager"], indirect=True)
async def test_onboarding_step1_three_embeds_across_all_entry_points(modules):
    m = modules

    # 1. on_member_join
    welcome_ch = NS(send=AsyncMock())
    welcome_cat = NS(name="ようこそ")
    guild = NS(
        id=1,
        default_role=Mock(),
        me=Mock(id=2),
        roles=[],
        categories=[welcome_cat],
        create_text_channel=AsyncMock(return_value=welcome_ch),
    )
    new_member = Mock(id=7, mention="<@7>", bot=False, guild=guild, roles=[])
    new_member.name = "newuser"
    await m.events.on_member_join(new_member)
    _assert_valid_step1_embeds(welcome_ch.send.call_args.kwargs["embeds"], expect_mention="<@7>")

    # 2. RoleSelectView.back_button
    inter = interaction()
    inter.user.roles = []
    inter.guild.roles = []
    await m.views.RoleSelectView().back_button.callback(inter)
    _assert_valid_step1_embeds(inter.followup.send.call_args.kwargs["embeds"], expect_mention=None)

    # 3. perform_reset
    reset_ch = NS(send=AsyncMock())
    reset_guild = NS(
        id=1,
        default_role=Mock(),
        me=Mock(id=2),
        roles=[],
        categories=[welcome_cat],
        create_text_channel=AsyncMock(return_value=reset_ch),
    )
    reset_inter = interaction()
    reset_inter.guild = reset_guild
    target = Mock(id=8, display_name="Target", mention="<@8>", roles=[], send=AsyncMock())
    target.name = "target"
    await m.views.perform_reset(reset_inter, target, None)
    _assert_valid_step1_embeds(reset_ch.send.call_args.kwargs["embeds"], expect_mention="<@8>")


@pytest.mark.asyncio
@pytest.mark.parametrize("modules", ["channel_manager"], indirect=True)
async def test_privacy_command_and_mydata_alignment(modules):
    m = modules
    inter = interaction()
    await m.commands.privacy.callback(inter)
    privacy_embed = inter.response.send_message.call_args.kwargs["embed"]
    privacy_text = _embed_text(privacy_embed)
    for term in FORBIDDEN_ONBOARDING_TERMS:
        assert term not in privacy_text

    mydata_inter = interaction()
    mydata_inter.guild.get_channel = lambda cid: None
    await m.commands.mydata.callback(mydata_inter)
    mydata_embed = mydata_inter.followup.send.call_args.kwargs["embed"]
    mydata_text = _embed_text(mydata_embed)
    assert "紐付けのみ" not in mydata_text
    assert "/privacy" in mydata_text


@pytest.mark.asyncio
@pytest.mark.parametrize("modules", ["channel_manager"], indirect=True)
async def test_personal_channel_welcome_includes_help_stage_help_and_privacy(modules, monkeypatch):
    utils = importlib.import_module("utils")
    category = NS(id=3, name="日報_A27")
    channel = NS(id=60, send=AsyncMock())
    member = Mock()
    member.id = 7
    member.name = "freshman"
    member.mention = "<@7>"
    guild = NS(default_role=Mock(), me=Mock(id=2), roles=[], create_text_channel=AsyncMock(return_value=channel))
    monkeypatch.setattr(utils, "get_or_create_available_category", AsyncMock(return_value=category))
    monkeypatch.setattr(utils, "update_channel_index", AsyncMock())

    result = await utils.create_personal_channel(guild, member, "日報_A27")
    assert result is channel
    welcome_embed = channel.send.call_args.kwargs["embed"]
    text = _embed_text(welcome_embed)
    assert "/rename" in text
    assert "/help" in text
    assert "/stage-help" in text
    assert "/privacy" in text
    for term in FORBIDDEN_ONBOARDING_TERMS:
        assert term not in text
