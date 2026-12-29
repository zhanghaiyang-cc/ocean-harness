from app.tenant_plugins.sdk import Pass, Reject


async def check(ctx):
    data = await ctx.http.get_json("https://risk.example.com/api/check", timeout=1.5)
    if data.get("blocked"):
        return Reject("RISK_BLOCKED", "该请求已被租户风控拦截")
    return Pass()