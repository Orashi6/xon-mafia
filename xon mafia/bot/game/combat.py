from __future__ import annotations

from dataclasses import dataclass
from typing import Optional, Tuple

from bot.game.state import PlayerState
from bot.models.roles import get_role


DOCTOR_HEAL_AMOUNT = 75
MEDKIT_HEAL_AMOUNT = 40
SHIELD_ITEM_SURVIVE_HP = 25


@dataclass
class CombatOutcome:
    attacker_id: int
    defender_id: int
    raw_damage: int
    hero_damage_bonus_pct: int
    defense_pct: int
    effective_damage: int
    damage_blocked: int
    defender_hp_before: int
    defender_hp_after: int
    killed: bool
    saved_by_doctor: bool = False
    saved_by_shield_item: bool = False
    consumed_super_shield: bool = False
    used_hero_defense: bool = False
    hero_defense_active: bool = False
    used_medkit: bool = False
    hero_involved: bool = False
    attacker_hero_name: Optional[str] = None
    attacker_hero_level: int = 0
    defender_hero_name: Optional[str] = None
    defender_hero_level: int = 0


def calculate_attack_damage(attacker: PlayerState) -> Tuple[int, int]:
    """Calculate attack damage and hero bonus percentage for an attacker.

    Rules:
    - Only roles with `can_deal_damage=True` can deal damage.
    - If the attacker owns an equipped Hero, their damage is amplified by the Hero's
      level-based percentage: `round(base_damage * (1 + bonus_pct / 100))`.
    """
    eff_role = get_role(attacker.effective_role_id)
    if not eff_role.can_deal_damage:
        return 0, 0

    base = eff_role.base_damage
    if attacker.hero is not None and attacker.hero_level > 0:
        bonus_pct = attacker.hero.damage_bonus_pct(attacker.hero_level)
        if attacker.is_vip:
            bonus_pct += 5
        final_dmg = int(round(base * (1.0 + bonus_pct / 100.0)))
        return final_dmg, bonus_pct

    return base, 0


def calculate_defense_pct(defender: PlayerState) -> Tuple[int, bool]:
    """Calculate hero defense percentage for a defender.

    Rules:
    - Only peaceful / non-damage roles (`can_deal_damage=False`) use their Hero for defense.
    - Higher hero level gives a higher defense percentage.
    - Actively pressing the Hero Shield button at night grants full defense %;
      otherwise passive defense grants half %.
    """
    if defender.role.can_deal_damage or defender.cursed_this_night:
        return 0, False

    if defender.hero is not None and defender.hero_level > 0:
        pct = defender.hero.defense_pct(
            defender.hero_level,
            active=defender.hero_shield_active,
        )
        if defender.is_vip:
            pct = min(85, pct + 5)
        return pct, True

    return 0, False


def resolve_attack(
    attacker: PlayerState,
    defender: PlayerState,
    *,
    is_healed_by_doctor: bool = False,
) -> CombatOutcome:
    """Resolve a single attack from `attacker` onto `defender`, mutating HP/stats."""
    hp_before = defender.hp
    raw_damage, bonus_pct = calculate_attack_damage(attacker)

    attacker_hero_name = attacker.hero.label if attacker.hero else None
    defender_hero_name = defender.hero.label if defender.hero else None

    if raw_damage <= 0:
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=0,
            hero_damage_bonus_pct=0,
            defense_pct=0,
            effective_damage=0,
            damage_blocked=0,
            defender_hp_before=hp_before,
            defender_hp_after=defender.hp,
            killed=False,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    # Doctor protection saves from the attack completely & heals
    if is_healed_by_doctor:
        defender.hp = min(defender.max_hp, defender.hp + DOCTOR_HEAL_AMOUNT)
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=raw_damage,
            hero_damage_bonus_pct=bonus_pct,
            defense_pct=100,
            effective_damage=0,
            damage_blocked=raw_damage,
            defender_hp_before=hp_before,
            defender_hp_after=defender.hp,
            killed=False,
            saved_by_doctor=True,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    # Hero defense (only for peaceful / non-damage characters)
    defense_pct, used_hero_def = calculate_defense_pct(defender)
    hero_involved = (bonus_pct > 0) or used_hero_def

    if not hero_involved:
        # Classic non-hero attack: lethal without HP display unless saved by Doctor or Shield item
        effective_damage = max(raw_damage, defender.hp)
        damage_blocked = 0
    else:
        effective_damage = int(round(raw_damage * (1.0 - defense_pct / 100.0)))
        damage_blocked = max(0, raw_damage - effective_damage)

    attacker.damage_dealt += effective_damage
    defender.damage_blocked += damage_blocked

    new_hp = defender.hp - effective_damage
    saved_by_shield = False
    saved_by_super_shield = False
    used_medkit = False
    killed = False

    if new_hp <= 0:
        if defender.super_shield_charges > 0:
            defender.super_shield_charges -= 1
            defender.hp = max(SHIELD_ITEM_SURVIVE_HP, min(defender.max_hp, hp_before))
            saved_by_shield = True
            killed = False
        elif defender.has_item("super_shield"):
            defender.use_item_local("super_shield")
            defender.super_shield_charges = 1  # 1st charge blocks now, 1 charge remains
            defender.hp = max(SHIELD_ITEM_SURVIVE_HP, min(defender.max_hp, hp_before))
            saved_by_shield = True
            saved_by_super_shield = True
            killed = False
        elif defender.has_item("shield"):
            defender.use_item_local("shield")
            defender.hp = max(SHIELD_ITEM_SURVIVE_HP, min(defender.max_hp, hp_before))
            saved_by_shield = True
            killed = False
        else:
            defender.hp = 0
            defender.alive = False
            killed = True
            attacker.kills += 1
    else:
        defender.hp = new_hp
        # Auto-use Medkit if wounded and survived
        if defender.hp < defender.max_hp and defender.has_item("medkit"):
            defender.use_item_local("medkit")
            defender.hp = min(defender.max_hp, defender.hp + MEDKIT_HEAL_AMOUNT)
            used_medkit = True

    return CombatOutcome(
        attacker_id=attacker.user_id,
        defender_id=defender.user_id,
        raw_damage=raw_damage,
        hero_damage_bonus_pct=bonus_pct,
        defense_pct=defense_pct,
        effective_damage=effective_damage,
        damage_blocked=damage_blocked,
        defender_hp_before=hp_before,
        defender_hp_after=defender.hp,
        killed=killed,
        saved_by_doctor=False,
        saved_by_shield_item=saved_by_shield,
        consumed_super_shield=saved_by_super_shield,
        used_hero_defense=used_hero_def,
        hero_defense_active=defender.hero_shield_active,
        used_medkit=used_medkit,
        hero_involved=hero_involved,
        attacker_hero_name=attacker_hero_name,
        attacker_hero_level=attacker.hero_level,
        defender_hero_name=defender_hero_name,
        defender_hero_level=defender.hero_level,
    )
