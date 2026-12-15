import random
import re
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from bot.instagram_client import InstagramSendOutcomeUnknown

from .ai_brain import DHAKA_TZ
from .games import GameService, THIS_OR_THAT
from .media import MediaError, YouTubeService
from .models import GroupMessage


ROLES = {"exp", "jungle", "mid", "gold", "roam"}
UNSEND_ADMIN_USERNAME = "fabarizz.here_"
_MEMORY_RECALL_INTENT = re.compile(
    r"\b(?:do\s+you\s+remember|remember\s+(?:when|what|that|our|the|my)|"
    r"do\s+you\s+recall|recall\s+(?:when|what|that)|remind\s+me|inside\s+jokes?|"
    r"what\s+did\s+(?:i|we)\s+(?:tell|say|save|store)|"
    r"what\s+have\s+(?:i|we)\s+(?:told|saved|stored)|"
    r"did\s+i\s+(?:tell|say|mention)|"
    r"what(?:['’]s|s| is)\s+@?[\w.-]+(?:['’]s)?\s+(?:main|favorite|favourite)\s+hero|"
    r"who\s+(?:plays?|mains?|uses?)\b|"
    r"what.{0,30}\b(?:our|that|previous|old)\b.{0,30}\bjokes?|"
    r"mone\s+(?:ache|ase)|মনে\s+(?:আছে|আসে))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class CommandSpec:
    name: str
    usage: str
    example: str
    description: str
    handler: str
    category: str


COMMANDS = (
    CommandSpec("help", "/help", "/help", "Show command list", "help", "✨ START"),
    CommandSpec("squad", "/squad [HH:MM]", "/squad 21:00", "Schedule a match", "squad", "⚔️ SQUAD"),
    CommandSpec("join", "/join [role]", "/join jungle", "Pick a role", "join", "⚔️ SQUAD"),
    CommandSpec("win", "/win [mvp]", "/win @rafi", "Log a win", "win", "📊 MATCH"),
    CommandSpec("lose", "/lose", "/lose", "Log a loss", "lose", "📊 MATCH"),
    CommandSpec("stats", "/stats", "/stats", "Show stats", "stats", "📊 MATCH"),
    CommandSpec("hero", "/hero", "/hero", "Roll a hero", "hero", "🎲 FUN"),
    CommandSpec("ttt", "/ttt [@name]", "/ttt @rafi", "Play tic-tac-toe", "ttt", "🎮 GAMES"),
    CommandSpec("accept", "/accept", "/accept", "Accept a TTT challenge", "accept", "🎮 GAMES"),
    CommandSpec("move", "/move 1-9", "/move 5", "Place your TTT mark", "move", "🎮 GAMES"),
    CommandSpec("hangman", "/hangman", "/hangman", "Start Hero Hangman", "hangman", "🎮 GAMES"),
    CommandSpec("g", "/g <letter|name>", "/g a", "Guess a letter or hero", "letter_guess", "🎮 GAMES"),
    CommandSpec("quit", "/quit", "/quit", "End your active game", "quit", "🎮 GAMES"),
    CommandSpec("guess", "/guess", "/guess", "Alias for /hangman", "hangman", "🎮 GAMES"),
    CommandSpec("tot", "/tot", "/tot", "This or that", "tot", "🎲 FUN"),
    CommandSpec("story", "/story [start|continue]", "/story continue", "Continue story", "story", "🎲 FUN"),
    CommandSpec("roast", "/roast on|off|me", "/roast on", "Manage light roasts", "roast", "🎲 FUN"),
    CommandSpec("remember", "/remember [text]", "/remember lord at 2%", "Save/list a note", "remember", "🧠 SAVED NOTES"),
    CommandSpec("forget", "/forget [text]", "/forget lord at 2%", "Delete a saved note", "forget", "🧠 SAVED NOTES"),
    CommandSpec("gif", "/gif [mood]", "/gif clutch win", "Find a GIF", "gif", "🎬 MEDIA"),
    CommandSpec("yt", "/yt [search terms | link | 1-4]", "/yt song name", "Search or share a video", "youtube", "🎬 MEDIA"),
    CommandSpec("unsend", "/unsend (reply to a message)", "reply + /unsend", "Unsend a replied-to message (admin only)", "unsend", "🛠️ ADMIN"),
)


class CommandHandler:
    def __init__(self, app, thread_id: int | None = None):
        self.app = app
        self.thread_id = thread_id
        self.store = app.store if thread_id is None else app.store_for_thread(thread_id)
        self.games = GameService(self.store, app.settings.heroes_file)
        self._specs = {spec.name: spec for spec in COMMANDS}

    async def handle(self, message: GroupMessage, username: str) -> None:
        text = message.text.strip()
        if not text:
            return
        if text.startswith("/"):
            await self._ensure_disclosure()
            command, _, arguments = text[1:].partition(" ")
            spec = self._specs.get(command.casefold())
            if spec is None:
                await self._send_text("Unknown command—try /help.")
                return
            if spec.name in {"ttt", "accept", "move", "hangman", "g", "quit", "guess"}:
                async with self.store.game_lock:
                    response = await getattr(self, spec.handler)(
                        message,
                        username,
                        arguments.strip(),
                    )
                    if response:
                        await self._send_text(response)
                return
            try:
                response = await getattr(self, spec.handler)(
                    message,
                    username,
                    arguments.strip(),
                )
            except MediaError as error:
                response = str(error)
            if response:
                await self._send_text(response)
            return

        mentioned = bool(
            re.search(
                rf"(?<!\w)@{re.escape(self.app.instagram.username)}\b",
                text,
                re.IGNORECASE,
            )
        )
        directly_addressed = not message.is_group or message.replies_to_bot or mentioned
        if not directly_addressed:
            return

        await self._ensure_disclosure()
        memories = (
            await self.store.search_memories(text, message.user_id)
            if _MEMORY_RECALL_INTENT.search(text)
            else None
        )
        answer = await self.app.brain.reply(
            username,
            text,
            self._reply_context(message),
            memories=memories,
        )
        if answer is not None:
            await self._send_text(answer)

    async def help(self, message: GroupMessage, username: str, arguments: str) -> str:
        lines = [
            "🎮  ML SQUAD COMMANDS",
            "Try the example shown after →",
            "━━━━━━━━━━━━━━━━━━━━",
        ]
        categories: dict[str, list[CommandSpec]] = {}
        for spec in COMMANDS:
            categories.setdefault(spec.category, []).append(spec)
        for category, specs in categories.items():
            lines.extend(("", category))
            lines.extend(
                f"{spec.usage} → {spec.example} · {spec.description}"
                for spec in specs
            )
        return "\n".join(lines)

    async def squad(self, message: GroupMessage, username: str, arguments: str) -> str:
        now = datetime.now(DHAKA_TZ)
        if arguments:
            try:
                requested = datetime.strptime(arguments, "%H:%M").time()
            except ValueError:
                return "Use /squad HH:MM in Dhaka time, for example /squad 21:00."
            starts_at = datetime.combine(now.date(), requested, tzinfo=DHAKA_TZ)
            if starts_at <= now:
                starts_at += timedelta(days=1)
        else:
            starts_at = now + timedelta(minutes=15)
        squad_id = await self.store.create_squad(
            starts_at.astimezone(timezone.utc).isoformat(),
            message.user_id,
        )
        await self.store.set_state("latest_squad_id", str(squad_id))
        return f"Squad-up at {starts_at:%I:%M %p} Dhaka time! Use /join [role] to lock in."

    async def join(self, message: GroupMessage, username: str, arguments: str) -> str:
        role = arguments.casefold()
        if role not in ROLES:
            return "Pick a role: EXP, jungle, mid, gold, or roam. Example: /join roam"
        squad_id = await self.store.get_state("latest_squad_id")
        squad = await self.store.latest_squad()
        if not squad_id or not squad or str(squad["id"]) != squad_id:
            return "No squad-up yet. Start one with /squad [HH:MM]."
        starts_at = datetime.fromisoformat(str(squad["starts_at"]))
        if starts_at <= datetime.now(timezone.utc):
            return "That squad-up has already started. Start another with /squad [HH:MM]."
        if not await self.store.join_squad(
            int(squad_id),
            message.user_id,
            username,
            role,
        ):
            return f"{username}, you're already on this squad."
        return f"{username} joined as {role}."

    async def hero(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.hero_roulette()

    async def guess(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.start_hangman()

    async def ttt(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.start_ttt(message.user_id, username, arguments)

    async def accept(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.accept_ttt(message.user_id, username)

    async def move(self, message: GroupMessage, username: str, arguments: str) -> str:
        try:
            square = int(arguments)
        except ValueError:
            return "Choose a square from 1 to 9 with /move 1-9."
        return await self.games.move_ttt(message.user_id, square)

    async def hangman(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.start_hangman()

    async def letter_guess(self, message: GroupMessage, username: str, arguments: str) -> str:
        return await self.games.guess_hangman(arguments, message.user_id, username)

    async def quit(self, message: GroupMessage, username: str, arguments: str) -> str:
        responses = [
            response
            for response in (
                await self.games.quit_ttt(message.user_id, username),
                await self.games.quit_hangman(),
            )
            if response
        ]
        return "\n".join(responses) if responses else "You don't have an active game."

    async def tot(self, message: GroupMessage, username: str, arguments: str) -> str:
        return random.choice(THIS_OR_THAT)

    async def win(self, message: GroupMessage, username: str, arguments: str) -> str:
        mvp_id = None
        mvp_username = None
        if arguments:
            sought = arguments.lstrip("@").casefold()
            member = next(
                (
                    candidate
                    for candidate in await self.store.active_members()
                    if candidate.username.casefold() == sought
                    or candidate.full_name.casefold() == sought
                ),
                None,
            )
            if member is None:
                return "I couldn't find that MVP in the group member list."
            mvp_id, mvp_username = member.user_id, member.username
        await self.store.record_match(
            message.user_id,
            username,
            "win",
            mvp_id,
            mvp_username,
        )
        return f"Win recorded for {username}." + (
            f" MVP: {mvp_username}." if mvp_username else ""
        )

    async def lose(self, message: GroupMessage, username: str, arguments: str) -> str:
        await self.store.record_match(message.user_id, username, "lose")
        return f"Loss recorded for {username}. Reset and go next."

    async def stats(self, message: GroupMessage, username: str, arguments: str) -> str:
        stats = await self.store.match_stats()
        if not stats:
            return "No matches logged yet. Use /win or /lose after a game."
        lines = ["Squad scoreboard:"]
        for player in stats[:8]:
            lines.append(
                f"{player['username']}: {player['wins']}W-{player['losses']}L, "
                f"streak {player['streak']}, MVP {player['mvps']}, "
                f"Hangman {player['hangman_points']}"
            )
        weekly_wins = max(stats, key=lambda player: int(player["weekly_wins"]))
        weekly_mvps = max(stats, key=lambda player: int(player["weekly_mvps"]))
        titles = []
        if int(weekly_wins["weekly_wins"]):
            titles.append(f"Weekly carry: {weekly_wins['username']}")
        if int(weekly_mvps["weekly_mvps"]):
            titles.append(f"Weekly MVP: {weekly_mvps['username']}")
        lines.append("Weekly titles: " + ("; ".join(titles) if titles else "none yet"))
        return "\n".join(lines)

    async def story(
        self,
        message: GroupMessage,
        username: str,
        arguments: str,
    ) -> str | None:
        current = await self.store.get_state("squad_story", "") or ""
        if arguments.casefold().startswith("start"):
            current = ""
        prompt = (
            "Write the next short, funny, group-safe chapter of a Mobile Legends squad story. "
            "Use only known game facts from the provided hero entries; don't invent patches or hero abilities. "
            f"Continue this story: {current or '(start a new story about queuing as a squad)'}"
        )
        chapter = await self.app.brain.reply(
            username,
            prompt,
            self._reply_context(message),
            allow_search=False,
        )
        if chapter is None:
            return None
        await self.store.set_state("squad_story", f"{current}\n{chapter}".strip()[-4000:])
        return chapter

    async def roast(
        self,
        message: GroupMessage,
        username: str,
        arguments: str,
    ) -> str | None:
        choice = arguments.casefold()
        if choice == "on":
            await self.store.set_roast_enabled(message.user_id, True)
            return "Roast mode on for you. Use /roast off any time."
        if choice == "off":
            await self.store.set_roast_enabled(message.user_id, False)
            return "Roast mode off for you."
        if choice == "me":
            if not await self.store.roast_enabled(message.user_id):
                return "Opt in first with /roast on."
            return await self.app.brain.reply(
                username,
                "Give me one playful, gentle self-roast about my Mobile Legends habits. "
                "Do not target identity, appearance, health, or sensitive traits.",
                self._reply_context(message),
                allow_search=False,
            )
        return "Use /roast on, /roast off, or /roast me."

    async def remember(self, message: GroupMessage, username: str, arguments: str) -> str:
        if not arguments:
            saved = await self.store.memories(message.user_id)
            return "Saved notes:\n" + "\n".join(f"- {item}" for item in saved[:10]) if saved else "No saved notes."
        return (
            "Saved that note."
            if await self.store.remember(arguments, message.user_id)
            else "That note is already saved."
        )

    async def forget(self, message: GroupMessage, username: str, arguments: str) -> str:
        if not arguments:
            return "Tell me the exact phrase: /forget [text]."
        return (
            "Forgot that saved note."
            if await self.store.forget(arguments, message.user_id)
            else "I couldn't find that exact saved note."
        )

    async def gif(self, message: GroupMessage, username: str, arguments: str) -> str:
        query = arguments or "Mobile Legends meme"
        gif = await self.app.klipy.find_new_gif(query)
        await self.app.send_gif(gif, thread_id=self.thread_id)
        return ""

    async def youtube(self, message: GroupMessage, username: str, arguments: str) -> str:
        if not arguments:
            return "Usage: /yt [search terms or YouTube link], then /yt 1-4 to choose."
        if arguments.isdecimal():
            choice = int(arguments)
            if not 1 <= choice <= 4:
                return "Choose a search result with /yt 1, /yt 2, /yt 3, or /yt 4."
            key = f"youtube_search_results:{message.user_id}"
            results = await self.store.get_json_state(key, [])
            if not isinstance(results, list) or not results:
                return "Search for a video first with /yt [search terms]."
            if choice > len(results):
                return f"Choose one of the {len(results)} listed results."
            result = results[choice - 1]
            if (
                not isinstance(result, dict)
                or not isinstance(result.get("url"), str)
                or not YouTubeService._is_allowed_url(result["url"])
            ):
                await self.store.set_json_state(key, [])
                return "Those search results are no longer available. Search again with /yt [terms]."
            self.app.queue_youtube(result["url"], thread_id=self.thread_id)
            await self.store.set_json_state(key, [])
            return "Got it—I'll send the clip or its watch link here shortly."
        if arguments.casefold().startswith(("http://", "https://")):
            if not YouTubeService._is_allowed_url(arguments):
                return "Use a public HTTPS YouTube link or plain search terms."
            self.app.queue_youtube(arguments, thread_id=self.thread_id)
            return "Got the link—checking it now. I'll send the clip or a watch link here shortly."
        query = " ".join(arguments.split())
        await self.store.set_json_state(
            f"youtube_search_results:{message.user_id}",
            [],
        )
        self.app.queue_youtube_search(
            query,
            message.user_id,
            thread_id=self.thread_id,
        )
        return f'Searching YouTube for "{query}". I’ll send up to 4 options shortly.'

    async def unsend(self, message: GroupMessage, username: str, arguments: str) -> str:
        if username.casefold().lstrip("@") != UNSEND_ADMIN_USERNAME:
            return "Only @fabarizz.here_ can use /unsend."
        if not message.reply_message_id:
            return "Reply to the message you want to unsend, then type /unsend."
        if not await self.app.instagram.unsend_message(
            message.thread_id,
            message.reply_message_id,
        ):
            return "Instagram couldn't unsend that message."
        return "Message unsent."

    async def _send_text(self, text: str) -> None:
        if self.thread_id is None:
            await self.app.send_text(text)
        else:
            await self.app.send_text(text, thread_id=self.thread_id)

    @staticmethod
    def _reply_context(message: GroupMessage) -> list[tuple[str, str]]:
        return [("Replied-to message", message.reply_text)] if message.reply_text.strip() else []

    async def _ensure_disclosure(self) -> None:
        disclosure_state = await self.store.get_state("bot_disclosure_sent")
        if self.thread_id is None or disclosure_state in {"true", "unknown"}:
            return
        try:
            await self._send_text(
                f"Hi, I'm @{self.app.instagram.username}, an AI bot. "
                "I can help with Mobile Legends and commands—try /help."
            )
        except InstagramSendOutcomeUnknown:
            await self.store.set_state("bot_disclosure_sent", "unknown")
            raise
        await self.store.set_state("bot_disclosure_sent", "true")
