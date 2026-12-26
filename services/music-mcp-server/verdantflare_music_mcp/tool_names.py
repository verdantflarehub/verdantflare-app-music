"""Public music names. Task storage and executor keys remain stable across upgrades."""
from __future__ import annotations

import asyncio
import logging
import re
from typing import Any

from mcp.server.mcpserver import MCPServer

from .access import CURRENT, standalone
from .track_bindings import FIXED_INPUTS, check_media_arguments, resolve_arguments
from .budget import removed_field, unsupported
from .results import structured_result

LEGACY_NAMES = (
    "duet.instrumental", "duet.plan", "duet.preview", "duet.vocal",
    "lyrics.align", "mix.master", "mix.render", "stems.separate",
    "voice.convert", "voice.prepare", "voice.process", "voice.train",
    "voice.tune", "workflow.preflight",
)
PUBLIC = {name: "music." + name for name in LEGACY_NAMES}
EXECUTOR = {public: old for old, public in PUBLIC.items()}
AUDIO_IMPORT = "asset.import"
_REFERENCE = re.compile(r"(?<![\w.])(" + "|".join(map(re.escape, LEGACY_NAMES)) + r")(?![\w.])")
_log = logging.getLogger(__name__)


def public_description(description: str) -> str:
    return _REFERENCE.sub(lambda match: PUBLIC[match.group()], description)


class MusicServer(MCPServer):
    resolve_audio = None
    public_validators = None

    async def list_tools(self):
        tools = await super().list_tools()
        return [
            tool.model_copy(update={
                "name": PUBLIC.get(tool.name, tool.name),
                "description": public_description(tool.description or ""),
            })
            for tool in tools if tool.name != AUDIO_IMPORT
        ]

    async def call_tool(self, name: str, arguments: dict[str, Any], context=None):
        # Resolve aliases once. Never retry on a handler error.
        field = removed_field(arguments)
        if field:
            return structured_result(unsupported(field)).model_copy(update={"is_error": True})
        operation = EXECUTOR.get(name, name)
        if operation == "music.budget":
            # Reject misplaced media fields before the execution-only track resolver.
            if set(arguments) != {"tool", "arguments"}:
                return structured_result({"error": {"code": "invalid_argument", "field": "parameters"}}).model_copy(
                    update={"is_error": True})
            return await super().call_tool(operation, arguments, context)
        if operation in PUBLIC or operation == AUDIO_IMPORT:
            _log.info("music_call requested=%s canonical=%s operation=%s",
                      name, PUBLIC.get(operation, operation), operation)
        if operation == AUDIO_IMPORT:
            raise ValueError("use music.audio.bind with an authorized fixed ID")
        if CURRENT.get() is not None or not standalone():
            public = PUBLIC.get(operation, operation)
            validator = self.public_validators.get(public) if self.public_validators else None
            if validator is None or not validator.is_valid(arguments):
                raise ValueError("invalid music arguments")
            check_media_arguments(public, arguments)
            bindings = {}
            arguments = await asyncio.to_thread(resolve_arguments, arguments, self.resolve_audio, bindings)
            token = FIXED_INPUTS.set(bindings)
            try:
                return await super().call_tool(operation, arguments, context)
            finally:
                FIXED_INPUTS.reset(token)
        return await super().call_tool(operation, arguments, context)
