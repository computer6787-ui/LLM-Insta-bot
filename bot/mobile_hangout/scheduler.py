import asyncio
import logging
import random
from datetime import datetime, timedelta, timezone

import aiofiles
import aiofiles.ospath

from bot.instagram_client import InstagramChallengeError, InstagramSendOutcomeUnknown

from .ai_brain import DHAKA_TZ
from .media import GifResult, MediaError


FIXED_POSTS = {
    6: (
        "Good morning, squad! Hope today starts well for everyone.",
        "Morning, everyone! Wishing the squad a calm and happy start.",
        "Good morning! Get some water and ease into the day, squad.",
        "Rise and shine, team! Hope everyone slept well.",
        "Morning, squad! Sending good energy for the day ahead.",
        "Good morning, everyone! Take it one step at a time today.",
        "A fresh day is here, squad. Hope it treats you kindly.",
        "Morning! Hope everyone has something good to look forward to today.",
        "Good morning, team! Stretch a little and start the day easy.",
        "Hey squad, good morning! Wishing everyone a solid day.",
    ),
    10: (
        "How's everyone's day going so far?",
        "Quick check-in, squad: how's the morning treating you?",
        "Everyone doing okay today? Drop a quick update if you feel like it.",
        "How's work, study, or whatever's on today's mission going?",
        "Squad check: what's everyone up to this morning?",
        "How's your energy level today, team?",
        "Any small wins so far today, squad?",
        "How's everyone feeling this morning? No pressure, just checking in.",
        "What's keeping everyone busy today?",
        "Quick status check: all good with the squad?",
    ),
    13: (
        "Good noon, squad! Remember to take a lunch break and eat something.",
        "Lunch reminder, everyone: pause for a bit and grab some food.",
        "It's around lunch time! Hope everyone gets a proper meal today.",
        "Squad, don't forget lunch. A break and some food can help.",
        "Good noon! Take a breather and enjoy lunch, everyone.",
        "Friendly lunch check: have you eaten yet, team?",
        "Time to step away for lunch, squad. Take care of yourselves.",
        "Hope everyone has a tasty lunch today. Don't skip it!",
        "Lunch break time! Put the tasks down for a little while, squad.",
        "Good noon, everyone! Remember to eat and recharge.",
    ),
    16: (
        "Afternoon reminder: take a walk or kick a football around if you can.",
        "Squad, a little fresh air could be nice. Fancy a short walk?",
        "Stretch break! Maybe take a walk or play some football this afternoon.",
        "Step away from the screen for a bit, team. A short walk counts.",
        "Afternoon check: anyone up for a little football or a walk?",
        "Get some fresh air if you can, squad. Your future self says thanks.",
        "Time to move around a little. Walk, stretch, or kick a ball with friends.",
        "A short outdoor break might reset the afternoon, everyone.",
        "Squad, loosen up after the day so far: walk or football time?",
        "Don't stay glued to the chair all day. Take a quick walk, team.",
    ),
    18: (
        "Evening reminder: study a little first, then we can queue ranked.",
        "Squad, get a bit of studying done before ranked later.",
        "A small study session now, ranked games after. Deal, team?",
        "Evening check-in: finish a little work before we grind ranked.",
        "Let's handle a bit of study first so ranked feels earned.",
        "Books for a little while, ranked after. You got this, squad.",
        "Before we queue ranked, let's all make a little progress on studying.",
        "Study break plan: focus a bit now, then squad games later.",
        "Evening, team! Do a little revision before jumping into ranked.",
        "Tiny study goal first, ranked grind later. Keep it balanced, squad.",
    ),
    21: (
        "Dinner time, squad! Remember to eat and take a proper break.",
        "It's dinner time. Hope everyone gets a good meal tonight.",
        "Squad dinner check: have you eaten yet?",
        "Pause the grind for dinner, everyone. Food first!",
        "Dinner reminder: recharge before any more games, team.",
        "Hope the squad has something nice for dinner tonight.",
        "Take a real dinner break, squad. The queue can wait a little.",
        "Good evening! Don't forget to eat before settling in.",
        "Dinner time check-in: go grab a meal and come back refreshed.",
        "Everyone, take care of dinner before the night's plans.",
    ),
    22: (
        "Finally, squad time! Let's grind some ranked together.",
        "Ranked time, team! Who's ready to queue?",
        "Let's get the squad together and start the ranked grind.",
        "Queue up, everyone! Time for some ranked games.",
        "The squad is on: let's play ranked and have fun.",
        "Who's joining for ranked? Let's make tonight's games count.",
        "Ready for the rank grind, squad? Let's go!",
        "It's game time! Gather up for a few ranked matches.",
        "Ranked queue is calling. Squad, let's get moving!",
        "Let's end the day with a good squad session. Ranked?",
    ),
    1: (
        "Goodnight, squad! Sleep well; automatic posts pause until 6 AM.",
        "That's it for tonight, everyone. Goodnight until the 6 AM check-in!",
        "Goodnight, team! Rest up; scheduled messages return at 6 AM.",
        "Time to call it a night, squad. No more scheduled posts until 6 AM.",
        "Sleep well, everyone! I'll be quiet until the morning post at 6.",
        "Goodnight, squad. Take care and get some rest before tomorrow.",
        "Signing off for the night, team. Scheduled messages resume at 6 AM.",
        "Night, everyone! Rest well; the next scheduled post is at 6 AM.",
        "Goodnight! Put the phone down and get some rest, squad.",
        "That's a wrap for tonight. Sleep well; see you after 6 AM.",
    ),
}


AUTO_POST_INTERVAL = timedelta(minutes=30)
AUTO_POST_IGNORED_BACKOFF = timedelta(hours=3)


def next_active_post_time(now: datetime, delay: timedelta) -> datetime:
    candidate = now.astimezone(DHAKA_TZ).replace(second=0, microsecond=0) + delay
    while not (6 <= candidate.hour <= 23 or candidate.hour == 0):
        if 1 <= candidate.hour < 6:
            candidate = candidate.replace(hour=6, minute=0, second=0, microsecond=0)
        else:
            candidate = (candidate + timedelta(days=1)).replace(
                hour=6,
                minute=0,
                second=0,
                microsecond=0,
            )
    return candidate


class HangoutScheduler:
    def __init__(self, app):
        self.app = app

    async def run_fixed_posts(self) -> None:
        while True:
            now = datetime.now(DHAKA_TZ)
            try:
                if (
                    self.app.settings.automatic_posts_enabled
                    and not await self._is_muted(now)
                ):
                    await self._send_fixed_post_if_due(now)
            except asyncio.CancelledError:
                raise
            except InstagramChallengeError:
                raise
            except Exception:
                logging.exception("Fixed-post scheduler failed; will retry on its next poll.")
            await asyncio.sleep(self.app.settings.poll_seconds)

    async def run(self) -> None:
        while True:
            now = datetime.now(DHAKA_TZ)
            try:
                await self._tick(now)
            except asyncio.CancelledError:
                raise
            except InstagramChallengeError:
                raise
            except Exception:
                logging.exception("Scheduler tick failed; will retry on its next poll.")
            await asyncio.sleep(self.app.settings.poll_seconds)

    async def _send_fixed_post_if_due(self, now: datetime) -> None:
        local_now = now.astimezone(DHAKA_TZ)
        messages = FIXED_POSTS.get(local_now.hour)
        if messages is None or local_now.minute > 4:
            return

        slot_key = f"fixed_post_sent_{local_now.hour:02d}"
        post_date = local_now.date().isoformat()
        message = random.choice(messages)
        for thread_id, store in self._scheduled_targets():
            recorded_state = await store.get_state(slot_key, "")
            if recorded_state in {post_date, f"unknown:{post_date}"}:
                continue

            try:
                await self._send_text(message, thread_id)
            except InstagramSendOutcomeUnknown:
                await store.set_state(slot_key, f"unknown:{post_date}")
                raise
            await store.set_state(slot_key, post_date)

    async def _tick(self, now: datetime) -> None:
        if not self.app.settings.automatic_posts_enabled:
            return
        if await self._is_muted(now):
            return
        await self._send_squad_reminder(now)
        await self._send_auto_post_if_due(now)

    async def note_human_message(self, sent_at: str) -> None:
        waiting_since = await self.app.store.get_state("auto_waiting_since", "")
        if not waiting_since or sent_at <= waiting_since:
            return
        await self.app.store.set_state("auto_waiting_since", "")
        await self.app.store.set_state("auto_ignored_posts", "0")
        next_time = next_active_post_time(datetime.now(DHAKA_TZ), AUTO_POST_INTERVAL)
        await self.app.store.set_state(
            "auto_next_at",
            next_time.astimezone(timezone.utc).isoformat(),
        )

    async def _is_muted(self, now: datetime) -> bool:
        path = self.app.settings.database_path.parent / "auto_muted_until.txt"
        if not await aiofiles.ospath.exists(str(path)):
            return False
        async with aiofiles.open(path, "r", encoding="utf-8") as file:
            muted_until = (await file.read()).strip()
        if not muted_until:
            return False
        if muted_until == "permanent":
            return True
        try:
            return datetime.fromisoformat(muted_until) > now.astimezone(timezone.utc)
        except ValueError:
            logging.error("Ignoring invalid auto_muted_until value in local state.")
            async with aiofiles.open(path, "w", encoding="utf-8") as file:
                await file.write("")
            return False

    async def _send_squad_reminder(self, now: datetime) -> None:
        current_utc = now.astimezone(timezone.utc)
        for thread_id, store in self.app.thread_stores.items():
            squad = await store.latest_squad()
            if not squad:
                continue
            squad_id = str(squad["id"])
            reminder_state = await store.get_state("reminded_squad_id", "")
            if reminder_state in {squad_id, f"unknown:{squad_id}"}:
                continue
            starts_at = datetime.fromisoformat(str(squad["starts_at"]))
            if current_utc < starts_at - timedelta(minutes=10) or current_utc >= starts_at:
                continue
            participants = await store.squad_members(int(squad_id))
            lineup = ", ".join(
                f"{name} ({role})" for name, role, _ in participants
            ) or "No roles locked yet"
            try:
                await self.app.send_text(
                    f"Squad reminder: we're up at "
                    f"{starts_at.astimezone(DHAKA_TZ):%I:%M %p} Dhaka. Lineup: {lineup}.",
                    thread_id=thread_id,
                )
            except InstagramSendOutcomeUnknown:
                await store.set_state("reminded_squad_id", f"unknown:{squad_id}")
                raise
            await store.set_state("reminded_squad_id", squad_id)

    async def _send_auto_post_if_due(self, now: datetime) -> None:
        local_now = now.astimezone(DHAKA_TZ)
        if not (6 <= local_now.hour <= 23 or local_now.hour == 0):
            next_time = next_active_post_time(local_now, AUTO_POST_INTERVAL)
            await self.app.store.set_state(
                "auto_next_at",
                next_time.astimezone(timezone.utc).isoformat(),
            )
            return

        now_utc = now.astimezone(timezone.utc)
        stored_next = await self.app.store.get_state("auto_next_at", "")
        try:
            next_time = datetime.fromisoformat(stored_next) if stored_next else None
        except ValueError:
            logging.error("Ignoring invalid auto_next_at value in persistent state.")
            next_time = None
        if next_time is None:
            next_time = next_active_post_time(now, AUTO_POST_INTERVAL)
            await self.app.store.set_state(
                "auto_next_at",
                next_time.astimezone(timezone.utc).isoformat(),
            )
            return
        if now_utc < next_time:
            return

        waiting_since = await self.app.store.get_state("auto_waiting_since", "")
        ignored = int(await self.app.store.get_state("auto_ignored_posts", "0") or "0")
        if waiting_since:
            ignored += 1
            await self.app.store.set_state("auto_ignored_posts", str(ignored))
            await self.app.store.set_state("auto_waiting_since", "")
        delay = AUTO_POST_IGNORED_BACKOFF if ignored >= 2 else AUTO_POST_INTERVAL
        next_time = next_active_post_time(now, delay)
        await self.app.store.set_state(
            "auto_next_at",
            next_time.astimezone(timezone.utc).isoformat(),
        )

        try:
            if not await self._make_auto_post(now):
                return
        except MediaError as error:
            logging.warning("Automatic KLIPY media unavailable: %s", error)
            await self._send_text_to_all(
                "Quick ML topic: what's your best role for tonight's squad?"
            )
        await self.app.store.set_state("auto_waiting_since", now_utc.isoformat())

    async def _make_auto_post(self, now: datetime) -> bool:
        member = await self.app.store.next_tag_member()
        if member and random.random() < 0.5:
            line = await self.app.brain.reply(
                member.username,
                f"Write one short, time-appropriate Banglish squad greeting for @{member.username}. "
                f"Current Dhaka time is {now:%I:%M %p}. Invite them to play Mobile Legends.",
                await self.app.store.recent_chat(),
                now=now,
                allow_search=False,
            )
            if line is None:
                return False
            daypart = "morning" if 6 <= now.hour < 12 else "evening" if now.hour < 21 else "night"
            gif = await self.app.klipy.find_new_gif(f"Mobile Legends {daypart} meme")
            message = f"@{member.username} {line}"
            for thread_id, _ in self._scheduled_targets():
                try:
                    await self._send_text(message, thread_id)
                except InstagramSendOutcomeUnknown:
                    logging.error(
                        "Automatic post delivery outcome is unknown for group %s.",
                        thread_id,
                    )
                    continue
                try:
                    await self._send_gif(gif, thread_id)
                except InstagramSendOutcomeUnknown:
                    logging.error(
                        "Automatic GIF delivery outcome is unknown for group %s.",
                        thread_id,
                    )
                except MediaError as error:
                    logging.warning("Automatic KLIPY media unavailable: %s", error)
            return True

        topic = await self.app.brain.reply(
            "squad",
            "Suggest one short, fun Mobile Legends topic for the group to discuss. "
            "Do not state hero or patch facts unless they are present in the provided hero data.",
            await self.app.store.recent_chat(),
            now=now,
            allow_search=False,
        )
        if topic is None:
            return False
        await self._send_text_to_all(topic)
        return True

    def _scheduled_targets(self):
        instagram = getattr(self.app, "instagram", None)
        thread_ids = getattr(instagram, "group_thread_ids", ())
        if not thread_ids:
            return ((None, self.app.store),)
        return tuple(
            (thread_id, self.app.store_for_thread(thread_id))
            for thread_id in thread_ids
        )

    async def _send_text(self, text: str, thread_id: int | None) -> None:
        if thread_id is None:
            await self.app.send_text(text)
        else:
            await self.app.send_text(text, thread_id=thread_id)

    async def _send_text_to_all(self, text: str) -> None:
        for thread_id, _ in self._scheduled_targets():
            try:
                await self._send_text(text, thread_id)
            except InstagramSendOutcomeUnknown:
                logging.error(
                    "Automatic post delivery outcome is unknown for group %s.",
                    thread_id,
                )

    async def _send_gif(self, gif: GifResult, thread_id: int | None) -> None:
        if thread_id is None:
            await self.app.send_gif(gif)
        else:
            await self.app.send_gif(gif, thread_id=thread_id)
