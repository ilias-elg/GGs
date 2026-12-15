# LLM-in-the-loop conversation simulation

`tests/sim_triggers.py` checks the deterministic parts (who he answers, insult detection, tool offering).

For the model's *behaviour*, agents play the bot from its real system prompt and grade themselves:
1. Write the current prompt: `python -c "from bob.conversation import context; from bob.features.fire_nation import roast; print(context._BASE_SYSTEM + chr(10)*2 + roast.ROAST_RULES)" > bot_system_prompt.txt`
2. Give each agent `brief.md` (or `brief_round2.md` to replay the weak rows) plus a focus: roast, heckle, rules, tools, multiuser, genius.
3. Read their tables and proposed prompt edits.

Round 1 (216 scenarios) and round 2 (about 170) were run on 2026-12-15. This is a simulation with Claude playing the bot, not a run of the live Gemini or Groq model, so spot-check live with `AI_FORCE_BACKUP=true` as needed.
