import json
import random
import re
from pathlib import Path
from typing import Any

from .storage import HangoutStore


THIS_OR_THAT = (
    "Ranked grind or classic chill?",
    "Jungle carry or roam setup?",
    "Solo queue or full squad?",
    "Lord fight or split push?",
    "Early-game pressure or late-game scaling?",
)


class GameService:
    def __init__(self, store: HangoutStore, heroes_file: Path):
        self.store = store
        data = json.loads(heroes_file.read_text(encoding="utf-8"))
        if not isinstance(data, list) or not data:
            raise ValueError(f"Hero data must be a non-empty JSON list: {heroes_file}")
        self.heroes = [self._validate_hero(entry) for entry in data]

    @staticmethod
    def _validate_hero(entry: Any) -> dict[str, Any]:
        if not isinstance(entry, dict):
            raise ValueError("Each heroes.json item must be an object.")
        name = entry.get("name")
        roles = entry.get("roles")
        lanes = entry.get("lanes")
        if (
            not isinstance(name, str)
            or not name.strip()
            or not isinstance(roles, list)
            or not roles
            or not all(isinstance(role, str) and role.strip() for role in roles)
            or not isinstance(lanes, list)
            or not lanes
            or not all(isinstance(lane, str) and lane.strip() for lane in lanes)
        ):
            raise ValueError("Each hero requires a name and non-empty roles and lanes in heroes.json.")
        return {"name": name.strip(), "roles": roles, "lanes": lanes}

    def hero_roulette(self) -> str:
        hero = random.choice(self.heroes)
        return f"{hero['name']} - role: {', '.join(hero['roles'])}; lane: {', '.join(hero['lanes'])}."

    def start_guess(self) -> str:
        active = self.store.get_json_state("active_guess", None)
        if active:
            return f"Guess already active: {active['role']} / {active['lane']}. Type the hero name."
        hero = random.choice(self.heroes)
        self.store.set_json_state(
            "active_guess",
            {"answer": hero["name"], "role": ", ".join(hero["roles"]), "lane": ", ".join(hero["lanes"])},
        )
        return f"Guess the hero! Role: {', '.join(hero['roles'])}. Lane: {', '.join(hero['lanes'])}."

    def check_guess(self, text: str) -> str | None:
        active = self.store.get_json_state("active_guess", None)
        if not active or self._normalize(text) != self._normalize(active["answer"]):
            return None
        self.store.set_json_state("active_guess", None)
        return f"Correct, {active['answer']}! GG."

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", value.strip().casefold())
