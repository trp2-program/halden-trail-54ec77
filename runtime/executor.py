import asyncio
import hashlib

from runtime.contract import Action
from runtime.world import WorldError, transient, wait_for


class ServiceUnavailable(Exception):
    pass


def idempotency_key(product_id: str, tool: str, parts: list[str]) -> str:
    """Derived from business facts only, never request_id or version (D11)."""
    raw = "|".join([product_id, tool, *parts])
    return hashlib.sha256(raw.encode()).hexdigest()[:40]


class Services:
    """World services with retries; `read` refuses tools that change something."""

    def __init__(self, world, product_id: str, retries: int = 6, backoff_s: float = 1.0):
        self.world = world
        self.product_id = product_id
        self.retries = retries
        self.backoff_s = backoff_s
        self._mutating: set[str] | None = None

    async def mutating_tools(self) -> set[str]:
        if self._mutating is None:
            tools = await self._patiently(self.world.list_tools)
            self._mutating = {
                t["name"]
                for t in tools
                if "idempotency_key" in t.get("inputSchema", {}).get("properties", {})
            }
        return self._mutating

    async def _call(self, tool: str, args: dict) -> dict:
        async def once():
            result = await self.world.call(tool, **args)
            if result.get("error"):
                raise WorldError(f"{tool}: {result['error']}")
            return result

        return await self._patiently(once)

    async def _patiently(self, attempt):
        delay = self.backoff_s
        for left in range(self.retries, -1, -1):
            try:
                return await attempt()
            except (WorldError, OSError) as e:
                if not left or not transient(e):
                    raise
                await asyncio.sleep(wait_for(delay, e))
                delay = min(delay * 2, 8)
        raise ServiceUnavailable

    async def read(self, tool: str, **args) -> dict:
        if tool in await self.mutating_tools():
            raise PermissionError(f"{tool} changes something; a module may only read while fetching")
        return await self._call(tool, args)

    async def act(self, action: Action) -> dict:
        args = dict(action.args)
        if action.key is not None:
            args["idempotency_key"] = idempotency_key(self.product_id, action.tool, action.key)
        return await self._call(action.tool, args)

    async def run(self, actions: list[Action]) -> list[dict]:
        results = []
        for action in actions:
            try:
                results.append(await self.act(action))
            except WorldError as e:
                if not action.else_actions or not any(code in str(e) for code in action.else_on):
                    raise
                results += await self.run(action.else_actions)
        return results
