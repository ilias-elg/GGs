"""
Roblox tools the assistant can call: the Shattered Balance build calculator,
a Roblox profile lookup and a read-only Roblox API query.
"""

from bob.tools.build_calc import calculate_stats

# ---------------------------------------------------------------------------
# Tool schemas (OpenAI / Groq function-calling format)
# ---------------------------------------------------------------------------

ROBLOX_SCHEMAS: list[dict] = [
    {
        "type": "function",
        "function": {
            "name": "calculate_build_stats",
            "description": (
                "Calculates exact Fire damage, speed, range, and duration stats for a "
                "character build based on their Strength stat. Use this to help users "
                "theory-craft and optimize builds in The Shattered Balance."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "strength": {
                        "type": "integer",
                        "description": "The allocated Strength stat of the build.",
                    }
                },
                "required": ["strength"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "analyze_roblox_user",
            "description": (
                "Fetches comprehensive data for a specific Roblox user directly from Roblox APIs. "
                "Returns account creation date, friends count, followers count, group memberships, "
                "description, and whether they are banned. "
                "Use this tool to investigate specific users, verify identities, or check if an account is an alt."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "username": {
                        "type": "string",
                        "description": "The exact Roblox username to investigate.",
                    }
                },
                "required": ["username"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "query_roblox_api",
            "description": (
                "Make a raw HTTP request to any Roblox API endpoint (e.g., users.roblox.com, groups.roblox.com). "
                "Use this for dynamic lookups that aren't covered by other tools, such as searching for a user by name, "
                "checking catalog items, fetching game badges, etc."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {
                        "type": "string",
                        "description": "The full Roblox API URL.",
                    },
                    "method": {
                        "type": "string",
                        "description": "HTTP Method: 'GET' or 'POST' (default 'GET').",
                        "enum": ["GET", "POST"]
                    },
                    "json_payload": {
                        "type": "object",
                        "description": "Optional JSON payload for POST requests.",
                    }
                },
                "required": ["url"],
            },
        },
    },
]

ROBLOX_TOOL_NAMES = {s["function"]["name"] for s in ROBLOX_SCHEMAS}


async def execute_roblox_tool(name: str, args: dict, ctx: dict | None = None) -> dict:
    """Dispatch a Roblox tool call."""
    try:
        if name == "calculate_build_stats":
            return calculate_stats(int(args.get("strength", 0)))
        elif name == "analyze_roblox_user":
            return await _analyze_roblox_user(args.get("username", ""))
        elif name == "query_roblox_api":
            return await _query_roblox_api(args.get("url", ""), args.get("method", "GET"), args.get("json_payload", None))
        else:
            return {"error": f"Unknown Roblox tool: {name}"}
    except Exception as e:
        return {"error": str(e)}


# ---------------------------------------------------------------------------
# Implementations
# ---------------------------------------------------------------------------


async def _analyze_roblox_user(username: str) -> dict:
    import aiohttp
    import asyncio
    if not username:
        return {"error": "Username is required"}
    
    async with aiohttp.ClientSession() as session:
        # 1. Resolve username to user ID
        async with session.post("https://users.roblox.com/v1/usernames/users", json={"usernames": [username]}) as resp:
            data = await resp.json()
            if not data.get("data"):
                return {"error": f"Roblox user '{username}' does not exist."}
            user_info = data["data"][0]
            user_id = user_info["id"]
            display_name = user_info["displayName"]
            
        # 2. Fetch all details concurrently
        async def fetch(url):
            async with session.get(url) as r:
                return await r.json() if r.status == 200 else None

        info, friends, followers, followings, groups = await asyncio.gather(
            fetch(f"https://users.roblox.com/v1/users/{user_id}"),
            fetch(f"https://friends.roblox.com/v1/users/{user_id}/friends/count"),
            fetch(f"https://friends.roblox.com/v1/users/{user_id}/followers/count"),
            fetch(f"https://friends.roblox.com/v1/users/{user_id}/followings/count"),
            fetch(f"https://groups.roblox.com/v1/users/{user_id}/groups/roles")
        )

        result = {
            "user_id": user_id,
            "username": username,
            "display_name": display_name,
            "profile_url": f"https://www.roblox.com/users/{user_id}/profile",
        }
        
        if info:
            result["created_at"] = info.get("created")
            result["description"] = info.get("description")
            result["is_banned"] = info.get("isBanned")
            
        if friends: result["friends_count"] = friends.get("count")
        if followers: result["followers_count"] = followers.get("count")
        if followings: result["followings_count"] = followings.get("count")
        
        if groups and "data" in groups:
            result["group_count"] = len(groups["data"])
            result["groups"] = [g["group"]["name"] for g in groups["data"]]
            
        return result


# ---------------------------------------------------------------------------
# Generic Roblox API Query Tool
# ---------------------------------------------------------------------------

async def _query_roblox_api(url: str, method: str = "GET", json_payload: dict = None) -> dict:
    import aiohttp
    
    if not url.startswith("https://") or "roblox.com" not in url:
        return {"error": "Invalid URL. Must be a valid roblox.com HTTPS endpoint."}
        
    try:
        async with aiohttp.ClientSession() as session:
            if method.upper() == "POST":
                async with session.post(url, json=json_payload, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if "application/json" in resp.headers.get("Content-Type", ""):
                        return {"status": resp.status, "data": await resp.json()}
                    else:
                        return {"status": resp.status, "text": await resp.text()}
            else:
                async with session.get(url, timeout=aiohttp.ClientTimeout(total=10)) as resp:
                    if "application/json" in resp.headers.get("Content-Type", ""):
                        return {"status": resp.status, "data": await resp.json()}
                    else:
                        return {"status": resp.status, "text": await resp.text()}
    except Exception as e:
        return {"error": str(e)}
