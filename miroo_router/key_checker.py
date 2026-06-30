"""
Miroo Key Checker — validate API key & check credit/quota live
Usage: python -m miroo_router.key_checker <base_url> <api_key>
"""
from __future__ import annotations
import asyncio
import httpx

async def check_key(base_url: str, api_key: str, timeout: int = 30) -> dict:
    url = f"{base_url.rstrip('/')}/models"
    start = asyncio.get_event_loop().time()
    result = {
        "valid": False, "status": "unknown", "latency_ms": 0,
        "models_available": 0, "credit_remaining": None,
        "rate_limit": None, "error": None,
    }
    try:
        async with httpx.AsyncClient(timeout=timeout) as client:
            r = await client.get(url, headers={"Authorization": f"Bearer {api_key}"})
            latency = (asyncio.get_event_loop().time() - start) * 1000
            result["latency_ms"] = round(latency, 2)
            if r.status_code == 200:
                result["valid"] = True
                result["status"] = "active"
                data = r.json()
                models = data.get("data", data if isinstance(data, list) else [])
                result["models_available"] = len(models)
                result["credit_remaining"] = r.headers.get("x-ratelimit-remaining-tokens")
                result["rate_limit"] = r.headers.get("x-ratelimit-limit-tokens")
            elif r.status_code == 401:
                result["status"] = "invalid_key"
                result["error"] = "API key rejected (401)"
            elif r.status_code == 429:
                result["status"] = "rate_limited"
                result["error"] = "Rate limited (429)"
            else:
                result["status"] = f"http_{r.status_code}"
                result["error"] = r.text[:200]
    except Exception as exc:
        result["status"] = "error"
        result["error"] = str(exc)
    return result

async def check_provider_keys(name: str, base_url: str, keys: list[str]) -> dict:
    results = await asyncio.gather(*[check_key(base_url, k) for k in keys], return_exceptions=True)
    valid = sum(1 for r in results if isinstance(r, dict) and r.get("valid"))
    banned = sum(1 for r in results if isinstance(r, dict) and r.get("status") in ("invalid_key", "rate_limited", "error"))
    return {
        "provider": name, "total_keys": len(keys),
        "valid_keys": valid, "problem_keys": banned,
        "details": [r if not isinstance(r, Exception) else {"error": str(r)} for r in results],
    }

if __name__ == "__main__":
    import sys, json
    if len(sys.argv) < 3:
        print("Usage: python -m miroo_router.key_checker <base_url> <api_key>")
        sys.exit(1)
    print(json.dumps(asyncio.run(check_key(sys.argv[1], sys.argv[2])), indent=2))
