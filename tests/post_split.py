"""Run: DISCORD_TOKEN=x GROQ_API_KEY=x python tests/post_split.py"""
import os, sys
os.environ.setdefault("DISCORD_TOKEN", "x"); os.environ.setdefault("GROQ_API_KEY", "x")
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from bob.features.fire_nation.commands.post import split_message

short = "# Welcome\n**What?**\n```\ncode\n```\n- a\n- b"
assert split_message(short) == [short], split_message(short)
long = "# T\n```\n" + "\n".join(f"line {i}" for i in range(600)) + "\n```\nend"
parts = split_message(long)
assert len(parts) > 1 and all(len(p) <= 2000 for p in parts)
assert all(p.count("```") % 2 == 0 for p in parts), "unbalanced fences"
assert "".join(parts).count("line 599") == 1 and parts[-1].endswith("end")
one = split_message("x" * 5000)
assert all(len(p) <= 2000 for p in one) and sum(len(p) for p in one) == 5000
print("ok", len(parts), "parts")
