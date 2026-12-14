"""Fix flows for this integration's Repairs.

Discovered by name: Home Assistant looks for `repairs.async_create_fix_flow` in
the integration whenever an issue it raised is marked `is_fixable`.

One issue is fixable, and everything here exists for it. See `ca_repairs`.
"""

from __future__ import annotations

import logging

from homeassistant.components.repairs import RepairsFlow, RepairsFlowResult
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
import probatio as vol
from span_panel_api import ca_fingerprint
from span_panel_api.exceptions import (
    SpanPanelAPIError,
    SpanPanelConnectionError,
    SpanPanelTimeoutError,
    SpanPanelValidationError,
)

from .config_flow_validation import (
    LeafVerdict,
    as_port,
    async_fetch_panel_ca,
    async_panel_leaf_host,
    pem_fingerprint_or_reason,
)
from .const import (
    CONF_EBUS_BROKER_PORT,
    CONF_HTTP_PORT,
    CONF_PANEL_CA_PEM,
    DEFAULT_MQTTS_PORT,
    DOMAIN,
    PANEL_CA_PENDING,
)
from .entry_issues import EntryIssue
from .entry_reloads import async_request_reload
from .naming import panel_label

_LOGGER = logging.getLogger(__name__)


class PanelCAChangedRepairFlow(RepairsFlow):
    """Re-pin a panel's CA, but only on an explicit human acceptance.

    The fingerprint is taken from a *fresh* fetch rather than from the issue's
    stored one. The two should agree, and if they do not the panel has changed
    its CA twice — at which point the value the user is being asked to accept
    has to be the one that will actually be stored, not a record of an earlier
    observation. Accepting a fingerprint and pinning a different certificate
    would make the confirmation meaningless.

    That fresh fetch has to earn its place in the dialog: it is plaintext and
    unauthenticated, so it is checked against the certificate the panel serves
    before any fingerprint is shown. Everything this flow asks of the user rests
    on the value being the panel's own.
    """

    def __init__(self, entry_id: str) -> None:
        """Hold the entry this flow re-pins."""
        self._entry_id = entry_id
        self._ca_pem: str | None = None

    async def async_step_init(self, user_input: dict[str, str] | None = None) -> RepairsFlowResult:
        """Start at the confirmation."""
        return await self.async_step_confirm()

    async def async_step_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> RepairsFlowResult:
        """Show the CA the panel is advertising now, and re-pin it if accepted."""
        entry = self.hass.config_entries.async_get_entry(self._entry_id)
        if entry is None:
            return self.async_abort(reason="entry_gone")

        if user_input is not None and self._ca_pem is not None:
            data = dict(entry.data)
            data[CONF_PANEL_CA_PEM] = self._ca_pem
            data.pop(PANEL_CA_PENDING, None)
            self.hass.config_entries.async_update_entry(entry, data=data)
            _LOGGER.warning(
                "Re-pinned the CA for SPAN panel %s to %s on explicit confirmation",
                entry.title,
                ca_fingerprint(self._ca_pem),
            )
            # The issue is cleared by the fix flow completing; the reload is what
            # puts the new anchor into a live transport. Asked for rather than
            # awaited, so it starts after the flow has finished and the issue is
            # gone: an issue that reload raises again then stands, where an awaited
            # one was deleted straight after.
            async_request_reload(self.hass, entry.entry_id)
            return self.async_create_entry(data={})

        host = str(entry.data.get(CONF_HOST, ""))
        # Cleared before the fetch, not after: nothing accepted on an earlier
        # pass through this step may survive into a pass that refuses.
        self._ca_pem = None
        try:
            ca_pem = await async_fetch_panel_ca(
                self.hass, host, http_port=as_port(entry.data.get(CONF_HTTP_PORT), 80)
            )
            fingerprint = ca_fingerprint(ca_pem)
        except (
            SpanPanelAPIError,
            SpanPanelConnectionError,
            SpanPanelTimeoutError,
            SpanPanelValidationError,
        ) as err:
            _LOGGER.warning("Could not re-read the CA from panel %s: %s", host, err)
            return self.async_abort(reason="ca_unreadable")

        # The fetch is plaintext and unauthenticated, so whatever answered it
        # decides what this dialog would ask the user to trust. A CA that signs
        # nothing the panel serves cannot be the panel's, and its fingerprint is
        # not one to put in front of a person as the panel's own -- accepting it
        # would replace a working pin with one that can never connect.
        #
        # Checked on the broker's port, because that is the connection the pin
        # anchors and the one this repair exists to restore. Verifying somewhere
        # else would be answering a question nobody asked.
        mqtts_port = as_port(entry.data.get(CONF_EBUS_BROKER_PORT), DEFAULT_MQTTS_PORT)
        choice = await async_panel_leaf_host(self.hass, host, mqtts_port, ca_pem)
        if choice.verdict is LeafVerdict.UNREACHABLE:
            # No certificate was presented, so none failed: this is a broker
            # port that no TLS connection could be made to, not a CA that signs
            # nothing the panel serves, and saying otherwise would accuse the
            # network of interception over a port that is down or not TLS.
            _LOGGER.warning(
                "No TLS connection could be made to SPAN panel %s's broker at %s:%s, so the "
                "CA it published (SHA-256 %s) could not be checked against the certificate "
                "it serves and has not been offered. The pin in place is SHA-256 %s and has "
                "not been touched",
                entry.title,
                host,
                mqtts_port,
                fingerprint,
                pem_fingerprint_or_reason(entry.data.get(CONF_PANEL_CA_PEM)),
            )
            return self.async_abort(
                reason="broker_port_unreachable",
                description_placeholders={"broker_port": str(mqtts_port)},
            )
        if choice.verdict is not LeafVerdict.TRUSTED:
            _LOGGER.warning(
                "SPAN panel %s published a CA (SHA-256 %s) that does not sign the "
                "certificate served by its broker at %s:%s; refusing to offer it. The "
                "pin in place is SHA-256 %s and has not been touched",
                entry.title,
                fingerprint,
                host,
                mqtts_port,
                pem_fingerprint_or_reason(entry.data.get(CONF_PANEL_CA_PEM)),
            )
            return self.async_abort(reason="ca_leaf_mismatch")

        self._ca_pem = ca_pem
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "panel": panel_label(self.hass, entry),
                "fingerprint": fingerprint,
            },
        )


async def async_create_fix_flow(
    hass: HomeAssistant,
    issue_id: str,
    data: dict[str, str | int | float | None] | None,
) -> RepairsFlow:
    """Return the flow that fixes `issue_id`."""
    if issue_id.startswith(EntryIssue.CA_CHANGED):
        entry_id = issue_id.removeprefix(EntryIssue.CA_CHANGED)
        return PanelCAChangedRepairFlow(entry_id)
    if issue_id.startswith(EntryIssue.CA_UNUSABLE):
        # The same flow on purpose: an unreadable stored anchor and a rotated CA
        # end in the same place — fetch what the panel advertises, check it
        # signs the panel's own certificate, and pin it only on a person's
        # explicit acceptance of the fingerprint. Only the story the issue tells
        # differs, and that lives in its own translation.
        entry_id = issue_id.removeprefix(EntryIssue.CA_UNUSABLE)
        return PanelCAChangedRepairFlow(entry_id)
    raise ValueError(f"{DOMAIN} raised no fixable issue with id {issue_id}")
