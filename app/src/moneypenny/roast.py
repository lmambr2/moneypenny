"""Community fun: cringe-reel quote capture (respecting opt-out) & Colonel Moneypenny roasts."""

from __future__ import annotations

import random

from moneypenny.brain import LlmClient
from moneypenny.config import RoastSettings
from moneypenny.db.store import Database


def score_quote(text: str) -> tuple[int, str]:
    """Score captured quotes heuristically so the sharpest ones surface first."""
    score = 0
    reasons: list[str] = []
    cleaned = text.strip()
    if "?" in cleaned or "!" in cleaned:
        score += 1
        reasons.append("emphatic")
    if len(cleaned) >= 40:
        score += 1
        reasons.append("quotable-length")
    if any(
        w in cleaned.lower()
        for w in ("oops", "forgot", "crash", "exploded", "accident", "blame", "swear", "trust me", "watch this")
    ):
        score += 3
        reasons.append("self-own")
    if any(ch.isdigit() for ch in cleaned):
        score += 1
        reasons.append("specific-claim")
    return score, ",".join(reasons) or "standard"


class RoastService:
    def __init__(self, db: Database, settings: RoastSettings, llm: LlmClient) -> None:
        self.db = db
        self.settings = settings
        self.llm = llm

    def maybe_capture(self, user_uid: str, user_name: str, text: str) -> bool:
        if not self.settings.enabled or not self.settings.capture_quotes:
            return False
        if not user_uid or self.db.is_roast_opted_out(user_uid):
            return False
        cleaned = text.strip()
        if len(cleaned) < 12 or cleaned.startswith("!"):
            return False
        score, reason = score_quote(cleaned)
        self.db.add_roast_quote(
            user_uid,
            user_name,
            cleaned[:300],
            score=score,
            reason=reason,
            max_per_user=self.settings.max_quotes_per_user,
        )
        return True

    def status_summary(self) -> dict[str, str]:
        return {
            "total_roasts": self.db.get_roast_meta("total_roasts", "0"),
            "last_target": self.db.get_roast_meta("last_target", ""),
            "quote_count": str(len(self.db.get_roast_quotes(None, limit=1000))),
        }

    def _record_delivery(self, target_name: str) -> None:
        raw_total = self.db.get_roast_meta("total_roasts", "0")
        try:
            total = int(raw_total) + 1
        except ValueError:
            total = 1
        self.db.set_roast_meta("total_roasts", str(total))
        self.db.set_roast_meta("last_target", target_name)

    async def roast_target(self, target_query: str) -> str:
        if not self.settings.enabled:
            return "Roast module is disabled."
        quotes = self.db.get_roast_quotes(target_query or None, limit=8)
        if not quotes:
            return f"No logged quotes on file for `{target_query or 'anyone'}` yet."
        sample = quotes[:5]
        # Respect opt-out on target UID
        if self.db.is_roast_opted_out(sample[0]["user_uid"]):
            return f"{sample[0]['user_name']} has opted out of roasts."

        bullet_list = "\n".join(f'- "{q["text"]}"' for q in sample)
        target_name = sample[0]["user_name"]
        if self.llm.settings.enabled:
            style = self.settings.style_prompt.strip() or (
                "Deliver a sharp, dry, 2-sentence military-officer roast referencing one of "
                "their actual TeamSpeak quotes below."
            )
            prompt = f"Target: {target_name}\n{style}\nQuotes:\n{bullet_list}"
            reply = await self.llm.chat(prompt, session_key=f"roast:{target_name}", fresh=True)
            if not reply.startswith("Unable to reach LLM"):
                self._record_delivery(target_name)
                return reply

        picked = random.choice(sample)
        self._record_delivery(target_name)
        return f'For the record, {target_name} actually said: "{picked["text"]}" — bold strategy.'
