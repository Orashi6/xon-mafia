from __future__ import annotations

import random
from dataclasses import dataclass
from typing import Optional, Tuple

from bot.game.state import PlayerState
from bot.models.roles import get_role


@dataclass
class CombatOutcome:
    attacker_id: int
    defender_id: int
    raw_damage: int
    hero_damage_bonus_pct: int
    defense_pct: int
    effective_damage: int
    damage_blocked: int
    killed: bool
    saved_by_doctor: bool = False
    saved_by_shield_item: bool = False
    consumed_super_shield: bool = False
    saved_by_hero_defense: bool = False
    used_hero_defense: bool = False
    hero_defense_active: bool = False
    used_medkit: bool = False
    hero_involved: bool = False
    is_hero_strike: bool = False
    attacker_hero_name: Optional[str] = None
    attacker_hero_level: int = 0
    defender_hero_name: Optional[str] = None
    defender_hero_level: int = 0


def calculate_attack_damage(attacker: PlayerState) -> Tuple[int, int]:
    """Return primary role lethality (100 if role can kill, else 0)."""
    eff_role = get_role(attacker.effective_role_id)
    if not eff_role.can_deal_damage:
        return 0, 0
    return eff_role.base_damage, 0


def calculate_hero_strike_damage(attacker: PlayerState) -> Tuple[int, int]:
    """Return secondary Hero-only percentage power on a 2nd target.

    Rules:
    - Only damage-dealing roles with an equipped Hero can launch a secondary Hero strike.
    - Deals ONLY the Hero's level-based percentage (Lv.1 = 20% -> Lv.10 = 92%; VIP +5%, cap 100%).
    """
    eff_role = get_role(attacker.effective_role_id)
    if not eff_role.can_deal_damage:
        return 0, 0
    if attacker.hero is None or attacker.hero_level <= 0:
        return 0, 0

    pct = attacker.hero.damage_bonus_pct(attacker.hero_level)
    if attacker.is_vip:
        pct = min(100, pct + 5)
    return pct, pct


def calculate_defense_pct(defender: PlayerState) -> Tuple[int, bool]:
    """Calculate hero block percentage for peaceful / non-damage roles."""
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


def _apply_lethal_hit(
    attacker: PlayerState,
    defender: PlayerState,
    *,
    medkit_roll: Optional[float] = None,
) -> Tuple[bool, bool, bool, bool]:
    """Try to kill `defender`, checking Super Shield, Shield, and Medkit.

    Returns (killed, saved_by_shield, consumed_super_shield, used_medkit).
    """
    if defender.super_shield_charges > 0:
        defender.super_shield_charges -= 1
        return False, True, False, False
    if defender.has_item("super_shield"):
        defender.use_item_local("super_shield")
        defender.super_shield_charges = 1
        return False, True, True, False
    if defender.has_item("shield"):
        defender.use_item_local("shield")
        return False, True, False, False
    if defender.has_item("medkit"):
        roll = random.random() if medkit_roll is None else medkit_roll
        defender.use_item_local("medkit")
        if roll < 0.5:
            return False, False, False, True

    defender.alive = False
    defender.hp = 0
    attacker.kills += 1
    return True, False, False, False


def resolve_attack(
    attacker: PlayerState,
    defender: PlayerState,
    *,
    is_healed_by_doctor: bool = False,
    rng_roll: Optional[float] = None,
    event_bonus_pct: int = 0,
) -> CombatOutcome:
    """Resolve a primary character attack (1-shot instant kill unless saved by Doctor, Shield, or Hero Protection)."""
    raw_damage, _ = calculate_attack_damage(attacker)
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
            killed=False,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    # 1. Doctor protection always saves completely
    if is_healed_by_doctor:
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=raw_damage,
            hero_damage_bonus_pct=0,
            defense_pct=100,
            effective_damage=0,
            damage_blocked=raw_damage,
            killed=False,
            saved_by_doctor=True,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    # 2. Peaceful Hero Protection (% chance to completely block the lethal attack)
    defense_pct, used_hero_def = calculate_defense_pct(defender)
    if used_hero_def and event_bonus_pct > 0:
        defense_pct = min(92, defense_pct + event_bonus_pct)
    if used_hero_def and defense_pct > 0:
        roll = random.random() if rng_roll is None else rng_roll
        if roll < (defense_pct / 100.0):
            defender.damage_blocked += raw_damage
            return CombatOutcome(
                attacker_id=attacker.user_id,
                defender_id=defender.user_id,
                raw_damage=raw_damage,
                hero_damage_bonus_pct=0,
                defense_pct=defense_pct,
                effective_damage=0,
                damage_blocked=raw_damage,
                killed=False,
                saved_by_hero_defense=True,
                used_hero_defense=True,
                hero_defense_active=defender.hero_shield_active,
                hero_involved=True,
                attacker_hero_name=attacker_hero_name,
                attacker_hero_level=attacker.hero_level,
                defender_hero_name=defender_hero_name,
                defender_hero_level=defender.hero_level,
            )

    # 3. Otherwise: 1-shot lethal hit (only Shield / Super Shield / Medkit can save)
    killed, saved_by_shield, consumed_super, used_medkit = _apply_lethal_hit(
        attacker,
        defender,
        medkit_roll=rng_roll,
    )
    eff_dmg = raw_damage if killed else 0
    if eff_dmg > 0:
        attacker.damage_dealt += eff_dmg

    return CombatOutcome(
        attacker_id=attacker.user_id,
        defender_id=defender.user_id,
        raw_damage=raw_damage,
        hero_damage_bonus_pct=0,
        defense_pct=defense_pct,
        effective_damage=eff_dmg,
        damage_blocked=0 if killed else raw_damage,
        killed=killed,
        saved_by_doctor=False,
        saved_by_shield_item=saved_by_shield,
        consumed_super_shield=consumed_super,
        saved_by_hero_defense=False,
        used_hero_defense=used_hero_def,
        hero_defense_active=defender.hero_shield_active,
        used_medkit=used_medkit,
        hero_involved=used_hero_def,
        is_hero_strike=False,
        attacker_hero_name=attacker_hero_name,
        attacker_hero_level=attacker.hero_level,
        defender_hero_name=defender_hero_name,
        defender_hero_level=defender.hero_level,
    )


def resolve_hero_strike(
    attacker: PlayerState,
    defender: PlayerState,
    *,
    is_healed_by_doctor: bool = False,
    rng_roll: Optional[float] = None,
    event_bonus_pct: int = 0,
) -> CombatOutcome:
    """Resolve a secondary Hero-only percentage strike on a 2nd target (no HP bar).

    The Hero strikes with `hero_pct%` lethal chance (reduced by defender's Hero defense if peaceful).
    """
    _, hero_pct = calculate_hero_strike_damage(attacker)
    if hero_pct > 0 and event_bonus_pct > 0:
        hero_pct = min(100, hero_pct + event_bonus_pct)
    attacker_hero_name = attacker.hero.label if attacker.hero else None
    defender_hero_name = defender.hero.label if defender.hero else None

    if hero_pct <= 0:
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=0,
            hero_damage_bonus_pct=0,
            defense_pct=0,
            effective_damage=0,
            damage_blocked=0,
            killed=False,
            hero_involved=True,
            is_hero_strike=True,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    if is_healed_by_doctor:
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=hero_pct,
            hero_damage_bonus_pct=hero_pct,
            defense_pct=100,
            effective_damage=0,
            damage_blocked=hero_pct,
            killed=False,
            saved_by_doctor=True,
            hero_involved=True,
            is_hero_strike=True,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    defense_pct, used_hero_def = calculate_defense_pct(defender)
    if used_hero_def and event_bonus_pct > 0:
        defense_pct = min(92, defense_pct + event_bonus_pct)
    net_pct = int(round(hero_pct * (1.0 - defense_pct / 100.0)))
    roll = random.random() if rng_roll is None else rng_roll

    if roll >= (net_pct / 100.0):
        # Hero strike did not pierce / was deflected -> target survives completely
        if used_hero_def:
            defender.damage_blocked += hero_pct
        return CombatOutcome(
            attacker_id=attacker.user_id,
            defender_id=defender.user_id,
            raw_damage=hero_pct,
            hero_damage_bonus_pct=hero_pct,
            defense_pct=defense_pct,
            effective_damage=0,
            damage_blocked=hero_pct,
            killed=False,
            saved_by_hero_defense=used_hero_def,
            used_hero_defense=used_hero_def,
            hero_defense_active=defender.hero_shield_active,
            hero_involved=True,
            is_hero_strike=True,
            attacker_hero_name=attacker_hero_name,
            attacker_hero_level=attacker.hero_level,
            defender_hero_name=defender_hero_name,
            defender_hero_level=defender.hero_level,
        )

    killed, saved_by_shield, consumed_super, used_medkit = _apply_lethal_hit(
        attacker,
        defender,
        medkit_roll=rng_roll,
    )
    eff_dmg = net_pct if killed else 0
    if eff_dmg > 0:
        attacker.damage_dealt += eff_dmg

    return CombatOutcome(
        attacker_id=attacker.user_id,
        defender_id=defender.user_id,
        raw_damage=hero_pct,
        hero_damage_bonus_pct=hero_pct,
        defense_pct=defense_pct,
        effective_damage=eff_dmg,
        damage_blocked=0 if killed else hero_pct,
        killed=killed,
        saved_by_doctor=False,
        saved_by_shield_item=saved_by_shield,
        consumed_super_shield=consumed_super,
        saved_by_hero_defense=False,
        used_hero_defense=used_hero_def,
        hero_defense_active=defender.hero_shield_active,
        used_medkit=used_medkit,
        hero_involved=True,
        is_hero_strike=True,
        attacker_hero_name=attacker_hero_name,
        attacker_hero_level=attacker.hero_level,
        defender_hero_name=defender_hero_name,
        defender_hero_level=defender.hero_level,
    )
