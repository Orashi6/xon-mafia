from __future__ import annotations

from bot.game.combat import (
    calculate_attack_damage,
    calculate_defense_pct,
    calculate_hero_strike_damage,
    resolve_attack,
    resolve_hero_strike,
)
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
    assert calculate_hero_strike_damage(don_no_hero) == (0, 0)

    # Primary attack stays 100 base kill; Hero strike on 2nd target scales 20% -> 92% by level
    don_lv1 = PlayerState(user_id=2, full_name="Don1", role_id=RoleId.DON, hero=hero, hero_level=1)
    assert calculate_attack_damage(don_lv1) == (100, 0)
    dmg1, pct1 = calculate_hero_strike_damage(don_lv1)
    assert pct1 == 20
    assert dmg1 == 20

    don_lv5 = PlayerState(user_id=3, full_name="Don5", role_id=RoleId.DON, hero=hero, hero_level=5)
    dmg5, pct5 = calculate_hero_strike_damage(don_lv5)
    assert pct5 == 52
    assert dmg5 == 52

    don_lv10 = PlayerState(user_id=4, full_name="Don10", role_id=RoleId.DON, hero=hero, hero_level=10)
    dmg10, pct10 = calculate_hero_strike_damage(don_lv10)
    assert pct10 == 92
    assert dmg10 == 92
    assert dmg1 < dmg5 < dmg10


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
        hero_level=1,  # 45% block chance
        hero_shield_active=True,
    )
    # Roll 0.20 < 0.45 -> Hero shield blocks lethal 1-shot attack completely!
    outcome = resolve_attack(don, civ, rng_roll=0.20)
    assert outcome.killed is False
    assert outcome.saved_by_hero_defense is True
    assert outcome.used_hero_defense is True
    assert outcome.defense_pct == 45
    assert civ.alive is True
    assert civ.damage_blocked == 100

    # Roll 0.90 >= 0.45 -> Hero shield fails -> 1-shot instant kill!
    outcome_kill = resolve_attack(don, civ, rng_roll=0.90)
    assert outcome_kill.killed is True
    assert civ.alive is False


def test_high_level_hero_breaks_through_low_level_hero_defense():
    don = PlayerState(
        user_id=1,
        full_name="Don",
        role_id=RoleId.DON,
        hero=get_hero("great_xon"),
        hero_level=10,  # 92% hero strike on 2nd target
    )
    civ = PlayerState(
        user_id=2,
        full_name="Vali",
        role_id=RoleId.CIVILIAN,
        hero=get_hero("great_xon"),
        hero_level=1,  # 45% defense -> net strike chance = round(92 * 0.55) = 51%
        hero_shield_active=True,
    )
    # Roll 0.30 < 0.51 -> Hero 2nd-target strike pierces defense and kills!
    outcome = resolve_hero_strike(don, civ, rng_roll=0.30)
    assert outcome.is_hero_strike is True
    assert outcome.raw_damage == 92
    assert outcome.effective_damage == 51
    assert outcome.killed is True
    assert civ.alive is False
    assert don.kills == 1


def test_doctor_heal_and_shop_items_work():
    don = PlayerState(user_id=1, full_name="Don", role_id=RoleId.DON)
    civ = PlayerState(user_id=2, full_name="Saved", role_id=RoleId.CIVILIAN)

    # Doctor heal saves completely from 1-shot kill
    out_doc = resolve_attack(don, civ, is_healed_by_doctor=True)
    assert out_doc.saved_by_doctor is True
    assert out_doc.killed is False
    assert civ.alive is True

    # Unprotected target dies in 1 shot!
    civ_bare = PlayerState(user_id=9, full_name="Bare", role_id=RoleId.CIVILIAN)
    out_bare = resolve_attack(don, civ_bare)
    assert out_bare.killed is True
    assert civ_bare.alive is False

    # Shield item saves from lethal attack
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

    # Medkit emergency 50% save on lethal attack (no HP bar)
    civ_med = PlayerState(
        user_id=4,
        full_name="Medkit",
        role_id=RoleId.CIVILIAN,
        items={"medkit": 1},
    )
    out_med = resolve_attack(don, civ_med, rng_roll=0.10)
    assert out_med.killed is False
    assert out_med.used_medkit is True
    assert civ_med.alive is True
    assert civ_med.items["medkit"] == 0
