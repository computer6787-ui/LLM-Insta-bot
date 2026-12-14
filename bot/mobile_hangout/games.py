import asyncio
import json
import random
import re
from pathlib import Path
from typing import Any, TypeGuard, TypedDict

import aiofiles

from .storage import HangoutStore


THIS_OR_THAT = (
    "Ranked grind or classic chill?",
    "Jungle carry or roam setup?",
    "Solo queue or full squad?",
    "Lord fight or split push?",
    "Early-game pressure or late-game scaling?",
)


class _ActiveGuess(TypedDict):
    answer: str
    role: str
    lane: str


def _is_active_guess(value: object) -> TypeGuard[_ActiveGuess]:
    return isinstance(value, dict) and all(
        isinstance(value.get(key), str)
        for key in ("answer", "role", "lane")
    )


class GameService:
    def __init__(self, store: HangoutStore, heroes_file: Path):
        self.store = store
        self.heroes_file = heroes_file
        self.heroes: list[dict[str, Any]] | None = None
        self._heroes_lock = asyncio.Lock()

    async def _load_heroes(self) -> list[dict[str, Any]]:
        if self.heroes is None:
            async with self._heroes_lock:
                if self.heroes is None:
                    async with aiofiles.open(self.heroes_file, "r", encoding="utf-8") as file:
                        data = json.loads(await file.read())
                    if not isinstance(data, list) or not data:
                        raise ValueError(f"Hero data must be a non-empty JSON list: {self.heroes_file}")
                    self.heroes = [self._validate_hero(entry) for entry in data]
        return self.heroes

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

    async def hero_roulette(self) -> str:
        hero = random.choice(await self._load_heroes())
        return f"{hero['name']} - role: {', '.join(hero['roles'])}; lane: {', '.join(hero['lanes'])}."

    async def start_guess(self) -> str:
        heroes = await self._load_heroes()
        active = await self.store.get_json_state("active_guess", None)
        if active is not None:
            if not _is_active_guess(active):
                raise ValueError("Stored hero guess has an invalid shape.")
            return f"Guess already active: {active['role']} / {active['lane']}. Type the hero name."
        hero = random.choice(heroes)
        await self.store.set_json_state(
            "active_guess",
            {"answer": hero["name"], "role": ", ".join(hero["roles"]), "lane": ", ".join(hero["lanes"])},
        )
        return f"Guess the hero! Role: {', '.join(hero['roles'])}. Lane: {', '.join(hero['lanes'])}."

    async def check_guess(self, text: str) -> str | None:
        active = await self.store.get_json_state("active_guess", None)
        if active is None:
            return None
        if not _is_active_guess(active):
            raise ValueError("Stored hero guess has an invalid shape.")
        if self._normalize(text) != self._normalize(active["answer"]):
            return None
        await self.store.set_json_state("active_guess", None)
        return f"Correct, {active['answer']}! GG."

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", value.strip().casefold())
