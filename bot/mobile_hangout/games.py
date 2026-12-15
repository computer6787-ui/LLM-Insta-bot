import asyncio
import json
import random
import re
import time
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
TTT_WINS = (
    (0, 1, 2), (3, 4, 5), (6, 7, 8),
    (0, 3, 6), (1, 4, 7), (2, 5, 8),
    (0, 4, 8), (2, 4, 6),
)
GAME_TIMEOUT_SECONDS = 5 * 60
TTT_MARKS = {"X": "❌", "O": "⭕"}
TTT_BOT = "bot"


class _TicTacToePlayer(TypedDict):
    user_id: str | None
    username: str


class _ActiveTicTacToe(TypedDict):
    board: list[str]
    players: dict[str, _TicTacToePlayer]
    mode: str
    status: str
    turn: str
    updated_at: float


class _ActiveHangman(TypedDict):
    answer: str
    roles: list[str]
    lanes: list[str]
    used: list[str]
    lives: int
    updated_at: float


def _is_ttt_player(value: object) -> TypeGuard[_TicTacToePlayer]:
    return (
        isinstance(value, dict)
        and (value.get("user_id") is None or isinstance(value.get("user_id"), str))
        and isinstance(value.get("username"), str)
    )


def _is_active_ttt(value: object) -> TypeGuard[_ActiveTicTacToe]:
    if not isinstance(value, dict):
        return False
    board = value.get("board")
    players = value.get("players")
    updated_at = value.get("updated_at")
    return (
        isinstance(board, list)
        and len(board) == 9
        and all(isinstance(cell, str) and cell in ("", "X", "O") for cell in board)
        and isinstance(players, dict)
        and _is_ttt_player(players.get("X"))
        and _is_ttt_player(players.get("O"))
        and value.get("mode") in ("bot", "friend")
        and value.get("status") in ("waiting", "playing")
        and value.get("turn") in ("X", "O")
        and isinstance(updated_at, (int, float))
        and not isinstance(updated_at, bool)
    )


def _is_active_hangman(value: object) -> TypeGuard[_ActiveHangman]:
    if not isinstance(value, dict):
        return False
    roles = value.get("roles")
    lanes = value.get("lanes")
    used = value.get("used")
    lives = value.get("lives")
    updated_at = value.get("updated_at")
    return (
        isinstance(value.get("answer"), str)
        and bool(value.get("answer"))
        and isinstance(roles, list)
        and all(isinstance(role, str) for role in roles)
        and isinstance(lanes, list)
        and all(isinstance(lane, str) for lane in lanes)
        and isinstance(used, list)
        and all(isinstance(letter, str) and len(letter) == 1 for letter in used)
        and isinstance(lives, int)
        and not isinstance(lives, bool)
        and 0 <= lives <= 6
        and isinstance(updated_at, (int, float))
        and not isinstance(updated_at, bool)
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

    @staticmethod
    def _normalize(value: str) -> str:
        return re.sub(r"\s+", " ", value.strip().casefold())

    async def start_ttt(self, user_id: str, username: str, opponent: str = "") -> str:
        existing = await self._load_ttt()
        if existing is not None:
            return "A tic-tac-toe match is already active.\n" + self._render_ttt(existing)
        if await self._load_hangman() is not None:
            return "A Hero Hangman round is active. Finish it or use /quit first."

        challenge = opponent.strip().removeprefix("@")
        if challenge and not re.fullmatch(r"[a-z0-9._]+", challenge, re.IGNORECASE):
            return "Use /ttt @username to challenge a friend."
        if challenge and challenge.casefold() == username.casefold():
            return "You can't challenge yourself."
        mode = "friend" if challenge else "bot"
        active: _ActiveTicTacToe = {
            "board": [""] * 9,
            "players": {
                "X": {"user_id": user_id, "username": username},
                "O": {"user_id": None, "username": challenge or TTT_BOT},
            },
            "mode": mode,
            "status": "waiting" if challenge else "playing",
            "turn": "X",
            "updated_at": time.time(),
        }
        await self.store.set_json_state("active_ttt", active)
        if challenge:
            return (
                f"{self._render_ttt(active)}\n"
                f"@{challenge}, @{username} challenges you. Type /accept."
            )
        return self._render_ttt(active) + "\n" + self._ttt_turn(active)

    async def accept_ttt(self, user_id: str, username: str) -> str:
        active = await self._load_ttt()
        if active is None or active["status"] != "waiting":
            return "There isn't a tic-tac-toe challenge waiting to be accepted."
        if username.casefold() != active["players"]["O"]["username"].casefold():
            return "Only the challenged player can accept this match."
        active["players"]["O"]["user_id"] = user_id
        active["players"]["O"]["username"] = username
        active["status"] = "playing"
        active["updated_at"] = time.time()
        await self.store.set_json_state("active_ttt", active)
        return self._render_ttt(active) + "\n" + self._ttt_turn(active)

    async def move_ttt(self, user_id: str, square: int) -> str:
        active = await self._load_ttt()
        if active is None:
            return "No active tic-tac-toe match. Start one with /ttt."
        if active["status"] != "playing":
            return "The challenge is still waiting for /accept."
        if not 1 <= square <= 9:
            return "Choose a square from 1 to 9 with /move 1-9."
        mark = active["turn"]
        player = active["players"][mark]
        if active["mode"] == "bot" and mark == "O":
            return "Wait for your turn."
        if player["user_id"] != user_id:
            return "It's not your turn, or you aren't assigned to this match."
        if active["board"][square - 1]:
            return "That square is taken. Choose an empty square from 1 to 9."

        active["board"][square - 1] = mark
        result = self._ttt_result(active)
        if result is not None:
            await self.store.set_json_state("active_ttt", None)
            return self._render_ttt(active) + "\n" + result

        active["turn"] = "O" if mark == "X" else "X"
        if active["mode"] == "bot" and active["turn"] == "O":
            bot_square = self._bot_move(active["board"])
            active["board"][bot_square] = "O"
            result = self._ttt_result(active)
            if result is not None:
                await self.store.set_json_state("active_ttt", None)
                return self._render_ttt(active) + "\n" + result
            active["turn"] = "X"

        active["updated_at"] = time.time()
        await self.store.set_json_state("active_ttt", active)
        return self._render_ttt(active) + "\n" + self._ttt_turn(active)

    async def quit_ttt(self, user_id: str, username: str) -> str | None:
        active = await self._load_ttt()
        if active is None:
            return None
        players = active["players"]
        is_participant = any(
            player["user_id"] == user_id
            or (
                active["status"] == "waiting"
                and player["username"].casefold() == username.casefold()
            )
            for player in players.values()
        )
        if not is_participant:
            return "Only players assigned to this match can end it."
        await self.store.set_json_state("active_ttt", None)
        return "Tic-tac-toe match ended."

    async def start_hangman(self) -> str:
        existing = await self._load_hangman()
        if existing is not None:
            return self._render_hangman(existing)
        if await self._load_ttt() is not None:
            return "A tic-tac-toe match is active. Finish it or use /quit first."

        hero = random.choice(await self._load_heroes())
        active: _ActiveHangman = {
            "answer": hero["name"],
            "roles": hero["roles"],
            "lanes": hero["lanes"],
            "used": [],
            "lives": 6,
            "updated_at": time.time(),
        }
        await self.store.set_json_state("active_hangman", active)
        return self._render_hangman(active)

    async def guess_hangman(
        self,
        guess: str,
        user_id: str,
        username: str,
    ) -> str:
        active = await self._load_hangman()
        if active is None:
            return "No Hero Hangman round is active. Start one with /hangman."
        value = guess.strip().casefold()
        if len(value) != 1 or not value.isalpha():
            if not value:
                return "Guess one letter or the full hero name: /g a or /g fanny."
            if not any(character.isalpha() for character in value):
                return "Guess a letter or hero name: /g a or /g fanny."
        if len(value) == 1 and not value.isalpha():
            return "Guess one letter or the full hero name: /g a or /g fanny."

        active["updated_at"] = time.time()
        if len(value) == 1:
            if value in active["used"]:
                await self.store.set_json_state("active_hangman", active)
                return "That letter was already used.\n" + self._render_hangman(active)
            active["used"].append(value)
            if value not in active["answer"].casefold():
                active["lives"] -= 1
        elif self._normalize(value) != self._normalize(active["answer"]):
            active["lives"] -= 1

        solved = (
            self._normalize(value) == self._normalize(active["answer"])
            or all(
                not character.isalpha() or character.casefold() in active["used"]
                for character in active["answer"]
            )
        )
        if solved:
            await self.store.award_hangman_point(user_id, username)
            await self.store.set_json_state("active_hangman", None)
            return (
                self._render_hangman(active, reveal=True)
                + f"\n🎉 {username} got it! +1 Hangman point."
            )
        if active["lives"] == 0:
            await self.store.set_json_state("active_hangman", None)
            return (
                self._render_hangman(active)
                + f"\nRound over! The hero was {active['answer']}."
            )
        await self.store.set_json_state("active_hangman", active)
        return self._render_hangman(active)

    async def quit_hangman(self) -> str | None:
        active = await self._load_hangman()
        if active is None:
            return None
        await self.store.set_json_state("active_hangman", None)
        return f"Hero Hangman ended. The hero was {active['answer']}."

    async def _load_ttt(self) -> _ActiveTicTacToe | None:
        active = await self.store.get_json_state("active_ttt", None)
        if active is None:
            return None
        if not _is_active_ttt(active):
            raise ValueError("Stored tic-tac-toe game has an invalid shape.")
        if time.time() - active["updated_at"] >= GAME_TIMEOUT_SECONDS:
            await self.store.set_json_state("active_ttt", None)
            return None
        return active

    async def _load_hangman(self) -> _ActiveHangman | None:
        active = await self.store.get_json_state("active_hangman", None)
        if active is None:
            return None
        if not _is_active_hangman(active):
            raise ValueError("Stored Hero Hangman game has an invalid shape.")
        if time.time() - active["updated_at"] >= GAME_TIMEOUT_SECONDS:
            await self.store.set_json_state("active_hangman", None)
            return None
        return active

    @staticmethod
    def _render_ttt(active: _ActiveTicTacToe) -> str:
        cells = [
            TTT_MARKS[cell] if cell else f"{index + 1}\ufe0f\u20e3"
            for index, cell in enumerate(active["board"])
        ]
        return "\n".join(
            " ".join(cells[index:index + 3])
            for index in (0, 3, 6)
        )

    @staticmethod
    def _ttt_turn(active: _ActiveTicTacToe) -> str:
        mark = active["turn"]
        player = active["players"][mark]
        return f"@{player['username']}'s turn ({TTT_MARKS[mark]}): /move 1-9"

    @staticmethod
    def _ttt_result(active: _ActiveTicTacToe) -> str | None:
        for line in TTT_WINS:
            mark = active["board"][line[0]]
            if mark and all(active["board"][index] == mark for index in line):
                return (
                    f"@{active['players'][mark]['username']} wins "
                    f"({TTT_MARKS[mark]})! GG."
                )
        if all(active["board"]):
            return "It's a draw! GG."
        return None

    @staticmethod
    def _bot_move(board: list[str]) -> int:
        free = [index for index, cell in enumerate(board) if not cell]
        for mark in ("O", "X"):
            for index in free:
                test = board.copy()
                test[index] = mark
                if GameService._winning_mark(test) == mark:
                    return index
        if 4 in free:
            return 4
        return random.choice(free)

    @staticmethod
    def _winning_mark(board: list[str]) -> str | None:
        for line in TTT_WINS:
            mark = board[line[0]]
            if mark and all(board[index] == mark for index in line):
                return mark
        return None

    @staticmethod
    def _render_hangman(
        active: _ActiveHangman,
        reveal: bool = False,
    ) -> str:
        used = set(active["used"])
        if reveal:
            used.update(character.casefold() for character in active["answer"] if character.isalpha())
        masked = " ".join(
            character.upper()
            if not character.isalpha() or character.casefold() in used
            else "_"
            for character in active["answer"]
        )
        hearts = "❤️" * active["lives"] + "🤍" * (6 - active["lives"])
        hint = " / ".join((*active["roles"], *active["lanes"]))
        used_letters = ", ".join(sorted(letter.upper() for letter in used)) or "—"
        return (
            f"🎯 Guess the hero\n{masked}\n{hearts}\n"
            f"Hint: {hint}\nUsed: {used_letters}"
        )
