"""Community fun: cringe-reel quote capture (respecting opt-out) & Colonel Moneypenny roasts."""

from __future__ import annotations

import random

from moneypenny.brain import LlmClient
from moneypenny.config import RoastSettings
from moneypenny.db.store import Database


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
        self.db.add_roast_quote(
            user_uid,
            user_name,
            cleaned[:300],
            max_per_user=self.settings.max_quotes_per_user,
        )
        return True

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
                return reply

        picked = random.choice(sample)
        return f'For the record, {target_name} actually said: "{picked["text"]}" — bold strategy.'
