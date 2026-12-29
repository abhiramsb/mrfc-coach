import asyncio
import datetime
import os
from zoneinfo import ZoneInfo

import discord
from discord import app_commands
from discord.ext import commands, tasks

from .analysis import compact_match, match_key, summarise
from .clubs import as_primary, club_ids, merge_members
from .coach import Coach
from .ea_client import EAClient
from .limits import Limiter, human
from .store import Store

CLUB_ID = os.getenv("CLUB_ID", "").strip()
if not CLUB_ID:
    raise RuntimeError(
        "CLUB_ID is not set. Set it to MRFC Academy's EA club ID (see .env.example)."
    )
CLUB_IDS = club_ids(CLUB_ID)       # every club counted as our team
CLUB_ID = CLUB_IDS[0]              # primary: all matches are filed under this ID
PLATFORM = os.getenv("PLATFORM", "common-gen5")
TEAM_WINDOW = 24 * 3600          # /coach: once per 24h (team-wide)
PLAYER_WINDOW = 7 * 24 * 3600    # /coachplayer: once per week per player
MATCHES_KEEP = 400               # matches we remember ourselves (EA only serves the latest 10)
TZ = ZoneInfo(os.getenv("COACH_TZ", "Asia/Kolkata"))


CAPTAIN_ROLE = os.getenv("CAPTAIN_ROLE", "MRFC Captain")
SQUAD_ROLE = os.getenv("SQUAD_ROLE", "MRFC Squad")


def _fmt(ts):
    return datetime.datetime.fromtimestamp(ts, TZ).strftime("%a %d %b %H:%M")


DAY_START_HOUR = 3   # a gaming day runs 3 AM to 3 AM


def day_window(days_ago=0, at=None):
    """The last *finished* gaming day (3 AM to 3 AM, club timezone).

    days_ago=0 is the most recent finished one, 1 the one before, and so on.
    Returns (start_ts, end_ts, start_dt, end_dt)."""
    now = at or datetime.datetime.now(TZ)
    end = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    if now < end:
        end -= datetime.timedelta(days=1)
    end -= datetime.timedelta(days=days_ago)
    start = end - datetime.timedelta(days=1)
    return start.timestamp(), end.timestamp(), start, end


def week_window(at=None):
    """The 7 gaming days ending with the one in progress: (start_dt, end_dt)."""
    now = at or datetime.datetime.now(TZ)
    end = now.replace(hour=DAY_START_HOUR, minute=0, second=0, microsecond=0)
    if now >= end:
        end += datetime.timedelta(days=1)
    return end - datetime.timedelta(days=7), end


def player_header(player, at=None):
    """First lines of a player report: which week, and the once-a-week rule."""
    now = at or datetime.datetime.now(TZ)
    start, end = week_window(now)
    last = end - datetime.timedelta(days=1)
    again = now + datetime.timedelta(seconds=PLAYER_WINDOW)
    return (f"\U0001F4C5 **Analysis of {player} for the week {start:%a %d %b} to {last:%a %d %b %Y}**\n"
            f"\u23F3 This analysis can only be run once a week per player. "
            f"Next one from {again:%a %d %b, %H:%M}.\n")


def in_window(matches, start_ts, end_ts):
    return [m for m in matches if start_ts <= m.get("timestamp", 0) < end_ts]


def report_info(matches, window=None):
    """Day/date and the span of games, in the club's timezone."""
    now = datetime.datetime.now(TZ)
    ts = [m["timestamp"] for m in matches if m.get("timestamp")]
    zone = now.strftime("%Z") or str(TZ)
    span = f"{_fmt(min(ts))} to {_fmt(max(ts))} {zone}" if ts else "no games"
    info = {"today": now.strftime("%A, %d %B %Y"), "time_now": now.strftime("%H:%M ") + zone,
            "games_covered": len(matches), "period": span}
    if window:
        a, b = window[2], window[3]
        info["gaming_day"] = a.strftime("%A, %d %B %Y")
        info["gaming_day_window"] = (f"{a.strftime('%a %d %b %H:%M')} to "
                                     f"{b.strftime('%a %d %b %H:%M')} {zone}")
        info["note"] = ("A gaming day runs 3 AM to 3 AM. The report covers that one finished "
                        "day only; games after it are not included.")
    return info


def header(label, matches, window=None):
    i = report_info(matches, window)
    if window:
        top = (f"\U0001F4C5 **{label} \u2014 {i['gaming_day']}**\n"
               f"\U0001F55B Gaming day: {i['gaming_day_window']}\n")
    else:
        top = f"\U0001F4C5 **{label} \u2014 {i['today']}**\n"
    return top + f"\U0001F3AE {i['games_covered']} games \u00b7 {i['period']}\n\n"


def chunks(text, size=1900):
    """Split a long report on paragraph/line boundaries into Discord-sized messages."""
    out, cur = [], ""
    for line in text.split("\n"):
        while len(line) > size:  # one huge line: hard split
            if cur:
                out.append(cur)
                cur = ""
            out.append(line[:size])
            line = line[size:]
        if len(cur) + len(line) + 1 > size:
            out.append(cur)
            cur = line
        else:
            cur = f"{cur}\n{line}" if cur else line
    if cur:
        out.append(cur)
    return out


class CoachCog(commands.Cog):
    def __init__(self, bot):
        self.bot = bot
        self.ea = EAClient(PLATFORM)
        self.coach = Coach()
        self.store = Store()
        self.limits = Limiter(self.store)
        self.ready = asyncio.Event()
        self.auto_channel_id = int(os.getenv("COACH_CHANNEL_ID", "0"))

    async def _access(self, interaction, allowed_roles):
        """Return (allowed, is_owner). Owner: always allowed, no limits.
        Everyone else needs one of allowed_roles and is subject to limits."""
        if await self.bot.is_owner(interaction.user):
            return True, True
        roles = getattr(interaction.user, "roles", [])
        return any(r.name in allowed_roles for r in roles), False

    async def cog_load(self):
        self._init_task = asyncio.create_task(self._init())

    async def _init(self):
        await self.bot.wait_until_ready()
        await self.store.load(self.bot)
        if os.getenv("CLEAR_CACHE") == "1":  # one-off: reset cooldowns/cached reports
            self.store.data["cache"] = {}
            await self.store.save()
        self.ready.set()
        self.collect.start()
        if self.auto_channel_id:
            self.watch.start()

    def cog_unload(self):
        self.collect.cancel()
        self.watch.cancel()
        self._init_task.cancel()

    def _memory(self):
        d = self.store.data
        mem = {}
        if d["history"]:
            mem["history_daily_snapshots"] = d["history"][-14:]
        if d["last_debrief"]:
            mem["previous_debrief_with_targets"] = d["last_debrief"]["text"]
            mem["previous_debrief_date"] = d["last_debrief"]["date"]
        return mem

    async def _ingest(self, fresh):
        """Merge EA's latest matches into our own history (EA only keeps the newest 10,
        so a busy night would otherwise be forgotten). Returns all known matches, newest first."""
        known = {m["matchId"]: m for m in self.store.data.get("matches", [])}
        added = changed = 0
        for m in fresh:
            k = match_key(m)
            c = compact_match(m, CLUB_ID)  # also refreshes stored copies when we start keeping more fields
            if k not in known:
                added += 1
            elif known[k] != c:
                changed += 1
            known[k] = c
        merged = sorted(known.values(), key=lambda m: m.get("timestamp") or 0, reverse=True)[:MATCHES_KEEP]
        if added or changed:
            self.store.data["matches"] = merged
            await self.store.save()
            print(f"[collect] stored {added} new, refreshed {changed}, {len(merged)} in history")
        return merged

    async def _fetch_matches(self):
        """Latest matches of all our clubs, as if one club had played them."""
        out = []
        for cid in CLUB_IDS:
            out.extend(as_primary(m, cid, CLUB_ID) for m in await self.ea.all_matches(cid))
        out.sort(key=lambda m: m.get("timestamp", 0), reverse=True)
        return out

    @tasks.loop(minutes=20)
    async def collect(self):
        """Cheap poll (no LLM tokens) so no game is missed between debriefs."""
        try:
            await self._ingest(await self._fetch_matches())
        except Exception as e:
            print(f"[collect] failed: {e!r}")

    @collect.before_loop
    async def _collect_wait(self):
        await self.bot.wait_until_ready()

    async def _summary(self, last_n=15):
        matches = await self._ingest(await self._fetch_matches())
        members = merge_members([await self.ea.member_stats(c) for c in CLUB_IDS])
        return summarise(CLUB_ID, matches, members, last_n), matches

    @app_commands.command(name="coach", description="Coach the team from recent EA stats")
    @app_commands.describe(question="Optional: ask the coach something specific",
                           matches="How many recent matches to analyse (default 15)")
    async def coach_cmd(self, interaction: discord.Interaction,
                        question: str | None = None, matches: int = 15):
        allowed, owner = await self._access(interaction, {CAPTAIN_ROLE})
        if not allowed:
            return await interaction.response.send_message(
                f"Only **{CAPTAIN_ROLE}s** can use this command.", ephemeral=True)
        await interaction.response.defer(thinking=True)
        await self.ready.wait()
        cached, left = (None, 0) if owner else self.limits.get("team", TEAM_WINDOW)
        if cached:
            parts = chunks(cached)
            parts[-1] += (f"\n\n*Latest team report (limit: once per 24h). "
                          f"New one in {human(left)}.*")
            for part in parts:
                await interaction.followup.send(part[:2000])
            return
        try:
            n = max(3, min(matches, 40))
            summary, all_matches = await self._summary(n)
            summary["coach_memory"] = self._memory()
            summary["report"] = report_info(all_matches[:n])
            text = header("Team report", all_matches[:n]) + await self.coach.team_report(summary, question)
        except Exception as e:
            return await interaction.followup.send(f"Couldn't fetch/coach: `{type(e).__name__}: {e}`")
        if not owner:
            await self.limits.put("team", text)
        for part in chunks(text):
            await interaction.followup.send(part)

    @app_commands.command(name="coachplayer", description="Coach one player")
    @app_commands.describe(player="EA gamertag (as shown in the club)")
    async def coach_player(self, interaction: discord.Interaction, player: str):
        allowed, owner = await self._access(interaction, {SQUAD_ROLE, CAPTAIN_ROLE})
        if not allowed:
            return await interaction.response.send_message(
                f"Only **{SQUAD_ROLE}** members can use this command.", ephemeral=True)
        await interaction.response.defer(thinking=True)
        await self.ready.wait()
        key = "weekly:" + player.strip().lower()   # new key: drops reports saved in the old format
        cached, left = (None, 0) if owner else self.limits.get(key, PLAYER_WINDOW)
        if cached:
            for part in chunks(cached):   # its header gives the week and next run
                await interaction.followup.send(part[:2000])
            return
        try:
            matches = await self._ingest(await self._fetch_matches())
            begin, end = week_window()
            week = in_window(matches, begin.timestamp(), end.timestamp())
            members = merge_members([await self.ea.member_stats(cid) for cid in CLUB_IDS])
            summary = summarise(CLUB_ID, week, members, last_n=len(week))
            text = None
            if any(r["name"].lower() == player.strip().lower()
                   for r in summary["players_in_recent_matches"]):
                summary["coach_memory"] = self._memory()
                summary["report"] = report_info(week)
                text = await self.coach.player_report(summary, player.strip())
            if text:
                info = report_info(week)
                text = (player_header(player.strip())
                        + f"\U0001F3AE {info['games_covered']} team games \u00b7 {info['period']}\n\n" + text)
        except Exception as e:
            return await interaction.followup.send(f"Couldn't fetch/coach: `{type(e).__name__}: {e}`")
        if not text:
            return await interaction.followup.send(f"No games found for `{player}` this week.")
        if not owner:
            await self.limits.put(key, text)
        for part in chunks(text):
            await interaction.followup.send(part)

    @app_commands.command(name="debrief",
                          description="Owner only: run the daily debrief now")
    @app_commands.describe(days_ago="0 = last finished gaming day (3 AM to 3 AM), 1 = the day before, ... (max 6)",
                           here="Post in this channel instead of the debrief channel")
    async def debrief_cmd(self, interaction: discord.Interaction, days_ago: int = 0,
                          here: bool = False):
        if not await self.bot.is_owner(interaction.user):
            return await interaction.response.send_message("Owner only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        await self.ready.wait()
        days_ago = max(0, min(days_ago, 6))
        try:
            summary, matches = await self._summary()
        except Exception as e:
            return await interaction.followup.send(
                f"Couldn't fetch matches: `{type(e).__name__}: {e}`", ephemeral=True)
        window = day_window(days_ago)
        recent = in_window(matches, window[0], window[1])
        if not recent:
            return await interaction.followup.send(
                f"No games in that gaming day ({window[2].strftime('%a %d %b %H:%M')} to "
                f"{window[3].strftime('%a %d %b %H:%M')}), nothing to debrief.", ephemeral=True)
        ch = interaction.channel
        if self.auto_channel_id and not here:
            try:
                ch = self.bot.get_channel(self.auto_channel_id) or await self.bot.fetch_channel(self.auto_channel_id)
            except Exception as e:
                return await interaction.followup.send(
                    f"Can't reach the debrief channel ({type(e).__name__}); retry with here:True.",
                    ephemeral=True)
        try:
            await self._debrief(ch, summary, recent, window=window)
        except Exception as e:
            return await interaction.followup.send(
                f"Debrief failed: `{type(e).__name__}: {e}`", ephemeral=True)
        await interaction.followup.send(
            f"Posted a debrief of {len(recent)} games in <#{ch.id}>.", ephemeral=True)

    @app_commands.command(name="coachdata",
                          description="Owner only: show which role fields EA's match data has")
    async def coach_data(self, interaction: discord.Interaction):
        if not await self.bot.is_owner(interaction.user):
            return await interaction.response.send_message("Owner only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        try:
            matches = (await self._fetch_matches())[:15]
        except Exception as e:
            return await interaction.followup.send(f"Couldn't fetch: `{e}`", ephemeral=True)
        seen, sample = {}, None
        for m in matches:
            for p in m.get("players", {}).get(CLUB_ID, {}).values():
                sample = sample or p
                for k, v in p.items():
                    if isinstance(v, (str, int)) and not k.startswith("match_event") \
                            and k in ("pos", "position", "archetypeid", "posSorted",
                                      "teamside", "class", "playername") or \
                            "pos" in k.lower() or "arche" in k.lower() or "role" in k.lower():
                        seen.setdefault(k, {}).setdefault(str(v), 0)
                        seen[k][str(v)] += 1
        lines = [f"Matches checked: {len(matches)}",
                 "Position/role-like fields (value: count). Use these to set ROLE_FIELD and "
                 "ROLE_LABELS so CAM and wingers are told apart:"]
        for k, vals in seen.items():
            if k == "playername":
                continue
            lines.append(f"`{k}`: " + ", ".join(f"{v}x{c}" for v, c in sorted(vals.items(), key=lambda kv: -kv[1])[:15]))
        # who played which position with which archetype, newest match first
        for i, m in enumerate(matches[:8]):
            c = m.get("clubs", {}).get(CLUB_ID, {})
            who = ", ".join(
                f"{p.get('playername', '?')} {p.get('pos', '?')[:3]}/a{p.get('archetypeid', '?')}"
                for p in m.get("players", {}).get(CLUB_ID, {}).values())
            lines.append(f"#{i + 1} {c.get('goals', '?')}-{c.get('goalsAgainst', '?')}: {who}")
        await interaction.followup.send("\n".join(lines)[:1990], ephemeral=True)

    @app_commands.command(name="coachcheck",
                          description="Owner only: check the coach's channel/LLM setup")
    async def coach_check(self, interaction: discord.Interaction):
        if not await self.bot.is_owner(interaction.user):
            return await interaction.response.send_message(
                "Owner only.", ephemeral=True)
        await interaction.response.defer(ephemeral=True, thinking=True)
        lines = [f"LLM: `{self.coach.provider}` / `{self.coach.model}`"]
        for label, var, need in (
            ("Debrief channel (COACH_CHANNEL_ID)", "COACH_CHANNEL_ID",
             ("view_channel", "send_messages")),
            ("Data channel (DATA_CHANNEL_ID)", "DATA_CHANNEL_ID",
             ("view_channel", "send_messages", "attach_files",
              "read_message_history")),
        ):
            raw = os.getenv(var, "")
            if not raw.strip().isdigit() or int(raw) == 0:
                lines.append(f"\u274c **{label}**: not set")
                continue
            try:
                ch = self.bot.get_channel(int(raw)) or await self.bot.fetch_channel(int(raw))
            except Exception as e:
                lines.append(f"\u274c **{label}**: can't reach it ({type(e).__name__}) "
                             f"- wrong ID or bot not in that server/channel")
                continue
            perms = ch.permissions_for(ch.guild.me)
            missing = [n for n in need if not getattr(perms, n)]
            cat = ch.category.name if getattr(ch, "category", None) else "no category"
            status = "\u2705" if not missing else "\u26a0\ufe0f"
            lines.append(f"{status} **{label}**: #{ch.name} ({cat})"
                         + (f" - missing permissions: {', '.join(missing)}" if missing else ""))
        lines.append("Data backup loaded: " + ("yes" if self.store.channel else "no (local file only)"))
        await interaction.followup.send("\n".join(lines), ephemeral=True)

    @tasks.loop(time=datetime.time(hour=3, minute=0, tzinfo=TZ))
    async def watch(self):
        """Once a day, at 3 AM (IST by default): debrief the gaming day that just ended."""
        ch = self.bot.get_channel(self.auto_channel_id)
        if not ch:
            try:
                ch = await self.bot.fetch_channel(self.auto_channel_id)
            except Exception as e:
                print(f"[debrief] cannot reach COACH_CHANNEL_ID: {e}")
                return
        try:
            summary, matches = await self._summary()
        except Exception as e:
            print(f"[debrief] stats fetch failed: {e}")
            return await ch.send(f"Daily debrief failed: `{type(e).__name__}: {e}`")
        # the loop can fire a hair before 03:00:00; nudge so the day that just ended counts
        window = day_window(at=datetime.datetime.now(TZ) + datetime.timedelta(minutes=2))
        recent = in_window(matches, window[0], window[1])
        if not recent:
            print("[debrief] no matches in the finished gaming day, staying quiet")
            return  # nothing played, stay quiet
        print(f"[debrief] {len(recent)} matches in the finished gaming day, generating")
        try:
            await self._debrief(ch, summary, recent, window=window)
        except Exception as e:
            print(f"[debrief] failed: {e!r}")
            await ch.send(f"Daily debrief failed: `{type(e).__name__}: {e}`")

    @watch.error
    async def _watch_error(self, error):
        # never let one bad night kill the daily loop
        print(f"[debrief] loop error: {error!r}")
        if not self.watch.is_running():
            self.watch.restart()

    async def _debrief(self, ch, summary, recent, label="Daily debrief", window=None):
        day = summarise(CLUB_ID, recent, {"members": []}, last_n=len(recent))
        day["report"] = report_info(recent, window)
        day["season_context"] = summary["team_last_matches"]
        day["alltime_member_stats"] = summary["alltime_member_stats"]
        day["season_players_by_role"] = summary["players_by_role"]  # long-run form per role
        day["coach_memory"] = self._memory()
        text = header(label, recent, window) + await self.coach.team_report(
            day, "Daily debrief of the matches played in the gaming day covered (see report).")
        for part in chunks(text):
            await ch.send(part)
        today = (window[2] if window else datetime.datetime.now(TZ)).date().isoformat()
        await self.store.add_snapshot({
            "date": today,
            "record": day["team_last_matches"],
            "players": [{k: r.get(k) for k in (
                "name", "role", "games", "goals", "assists", "pass_pct", "shot_conv_pct",
                "tackle_pct", "dribbles_completed_per_game", "avg_rating",
                "save_pct", "goals_conceded_per_game")}
                for r in day["players_by_role"]],
            "gk_split": day["human_goalkeeper_split"],
            "by_human_edge": day["results_by_human_edge"],
        })
        # keep the WHOLE text: the targets are at the end, cutting it off made the next
        # debrief say "previous targets were cut off". Don't let an older day replace a newer one.
        prev = self.store.data.get("last_debrief")
        if not prev or prev.get("date", "") <= today:
            self.store.data["last_debrief"] = {"date": today, "text": text[:9000]}
        await self.store.save()

    @watch.before_loop
    async def _wait(self):
        await self.bot.wait_until_ready()


async def setup(bot):
    await bot.add_cog(CoachCog(bot))
