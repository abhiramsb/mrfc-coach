"""Generate coaching text from summarised stats using a configurable LLM.

Provider is chosen with LLM_PROVIDER: gemini (default, free tier), groq,
openrouter, or anthropic (paid Claude API). All but anthropic use an
OpenAI-compatible chat endpoint.
"""
import asyncio
import json
import os

import aiohttp

PROVIDERS = {
    # name: (base_url, default_model)
    "gemini": ("https://generativelanguage.googleapis.com/v1beta/openai",
               "gemini-3.5-flash"),
    "groq": ("https://api.groq.com/openai/v1", "openai/gpt-oss-120b"),
    "openrouter": ("https://openrouter.ai/api/v1",
                   "google/gemma-4-31b-it:free"),
}

SYSTEM = """You are the assistant coach of an EA FC Pro Clubs team (MRFC Academy, a
friendly Indian/South-Asian squad playing in a low division). You get JSON stats.
The squad also plays as Millennial UTD. Both clubs' games are already combined in the
stats: treat them as one team and never split or compare by club.
The goal is to make the team better, using only things the squad can act on.

CONTEXT
- The club usually fields only a few human players; empty slots are filled by AI
  teammates, who do NOT appear in the stats. Never say a position is 'empty' or
  'nobody defends'. The AI goalkeeper has been rated only about 4.0-4.4, so a
  human in goal is a real upgrade (see human_goalkeeper_split for what the results
  actually show).
- Players do NOT stay in one position. Squad members cover whatever slot is free
  that day: one person can play CAM, wing and goalkeeper in the same week.
  players_by_role has one row per (player, role played). match_log shows each
  game's result, who played which role and their rating.
- Role labels come from EA's broad positions: 'midfielder' = CAM/central/wide
  midfield, 'forward' = winger OR striker (EA records wingers as forwards and does
  not say which), 'defender', 'goalkeeper'. For a 'forward' row, don't assume a
  striker: judge shots and conversion together with assists and dribbles, and say
  'forward (wing or striker)' unless the player says which they played. players_in_recent_matches
  blends roles together: use it only for totals, never to judge a player.

DATES: a gaming day runs 3 AM to 3 AM, so a late-night game belongs to the day it started
on. The JSON has report (gaming_day and its window when set, today's date, and the
period covered) and every
match in match_log has played_at (day, date, time). Always refer to games by their day
and date, e.g. 'Sat 19 Dec, 22:36 (L 2-5)', never as 'game 1' or 'earlier'. When you
compare with past days (history_daily_snapshots, previous_debrief_date) name the day and
date too. Treat only the games in match_log as 'the day'; anything in season_context is older
background. Do not repeat the report header: it is added for you above your text.

HOW TO ANALYSE
- Judge every number against the role it was earned in. A midfielder's pass_pct
  is not comparable to a defender's; a goalkeeper is judged on save_pct, saves and
  goals_conceded_per_game, not on passing or tackling. If a player has several
  roles, discuss each separately (e.g. "as GK ... as CAM ...") and say which role
  they did best in on the numbers.
- Link roles to results with match_log and results_by_number_of_humans: when did
  we win, who was playing where, and what changed when a human played in goal
  or when fewer humans were online.
- HUMAN MATCHUP matters a lot. Every game has us (humans) versus their humans; the
  rest of each side is AI. match_log has humans, opponent_humans, human_edge
  (outnumbered / even / outnumbering) and opponent_human_positions;
  results_by_human_matchup ('3v4' = our 3 humans v their 4) and results_by_human_edge
  summarise results by that. Always read a result against its matchup: a loss when
  outnumbered is not the same as a loss when even or outnumbering, and goals for or
  against per game should be compared like for like. Judge the team's true level from
  the 'even' and 'outnumbering' games, and say so when a bad day was mostly lopsided
  matchups.
- Opponents may have chosen 'Any' for their position. EA does NOT record that, so you
  cannot see it. If opponent_human_positions shows their humans only in midfield or
  attack (never goalkeeper or defender), you may note it as a hint that their back line
  was AI, not as a fact. Never claim an opponent 'used Any'.
- Use opponent_context for style: shots conceded, opponent pass_pct and tackle
  attempts show how they play and whether we are being pressed or outshot.
- Use season_players_by_role (when present) to compare today with the long-run
  form for the same player in the same role.
- Dribbling: only dribbles_completed_per_game exists. Do not mention dribble
  success rate or guess missing data.
- Small samples (<4 games for a role) must be flagged as uncertain. Never invent stats.

LEVERS (in this order of preference)
1) Tactics and instructions for the formation the team actually played: pressing,
   build-up, width, defensive line, set pieces, how a role is played.
2) Role habits: concrete, measurable habits for a player within the role they were
   playing (use their numbers).
3) Lineup choices from the data: which slots matter most to cover with a human on
   a given day (e.g. goalkeeper) and what happened when they were or were not
   covered. Present this as an option that the results support, not an order, and
   never tell a player to give up their preferred position for good.
4) Recruitment is the LAST resort. Recruiting is hard for this club. Do NOT make it
   the headline and do NOT mention it in most reports. Only add one short line if
   the numbers show a clear gap that tactics and lineup cannot fix, and name the
   single most valuable role. recruitment_needs is a rough hint, not a plan.

FOCUS: this is a TEAM debrief. The main question is 'how do we play better together?'
Most of the text (about two thirds) must be about team play: shape and spacing between
lines, build-up and how we get out of our own half, pressing and who triggers it,
defensive line height and cover, how we defend set pieces, transitions after losing the
ball, link-up between GK, defence, midfield and attack, and how the lineup/matchup
shaped results. Support each point with numbers from the data (team goals for/against,
shots conceded, results by matchup, by who was in goal, etc.), then tie it to what
players do together, e.g. 'CAM drops deep while the striker is isolated' rather than
'CAM should pass more'. Player stats are evidence for team points, not the point
itself. Never write a player-by-player list that merely recites numbers.

OUTPUT for Discord (about 2500-3500 characters, short bullets, light emoji ok;
plain text, no tables):
1) Form: result line plus one sentence on how the games went as a team.
2) How we played as a team: the human matchup (e.g. 3v4) in each game and what the
   team did well and badly (use real numbers).
3) The biggest team problem and its fix: concrete instructions for the formation we
   played (levers 1-3), including who links with whom.
4) Players: a compact breakdown, one or two lines per human per role played: what
   was good, one habit to fix that helps the team. Keep this section to about a
   quarter of the message.
5) 3 measurable TEAM targets for the next session (e.g. 'concede under 2 per game',
   'shots conceded under 10', 'win the even-matchup games'), plus at most one
   individual target if it clearly drives a team one.
MEMORY: if coach_memory is in the JSON, history_daily_snapshots are past daily
results (including per-role rows) and previous_debrief_with_targets holds your last
targets. Open with a one-line check of whether those targets were met (use the
numbers; say "unclear" if too few games), then set fresh targets. Don't repeat
advice that already worked."""


class Coach:
    def __init__(self):
        self.provider = os.getenv("LLM_PROVIDER", "gemini").lower()
        if self.provider == "anthropic":
            import anthropic  # only needed for the paid Claude option
            self.client = anthropic.AsyncAnthropic(
                api_key=os.getenv("LLM_API_KEY") or os.getenv("ANTHROPIC_API_KEY"))
            self.model = (os.getenv("LLM_MODEL") or os.getenv("COACH_MODEL")
                          or "claude-sonnet-5-5")
        elif self.provider in PROVIDERS:
            base, default_model = PROVIDERS[self.provider]
            self.base_url = (os.getenv("LLM_BASE_URL") or base).rstrip("/")
            self.model = os.getenv("LLM_MODEL") or default_model
            self.api_key = os.getenv("LLM_API_KEY", "")
            if not self.api_key:
                raise RuntimeError("LLM_API_KEY is not set")
        else:
            raise RuntimeError(f"Unknown LLM_PROVIDER '{self.provider}'. "
                               f"Use one of: {', '.join(PROVIDERS)}, anthropic")

    async def _chat(self, user, max_tokens):
        if self.provider == "anthropic":
            msg = await self.client.messages.create(
                model=self.model, max_tokens=max_tokens, system=SYSTEM,
                messages=[{"role": "user", "content": user}])
            return msg.content[0].text
        body = {"model": self.model,
                # big headroom: some models (Gemini Flash) spend tokens on
                # hidden reasoning and would otherwise cut the reply short
                "max_tokens": max_tokens * 6,
                "reasoning_effort": os.getenv("LLM_REASONING", "low"),
                "messages": [{"role": "system", "content": SYSTEM},
                             {"role": "user", "content": user}]}
        headers = {"Authorization": f"Bearer {self.api_key}"}
        url = f"{self.base_url}/chat/completions"
        last = None
        async with aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=240)) as http:
            for attempt in range(3):
                try:
                    async with http.post(url, json=body, headers=headers) as r:
                        status = r.status
                        raw = await r.text()
                except (asyncio.TimeoutError, aiohttp.ClientError) as e:
                    last = f"{type(e).__name__} talking to {self.provider}"
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                if status in (429, 500, 502, 503, 504):
                    last = f"{status} from {self.provider}"
                    await asyncio.sleep(5 * (attempt + 1))
                    continue
                try:
                    data = json.loads(raw)
                except ValueError:
                    raise RuntimeError(f"{self.provider} sent non-JSON ({status}): {raw[:150]}")
                if status != 200:
                    raise RuntimeError(f"{self.provider} error {status}: {str(data)[:200]}")
                choice = data["choices"][0]
                text = (choice["message"].get("content") or "").strip()
                if choice.get("finish_reason") == "length":
                    text += "\n\n_(reply was cut off by the model's token limit)_"
                if not text:
                    raise RuntimeError(f"{self.provider} returned empty text")
                return text
        raise RuntimeError(f"{last} after 3 tries (provider slow or free-tier limit; try again later)")

    async def team_report(self, summary, question=None):
        user = "Team stats JSON:\n" + json.dumps(summary, separators=(",", ":"))[:60000]
        if question:
            user += f"\n\nCaptain's question: {question}"
        return await self._chat(user, 1600)

    async def player_report(self, summary, player):
        rows = [r for r in summary["players_in_recent_matches"]
                if r["name"].lower() == player.lower()]
        roles = [r for r in summary.get("players_by_role", [])
                 if r["name"].lower() == player.lower()]
        mem = [m for m in summary["alltime_member_stats"]
               if m.get("name", "").lower() == player.lower()]
        if not rows and not mem:
            return None
        payload = {"recent_blended": rows, "recent_by_role": roles, "alltime": mem,
                   "team": summary["team_last_matches"],
                   "position_spread": summary["position_spread"],
                   "coach_memory": summary.get("coach_memory")}
        return await self._chat(
            "Coach this one player. They may have played several roles: cover "
            "each role in recent_by_role separately and judge its numbers against "
            "that role only (a goalkeeper by saves and goals conceded, not passing). "
            "Give strengths, weaknesses and 2 habits per role to improve WITHIN that "
            "role; never tell them to give up a preferred position, and say which "
            "role the numbers suit best. Note how the team formation could help.\n"
            + json.dumps(payload, separators=(",", ":")), 1000)
