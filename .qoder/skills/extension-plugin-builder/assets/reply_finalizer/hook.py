from app.tenant_plugins.sdk import Pass, Reject

SENSITIVE_WORDS = ("机密", "内部资料")


async def check(ctx):
    for word in SENSITIVE_WORDS:
        if word in ctx.draft_reply:
            return Reject("LEAK_GUARD", "回复包含不允许输出的内容")
    return Pass()