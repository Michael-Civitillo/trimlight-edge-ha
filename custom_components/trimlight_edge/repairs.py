"""Repairs for Trimlight Edge.

One issue can be fixed from the repairs page: the folder of the integration's
1.x versions, which HACS leaves behind when it installs 2.0.0. See
``takeover.py`` for why it is there and when the issue is raised.
"""

from __future__ import annotations

from typing import Any

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult

from .takeover import (
    async_check_legacy_folder,
    async_legacy_entries,
    async_legacy_folder,
    delete_legacy_folder,
)


class LegacyFolderRepairFlow(RepairsFlow):
    """Delete the folder of the 1.x versions once the user confirms."""

    async def async_step_init(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Start with the confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> FlowResult:
        """Say which folder goes, and delete it on submit."""
        # The issue is raised when nothing is left on the old version, and it
        # can sit on the repairs page for a long time after. An account set
        # up with the old version since then is run from this folder.
        if async_legacy_entries(self.hass):
            await async_check_legacy_folder(self.hass)
            return self.async_abort(reason="still_in_use")

        # Looked up each time: what is deleted is the folder that is there
        # when the user confirms, and not what an issue once recorded.
        folder = await async_legacy_folder(self.hass)
        if folder is None:
            # Already deleted by hand. There is nothing left to do.
            return self.async_create_entry(data={})

        errors: dict[str, str] = {}
        if user_input is not None:
            if await self.hass.async_add_executor_job(delete_legacy_folder, folder):
                return self.async_create_entry(data={})
            errors["base"] = "cannot_delete"

        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={"folder": str(folder)},
            errors=errors,
        )


async def async_create_fix_flow(
    hass: HomeAssistant, issue_id: str, data: dict[str, Any] | None
) -> RepairsFlow:
    """Create the flow for the one fixable issue this integration raises."""
    return LegacyFolderRepairFlow()
