from __future__ import annotations

from bot.game.combat import calculate_attack_damage, calculate_defense_pct, resolve_attack
from bot.game.state import PlayerState
from bot.models.heroes import get_hero
from bot.models.roles import RoleId


def test_damage_role_hero_scales_percentage_with_level():
    hero = get_hero("great_xon")
    assert hero is not None

    don_no_hero = PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON)
    dmg0, pct0 = calculate_attack_damage(don_no_hero)
    assert dmg0 == 100
    assert pct0 == 0

    don_lv1 = PlayerState(user_id=2, full_name="Don1", role_id=RoleId.DON, hero=hero, hero_level=1)
    dmg1, pct1 = calculate_attack_damage(don_lv1)
    assert pct1 == 45
    assert dmg1 == 145

    don_lv5 = PlayerState(user_id=3, full_name="Don5", role_id=RoleId.DON, hero=hero, hero_level=5)
    dmg5, pct5 = calculate_attack_damage(don_lv5)
    assert pct5 == 89
    assert dmg5 == 189

    don_lv10 = PlayerState(user_id=4, full_name="Don10", role_id=RoleId.DON, hero=hero, hero_level=10)
    dmg10, pct10 = calculate_attack_damage(don_lv10)
    assert pct10 == 144
    assert dmg10 == 244
    assert dmg0 < dmg1 < dmg5 < dmg10


def test_peaceful_role_cannot_deal_damage_but_defends_with_hero():
    hero = get_hero("great_xon")
    assert hero is not None

    civ = PlayerState(
        user_id=10,
        full_name="Tinch",
        role_id=RoleId.CIVILIAN,
        hero=hero,
        hero_level=5,
        hero_shield_active=True,
    )
    dmg, bonus = calculate_attack_damage(civ)
    assert dmg == 0
    assert bonus == 0

    def_pct, used_hero = calculate_defense_pct(civ)
    assert used_hero is True
    assert def_pct == hero.defense_pct(5, active=True)
    assert def_pct == 65  # 45 + 4*5 = 65%

    # Passive defense (did not press shield button) gives half
    civ.hero_shield_active = False
    passive_pct, used_hero_p = calculate_defense_pct(civ)
    assert used_hero_p is True
    assert passive_pct == 32


def test_damage_role_does_not_get_hero_defense():
    hero = get_hero("great_xon")
    assert hero is not None
    maniac = PlayerState(
        user_id=11,
        full_name="Manyak",
        role_id=RoleId.MANIAC,
        hero=hero,
        hero_level=10,
        hero_shield_active=True,
    )
    def_pct, used = calculate_defense_pct(maniac)
    assert def_pct == 0
    assert used is False


def test_civilian_with_hero_shield_survives_basic_don_attack():
    don = PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON)
    civ = PlayerState(
        user_id=2,
        full_name="Ali",
        role_id=RoleId.CIVILIAN,
        hero=get_hero("great_xon"),
        hero_level=1,  # 45% defense
        hero_shield_active=True,
    )
    outcome = resolve_attack(don, civ)
    assert outcome.killed is False
    assert outcome.used_hero_defense is True
    assert outcome.defense_pct == 45
    assert outcome.effective_damage == 55
    assert civ.hp == 45
    assert civ.alive is True
    assert civ.damage_blocked == 45


def test_high_level_hero_breaks_through_low_level_hero_defense():
    don = PlayerState(
        user_id=1,
        full_name="Don",
        role_id=RoleId.DON,
        hero=get_hero("great_xon"),
        hero_level=10,  # +144% -> 244 raw damage
    )
    civ = PlayerState(
        user_id=2,
        full_name="Vali",
        role_id=RoleId.CIVILIAN,
        hero=get_hero("great_xon"),
        hero_level=1,  # 45% defense -> 244 * 0.55 = 134 dmg
        hero_shield_active=True,
    )
    outcome = resolve_attack(don, civ)
    assert outcome.raw_damage == 244
    assert outcome.effective_damage == 134
    assert outcome.killed is True
    assert civ.alive is False
    assert civ.hp == 0
    assert don.kills == 1


def test_doctor_heal_and_shop_items_work():
    don = PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON)
    civ = PlayerState(user_id=2, full_name="Saved", role_id=RoleId.CIVILIAN, hp=50)

    # Doctor heal saves and restores HP
    out_doc = resolve_attack(don, civ, is_healed_by_doctor=True)
    assert out_doc.saved_by_doctor is True
    assert out_doc.killed is False
    assert civ.hp == 100

    # Shield item saves lethal attack
    civ_shield = PlayerState(
        user_id=3,
        full_name="Shielded",
        role_id=RoleId.CIVILIAN,
        items={"shield": 1},
    )
    out_sh = resolve_attack(don, civ_shield)
    assert out_sh.saved_by_shield_item is True
    assert out_sh.killed is False
    assert civ_shield.alive is True
    assert civ_shield.items["shield"] == 0

    # Medkit auto-heals wounded hero-defender survivor
    civ_med = PlayerState(
        user_id=4,
        full_name="Medkit",
        role_id=RoleId.CIVILIAN,
        hero=get_hero("great_xon"),
        hero_level=1,  # 45% defense -> 55 dmg -> 45 HP -> +40 = 85 HP
        hero_shield_active=True,
        items={"medkit": 1},
    )
    out_med = resolve_attack(don, civ_med)
    assert out_med.killed is False
    assert out_med.used_medkit is True
    assert civ_med.hp == 85
    assert civ_med.items["medkit"] == 0
