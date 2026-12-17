from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, List, Optional, Set

from bot.models.heroes import Hero
from bot.models.roles import Faction, Role, RoleId, get_role


class GamePhase(str, Enum):
    LOBBY = "lobby"
    NIGHT = "night"
    DAY = "day"
    VOTING = "voting"
    LYNCH = "lynch"
    FINISHED = "finished"


@dataclass
class PlayerState:
    user_id: int
    full_name: str
    username: Optional[str] = None
    role_id: RoleId = RoleId.CIVILIAN
    hp: int = 100
    max_hp: int = 100
    alive: bool = True

    # Equipped hero snapshot for this game
    hero: Optional[Hero] = None
    hero_level: int = 0
    is_vip: bool = False
    vip_badge: str = "👑"
    last_words: str = ""

    # Per-game inventory snapshot (item_id -> count)
    items: Dict[str, int] = field(default_factory=dict)
    super_shield_charges: int = 0

    # Role-specific & per-night state
    ammo: int = 0
    hero_shield_active: bool = False  # Activated by peaceful/non-damage hero owners at night
    blocked_this_night: bool = False
    cursed_this_night: bool = False   # Cursed by Wizard: hero defense disabled tonight
    afk_strikes: int = 0
    angel_revive_used: bool = False   # Farishta: once per game resurrection
    judge_veto_used: bool = False     # Sudya: once per game lynch veto
    last_night_target: Optional[int] = None  # No-repeat target tracking

    # Special game modes & Dublyor state
    is_zombie: bool = False            # Zombie mode: infected player
    partner_id: Optional[int] = None   # Para mode: linked partner user_id
    team: Optional[str] = None         # Clan mode: "red" | "blue"
    stolen_role_id: Optional[RoleId] = None  # Dublyor: stolen role active for 1 night

    # Game performance stats
    kills: int = 0
    damage_dealt: int = 0
    damage_blocked: int = 0
    used_items: List[str] = field(default_factory=list)

    @property
    def role(self) -> Role:
        return get_role(self.role_id)

    @property
    def effective_role_id(self) -> RoleId:
        if self.role_id == RoleId.DUBLYOR and self.stolen_role_id is not None:
            return self.stolen_role_id
        return self.role_id

    @property
    def mention_html(self) -> str:
        safe = (
            self.full_name.replace("&", "&amp;")
            .replace("<", "&lt;")
            .replace(">", "&gt;")
        )
        prefix = f"{self.vip_badge} " if self.is_vip and self.vip_badge else ""
        return f'{prefix}<a href="tg://user?id={self.user_id}">{safe}</a>'

    @property
    def hero_badge(self) -> str:
        if self.hero is None:
            return ""
        return f" [{self.hero.emoji} Lv.{self.hero_level}]"

    def has_item(self, item_id: str) -> bool:
        return self.items.get(item_id, 0) > 0

    def use_item_local(self, item_id: str) -> bool:
        if self.items.get(item_id, 0) > 0:
            self.items[item_id] -= 1
            self.used_items.append(item_id)
            return True
        return False


@dataclass
class NightActions:
    mafia_votes: Dict[int, int] = field(default_factory=dict)  # mafia_uid -> target_uid
    maniac_target: Optional[int] = None
    sniper_target: Optional[int] = None
    doctor_target: Optional[int] = None
    commissar_target: Optional[int] = None
    commissar_mode: Optional[str] = None  # "check" | "shoot"
    lover_target: Optional[int] = None
    lawyer_target: Optional[int] = None
    bodyguard_target: Optional[int] = None
    wizard_target: Optional[int] = None
    dublyor_target: Optional[int] = None
    watcher_target: Optional[int] = None
    angel_target: Optional[int] = None
    journalist_first: Optional[int] = None
    journalist_second: Optional[int] = None
    zombie_votes: Dict[int, int] = field(default_factory=dict)  # zombie_uid -> target_uid
    primary_targets: Dict[int, int] = field(default_factory=dict)  # attacker_uid -> 1st target_uid
    hero_strikes: Dict[int, int] = field(default_factory=dict)     # attacker_uid -> 2nd hero target_uid
    hero_prompted: Set[int] = field(default_factory=set)
    acted_users: Set[int] = field(default_factory=set)

    def clear(self) -> None:
        self.mafia_votes.clear()
        self.maniac_target = None
        self.sniper_target = None
        self.doctor_target = None
        self.commissar_target = None
        self.commissar_mode = None
        self.lover_target = None
        self.lawyer_target = None
        self.bodyguard_target = None
        self.wizard_target = None
        self.dublyor_target = None
        self.watcher_target = None
        self.angel_target = None
        self.journalist_first = None
        self.journalist_second = None
        self.zombie_votes.clear()
        self.primary_targets.clear()
        self.hero_strikes.clear()
        self.hero_prompted.clear()
        self.acted_users.clear()


@dataclass
class GameState:
    chat_id: int
    creator_id: int
    phase: GamePhase = GamePhase.LOBBY
    day_number: int = 0
    players: Dict[int, PlayerState] = field(default_factory=dict)
    night: NightActions = field(default_factory=NightActions)

    # Day voting & special win flags
    day_votes: Dict[int, int] = field(default_factory=dict)      # voter_uid -> target_uid
    lynch_candidate_id: Optional[int] = None
    lynch_votes: Dict[int, bool] = field(default_factory=dict)   # voter_uid -> True(hang)/False(spare)
    lynch_message_id: Optional[int] = None
    judge_vetoed_today: bool = False
    suicide_winner_id: Optional[int] = None
    last_will_deadlines: Dict[int, float] = field(default_factory=dict)  # dead_uid -> monotonic expiry

    # Group settings snapshot for this game
    mode: str = "classic"
    night_silence: bool = True
    dead_silence: bool = True
    spectator_silence: bool = True
    min_players: int = 4
    disabled_roles: Set[RoleId] = field(default_factory=set)
    lobby_time: int = 0
    night_time: int = 0
    day_time: int = 0
    vote_time: int = 0
    allow_items: bool = True
    allow_heroes: bool = True
    random_events: bool = False
    current_night_event: Optional[str] = None
    double_event: bool = False

    # Lobby & async coordination
    chat_username: Optional[str] = None
    lobby_message_id: Optional[int] = None
    last_group_message_id: Optional[int] = None
    lobby_extra_seconds: int = 0
    started_at: Optional[float] = None
    phase_seq: int = 0
    start_now_event: asyncio.Event = field(default_factory=asyncio.Event)
    phase_done_event: asyncio.Event = field(default_factory=asyncio.Event)
    task: Optional[asyncio.Task] = None

    def group_url(self) -> Optional[str]:
        """Build a deep link back to the group chat (public @username or private supergroup /c/ link)."""
        msg_id = self.last_group_message_id or self.lobby_message_id
        if self.chat_username:
            clean = self.chat_username.lstrip("@")
            return f"https://t.me/{clean}/{msg_id}" if msg_id else f"https://t.me/{clean}"
        cid_str = str(self.chat_id)
        if cid_str.startswith("-100") and len(cid_str) > 4 and msg_id:
            return f"https://t.me/c/{cid_str[4:]}/{msg_id}"
        return None

    def begin_phase(self, phase: GamePhase) -> asyncio.Event:
        """Atomically switch phase and create a brand-new Event for it."""
        self.phase = phase
        self.phase_seq += 1
        self.phase_done_event = asyncio.Event()
        return self.phase_done_event

    def alive_players(self) -> List[PlayerState]:
        return [p for p in self.players.values() if p.alive]

    def alive_by_role(self, role_id: RoleId) -> List[PlayerState]:
        return [
            p for p in self.players.values()
            if p.alive and p.effective_role_id == role_id and not (self.mode == "zombie" and p.is_zombie)
        ]

    def alive_by_faction(self, faction: Faction) -> List[PlayerState]:
        return [p for p in self.players.values() if p.alive and p.role.faction == faction]

    def expected_night_actors(self) -> Set[int]:
        """Set of alive players who have an actionable night choice (role action or hero shield)."""
        actors: Set[int] = set()
        for p in self.alive_players():
            if self.mode == "zombie" and p.is_zombie:
                actors.add(p.user_id)
                continue
            eff = p.effective_role_id
            if eff in (
                RoleId.DON,
                RoleId.MAFIA,
                RoleId.MANIAC,
                RoleId.DOCTOR,
                RoleId.COMMISSAR,
                RoleId.LOVER,
                RoleId.LAWYER,
                RoleId.BODYGUARD,
                RoleId.WIZARD,
                RoleId.JOURNALIST,
                RoleId.DUBLYOR,
                RoleId.WATCHER,
            ):
                actors.add(p.user_id)
            elif eff == RoleId.ANGEL and not p.angel_revive_used and any(not pl.alive for pl in self.players.values()):
                actors.add(p.user_id)
            elif eff == RoleId.SNIPER and (p.ammo > 0 or p.stolen_role_id == RoleId.SNIPER):
                actors.add(p.user_id)
            elif not p.role.can_deal_damage and p.hero is not None:
                # Peaceful/civilian player with Hero can activate hero shield
                actors.add(p.user_id)
        return actors

    def check_winner(self) -> Optional[str]:
        """Return winning side code or None."""
        alive = self.alive_players()
        if not alive:
            return "draw"

        # -------- ZOMBIE MODE --------
        if self.mode == "zombie":
            alive_zombies = [p for p in alive if p.is_zombie]
            alive_humans = [p for p in alive if not p.is_zombie]
            if not alive_zombies:
                return "humans"
            if not alive_humans:
                return "zombies"
            return None

        # -------- PARA MODE (Couples Battle) --------
        if self.mode == "para":
            units = set()
            for p in alive:
                if p.partner_id is not None and p.partner_id in self.players and self.players[p.partner_id].alive:
                    units.add((min(p.user_id, p.partner_id), max(p.user_id, p.partner_id)))
                else:
                    units.add((p.user_id,))
            if len(units) <= 1:
                return "pair"
            return None

        # -------- CLAN MODE (Red vs Blue) --------
        if self.mode == "clan":
            alive_red = [p for p in alive if p.team == "red"]
            alive_blue = [p for p in alive if p.team == "blue"]
            if not alive_red and not alive_blue:
                return "draw"
            if not alive_blue:
                return "clan_red"
            if not alive_red:
                return "clan_blue"
            return None

        # -------- CLASSIC / FAST MODES --------
        if self.suicide_winner_id is not None:
            return "suicide"

        mafia_alive = [p for p in alive if p.role.faction == Faction.MAFIA]
        maniac_alive = [p for p in alive if p.role_id == RoleId.MANIAC]
        peaceful_alive = [p for p in alive if p.role.faction == Faction.PEACEFUL]

        # All threats eliminated -> Peaceful wins
        if not mafia_alive and not maniac_alive:
            return "peaceful"

        # Maniac wins if only Maniac remains (or Maniac vs 1 non-mafia player)
        if maniac_alive and not mafia_alive and len(peaceful_alive) <= 1:
            return "maniac"

        # Mafia wins when Mafia count >= all others and Maniac is dead
        if mafia_alive and not maniac_alive and len(mafia_alive) >= len(peaceful_alive):
            return "mafia"

        return None
