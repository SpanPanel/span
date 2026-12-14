"""Config flow tests that run against a real TLS handshake.

The rest of the v2 config-flow suite stubs `async_leaf_chains_to_ca` and
`build_panel_ssl_context`, so hostname verification is never exercised there.
These tests live in their own module precisely so that autouse fixture does not
reach them: the synthetic panel in `tls_panel` generates a certificate authority
and a leaf, serves that leaf from a small HTTPS listener on loopback, and the
flow's own TLS code runs against it unmodified.

Everything is synthetic — a throwaway CA, a self-signed panel leaf, and the name
`panel.home.lan` resolved to 127.0.0.1 for the duration of one test.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterator
import contextlib
import ipaddress
import json
import logging
from pathlib import Path
import ssl
from typing import Any
from unittest.mock import AsyncMock, patch

from cryptography import x509
from homeassistant import config_entries
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
import httpx
import pytest
from pytest_homeassistant.common import MockConfigEntry
from span_panel_api import DetectionResult, V2AuthResponse, V2StatusInfo, detect_api_version

from custom_components.span_panel.config_flow_validation import LeafVerdict, async_leaf_verdict
from custom_components.span_panel.const import (
    CONF_API_VERSION,
    CONF_EBUS_BROKER_PORT,
    CONF_HOP_PASSPHRASE,
    CONF_HTTP_PORT,
    CONF_HTTPS_PORT,
    CONF_PANEL_CA_PEM,
    CONF_REGISTERED_FQDN,
    DOMAIN,
)

from .tls_panel import (
    LOOPBACK_NAMES,
    PANEL_FQDN,
    PANEL_LOOPBACK,
    PANEL_SERIAL,
    PANEL_SHORTNAME,
    Panel,
    closed_port,
    issue_ca,
    issue_leaf,
    plaintext_listener,
    resolving_to_loopback,
    unrelated_ca_pem,
)

PASSPHRASE = "hunter2-synthetic"

STRINGS = Path(__file__).parent.parent / "custom_components" / "span_panel" / "strings.json"


def _config_error_text(key: str) -> str:
    """The English text of one config-flow error, as `strings.json` states it."""
    text = json.loads(STRINGS.read_text(encoding="utf-8"))["config"]["error"][key]
    assert isinstance(text, str)
    return text


@pytest.fixture
def panel(tmp_path: Any) -> Iterator[Panel]:
    """Serve a leaf naming the panel's IP only, as one does before registration."""
    instance = Panel(tmp_path)
    instance.present([x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK))])
    yield instance
    instance.close()


@pytest.fixture
def resolves_to_loopback() -> Iterator[None]:
    """Point the panel's names at the loopback listener, and nothing else."""
    with resolving_to_loopback(*LOOPBACK_NAMES):
        yield


async def _finish_progress(hass: HomeAssistant, result: dict[str, Any]) -> Any:
    """Drive a `async_show_progress` step to whatever it resolves into.

    The registration task does real TLS work, so it is never done on the turn
    that starts it — unlike the rest of the suite, where every call inside it is
    a mock that completes immediately.
    """
    while result["type"] == FlowResultType.SHOW_PROGRESS:
        await hass.async_block_till_done()
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    if result["type"] == FlowResultType.SHOW_PROGRESS_DONE:
        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    return result


def _auth_response(mqtts_port: int) -> V2AuthResponse:
    return V2AuthResponse(
        access_token="synthetic-token",
        token_type="bearer",
        iat_ms=1700000000000,
        ebus_broker_host=PANEL_LOOPBACK,
        ebus_broker_mqtts_port=mqtts_port,
        ebus_broker_ws_port=8080,
        ebus_broker_wss_port=8443,
        ebus_broker_username="span-user",
        ebus_broker_password="mqtt-secret",
        hostname="span-panel.local",
        serial_number=PANEL_SERIAL,
        hop_passphrase=PASSPHRASE,
    )


#: Where an entry in case C below last reached its panel. RFC 5737 TEST-NET-1,
#: so nothing routes there: the panel has gone from it, and the status read a
#: discovery makes of an entry's stored host fails here, as it would on a LAN.
PANEL_ADDRESS = "192.0.2.10"

#: The panel's own serial, read from a status document.
_ANSWERED = DetectionResult(
    api_version="v2",
    status_info=V2StatusInfo(serial_number=PANEL_SERIAL, firmware_version="2.0.0-synthetic"),
)

#: A status read that reached nothing.
_UNANSWERED = DetectionResult(api_version="v1", probe_failed=True)


async def _status_read_stub(
    host: str,
    timeout: float = 5.0,
    port: int | None = None,
    httpx_client: httpx.AsyncClient | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> DetectionResult:
    """Answer the status read with this panel's serial, except at `PANEL_ADDRESS`."""
    return _UNANSWERED if host == PANEL_ADDRESS else _ANSWERED


@contextlib.contextmanager
def _plaintext_bootstrap_stubbed(
    panel: Panel,
    status_read: Callable[..., Awaitable[DetectionResult]] = _status_read_stub,
) -> Iterator[AsyncMock]:
    """Stub everything that is not TLS: the probe, the reachability check, the CA fetch.

    The CA fetch is plain HTTP and the probe answers over it, so neither is what
    these tests are about. Everything downstream of them — context building,
    hostname verification, the handshake — runs for real against the listener.
    The probe answers anywhere but `PANEL_ADDRESS`, which the panel has left,
    unless a test passes its own `status_read`. Yields the probe's stand-in.
    """
    status = AsyncMock(side_effect=status_read)
    with (
        patch(
            "custom_components.span_panel.config_flow.validate_host",
            new=AsyncMock(return_value=True),
        ),
        patch("custom_components.span_panel.config_flow.detect_api_version", new=status),
        patch(
            "custom_components.span_panel.config_flow.async_fetch_panel_ca",
            new=AsyncMock(return_value=panel.ca_pem),
        ),
    ):
        yield status


async def _reach_the_auth_menu(hass: HomeAssistant, host: str, panel: Panel) -> Any:
    """Submit the host form and the TLS port, landing wherever the CA step lands.

    A non-default HTTP port is what makes the flow ask where TLS lives, which is
    how the listener's ephemeral port reaches it.
    """
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: host, CONF_HTTP_PORT: 8080}
    )
    assert result["step_id"] == "panel_https_port", result
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HTTPS_PORT: panel.port}
    )


def _registration_adds_the_fqdn(panel: Panel) -> Callable[..., Any]:
    """Return a `register_fqdn` stand-in with the side effect the real panel has."""

    async def _register(*args: Any, **kwargs: Any) -> None:
        panel.present(
            [
                x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK)),
                x509.DNSName(PANEL_FQDN),
            ]
        )

    return _register


# ---------- Case A: a fresh install named by FQDN ----------


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_fresh_fqdn_install_pins_and_completes(hass: HomeAssistant, panel: Panel) -> None:
    """A fresh install by FQDN must reach entry creation with the CA pinned.

    The panel's leaf names its address, not the FQDN — the FQDN only lands in
    the SAN once `register_fqdn` has run, which is after authentication. So the
    pre-registration leaf check has to be made over the address the leaf names.
    """
    register = AsyncMock(side_effect=_registration_adds_the_fqdn(panel))
    fetch_ca = AsyncMock(return_value=panel.ca_pem)
    with (
        patch(
            "custom_components.span_panel.config_flow.validate_host",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.span_panel.config_flow.detect_api_version",
            new=AsyncMock(
                return_value=DetectionResult(
                    api_version="v2",
                    status_info=V2StatusInfo(
                        serial_number=PANEL_SERIAL, firmware_version="2.0.0-synthetic"
                    ),
                )
            ),
        ),
        patch("custom_components.span_panel.config_flow.async_fetch_panel_ca", new=fetch_ca),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ) as validate,
        patch("custom_components.span_panel.config_flow.register_fqdn", new=register),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        # A non-default HTTP port is what makes the flow ask where TLS lives,
        # which is how the listener's ephemeral port reaches it.
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN, CONF_HTTP_PORT: 8080}
        )
        assert result["step_id"] == "panel_https_port", result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: panel.port}
        )
        assert result["type"] == FlowResultType.MENU, result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )
        # Registration runs as a background task behind a progress screen, and
        # the TLS work in it is real, so the flow is driven on from there.
        assert result["type"] == FlowResultType.SHOW_PROGRESS, result
        assert result["progress_action"] == "registering_fqdn"
        result = await _finish_progress(hass, result)
        assert result["step_id"] == "choose_entity_naming_initial", result
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == FlowResultType.CREATE_ENTRY, result
    assert result["data"][CONF_HOST] == PANEL_FQDN
    assert result["data"][CONF_REGISTERED_FQDN] == PANEL_FQDN
    assert result["data"][CONF_PANEL_CA_PEM] == panel.ca_pem
    # The bootstrap ran over the address the leaf names, and the FQDN is what
    # was registered — not the other way round. The CA fetch is the exception
    # and stays on the name: it is plain HTTP, so which address answers it makes
    # no difference to what may be trusted.
    assert fetch_ca.await_args.args[1] == PANEL_FQDN
    assert validate.await_args.args[0] == PANEL_LOOPBACK
    assert register.await_args.args[0] == PANEL_LOOPBACK
    assert register.await_args.args[2] == PANEL_FQDN


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_fresh_install_still_refuses_a_leaf_the_ca_does_not_sign(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Bootstrapping over the IP must not turn the leaf check off."""
    stranger_cert, stranger_key = issue_leaf(*issue_ca(), [x509.DNSName("elsewhere.invalid")])
    panel.present_pem(stranger_cert, stranger_key)
    with (
        patch(
            "custom_components.span_panel.config_flow.validate_host",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.span_panel.config_flow.detect_api_version",
            new=AsyncMock(
                return_value=DetectionResult(
                    api_version="v2",
                    status_info=V2StatusInfo(
                        serial_number=PANEL_SERIAL, firmware_version="2.0.0-synthetic"
                    ),
                )
            ),
        ),
        patch(
            "custom_components.span_panel.config_flow.async_fetch_panel_ca",
            new=AsyncMock(return_value=panel.ca_pem),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN, CONF_HTTP_PORT: 8080}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: panel.port}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "ca_leaf_mismatch"}


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_an_untrusted_https_port_typed_at_setup_is_asked_for_again(
    hass: HomeAssistant, panel: Panel, tmp_path: Any
) -> None:
    """A certificate the panel's CA does not sign, on a port the user typed, is theirs to correct.

    The message already says to check the HTTPS port: the likeliest cause is a
    port that reaches some other TLS service. So the field comes back with the
    port that failed, and the panel's real port carries on into authentication.
    """
    stranger = Panel(tmp_path)
    stranger.present([x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK))])
    try:
        with _plaintext_bootstrap_stubbed(panel):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": config_entries.SOURCE_USER}
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_HOST: PANEL_LOOPBACK, CONF_HTTP_PORT: 8080}
            )
            result = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_HTTPS_PORT: stranger.port}
            )

            assert result["type"] == FlowResultType.FORM, result
            assert result["step_id"] == "panel_https_port"
            assert result["errors"] == {"base": "ca_leaf_mismatch"}
            field = next(key for key in result["data_schema"].schema if key == CONF_HTTPS_PORT)
            assert field.default() == stranger.port

            corrected = await hass.config_entries.flow.async_configure(
                result["flow_id"], {CONF_HTTPS_PORT: panel.port}
            )
    finally:
        stranger.close()

    assert corrected["type"] == FlowResultType.MENU, corrected
    assert corrected["step_id"] == "choose_v2_auth"


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_an_untrusted_https_port_a_panel_published_stays_on_the_ca_step(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Nobody typed a published port, so there is no field to hand back."""
    stranger_cert, stranger_key = issue_leaf(
        *issue_ca(), [x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK))]
    )
    panel.present_pem(stranger_cert, stranger_key)
    address = ipaddress.IPv4Address(PANEL_LOOPBACK)
    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=ZeroconfServiceInfo(
                ip_address=address,
                ip_addresses=[address],
                hostname="span-panel.local.",
                name="SPAN Panel._ebus._tcp.local.",
                port=8883,
                properties={"httpPort": "8080", "httpsPort": str(panel.port)},
                type="_ebus._tcp.local.",
            ),
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == FlowResultType.FORM, result
    assert result["step_id"] == "panel_ca"
    assert result["errors"] == {"base": "ca_leaf_mismatch"}


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_a_dead_https_port_typed_at_setup_is_not_called_a_certificate_mismatch(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Nothing answering on the HTTPS port is a port to check, not a certificate to distrust.

    The panel is reachable -- its CA was just read over HTTP -- but nothing
    listens where the user said TLS is. That used to be reported as "the
    certificate this panel serves is not signed by the authority it published",
    about a certificate nothing ever presented.
    """
    dead_port = closed_port()
    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_LOOPBACK, CONF_HTTP_PORT: 8080}
        )
        assert result["step_id"] == "panel_https_port", result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: dead_port}
        )

    assert result["type"] == FlowResultType.FORM, result
    assert result["errors"] == {"base": "https_port_unreachable"}
    assert result["description_placeholders"] == {"https_port": str(dead_port)}


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_a_dead_https_port_typed_at_setup_is_asked_for_again(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The user typed the port, so the user gets the field back to correct it.

    Shown on the CA step instead, submitting would only probe the same port
    again: that form has no field, and nothing else in the flow would ever ask.
    The field keeps what was typed, so the user can see which number failed.
    """
    dead_port = closed_port()
    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_LOOPBACK, CONF_HTTP_PORT: 8080}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: dead_port}
        )

        assert result["type"] == FlowResultType.FORM, result
        assert result["step_id"] == "panel_https_port"
        assert result["errors"] == {"base": "https_port_unreachable"}
        field = next(key for key in result["data_schema"].schema if key == CONF_HTTPS_PORT)
        assert field.default() == dead_port

        corrected = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: panel.port}
        )

    assert corrected["type"] == FlowResultType.MENU, corrected
    assert corrected["step_id"] == "choose_v2_auth"


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_a_plaintext_listener_is_a_tls_port_that_cannot_be_reached(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The premise of the wording below: something answers, and no TLS connection results.

    The leaf probe reports a handshake that fails for any reason but
    verification as UNREACHABLE, a plaintext reply included. So whatever is
    said for UNREACHABLE has to be true of a port that did answer.
    """
    with plaintext_listener() as port:
        assert await async_leaf_verdict(PANEL_LOOPBACK, port, panel.ca_pem) is (
            LeafVerdict.UNREACHABLE
        )


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_a_plaintext_https_port_is_reported_as_no_tls_connection(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The HTTPS port typed is the panel's HTTP one: it answers, and not with TLS.

    The message shown has to be true of that, so it cannot claim that nothing
    answered -- something did, in plaintext.
    """
    with _plaintext_bootstrap_stubbed(panel), plaintext_listener() as plaintext_port:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_LOOPBACK, CONF_HTTP_PORT: 8080}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: plaintext_port}
        )

    assert result["type"] == FlowResultType.FORM, result
    assert result["errors"] == {"base": "https_port_unreachable"}
    assert result["description_placeholders"] == {"https_port": str(plaintext_port)}
    assert _config_error_text("https_port_unreachable").startswith(
        "No TLS connection could be made on HTTPS port {https_port}"
    )


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_a_dead_https_port_a_panel_published_is_not_called_a_certificate_mismatch(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The same answer when discovery supplied the port and nobody was asked for it.

    The step is shared by every route into setup, so the port is named whoever
    chose it: here the announcement's `httpsPort`, which nothing answers.
    """
    dead_port = closed_port()
    address = ipaddress.IPv4Address(PANEL_LOOPBACK)
    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": config_entries.SOURCE_ZEROCONF},
            data=ZeroconfServiceInfo(
                ip_address=address,
                ip_addresses=[address],
                hostname="span-panel.local.",
                name="SPAN Panel._ebus._tcp.local.",
                port=8883,
                properties={"httpPort": "8080", "httpsPort": str(dead_port)},
                type="_ebus._tcp.local.",
            ),
        )
        assert result["step_id"] == "confirm_discovery", result
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == FlowResultType.FORM, result
    assert result["step_id"] == "panel_ca"
    assert result["errors"] == {"base": "https_port_unreachable"}
    assert result["description_placeholders"] == {"https_port": str(dead_port)}


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_registration_that_never_lands_does_not_report_success(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A panel that accepts the registration but never serves the FQDN must not pass.

    Also pins down where the readiness poll gets its anchor: from the CA this
    flow already accepted, not from a fresh plaintext fetch every two seconds.
    """
    download = AsyncMock(return_value=panel.ca_pem)
    with (
        patch(
            "custom_components.span_panel.config_flow.validate_host",
            new=AsyncMock(return_value=True),
        ),
        patch(
            "custom_components.span_panel.config_flow.detect_api_version",
            new=AsyncMock(
                return_value=DetectionResult(
                    api_version="v2",
                    status_info=V2StatusInfo(
                        serial_number=PANEL_SERIAL, firmware_version="2.0.0-synthetic"
                    ),
                )
            ),
        ),
        patch(
            "custom_components.span_panel.config_flow.async_fetch_panel_ca",
            new=AsyncMock(return_value=panel.ca_pem),
        ),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ),
        # The panel says yes and does nothing: its leaf still names only the IP.
        patch("custom_components.span_panel.config_flow.register_fqdn", new=AsyncMock()),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
        patch(
            "custom_components.span_panel.config_flow_validation.download_ca_cert",
            new=download,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN, CONF_HTTP_PORT: 8080}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HTTPS_PORT: panel.port}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )
        result = await _finish_progress(hass, result)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "fqdn_failed"
    assert result["errors"] == {"base": "fqdn_registration_failed"}
    download.assert_not_awaited()


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_continuing_past_a_failed_registration_uses_the_panels_address(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Continuing anyway must not pin the entry to the name that just failed.

    Registration is what would have made the panel serve the domain, so once it
    has failed the domain is a host the pinned anchor rejects — and an entry
    recording it could not reach its own panel. The address the panel was
    reached by is recorded instead, and no FQDN registration is claimed.
    """
    with (
        _plaintext_bootstrap_stubbed(panel),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ),
        # The panel says yes and does nothing: its leaf still names only the IP.
        patch("custom_components.span_panel.config_flow.register_fqdn", new=AsyncMock()),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await _reach_the_auth_menu(hass, PANEL_FQDN, panel)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )
        result = await _finish_progress(hass, result)
        assert result["step_id"] == "fqdn_failed", result

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        assert result["step_id"] == "choose_entity_naming_initial", result
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == FlowResultType.CREATE_ENTRY, result
    assert result["data"][CONF_HOST] == PANEL_LOOPBACK
    assert CONF_REGISTERED_FQDN not in result["data"]
    assert result["data"][CONF_PANEL_CA_PEM] == panel.ca_pem


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_a_name_nothing_will_register_is_refused_rather_than_pinned(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A single-label host is never registered, so it has to be named already.

    `is_fqdn` is False for it, so `_async_finalize_v2_auth` goes straight to
    entry creation with no registration in between. Bootstrapping over the
    resolved address gets the flow that far; persisting the name would leave an
    entry pinned to a host its own anchor rejects, so it fails closed instead.
    """
    with (
        _plaintext_bootstrap_stubbed(panel),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ),
    ):
        result = await _reach_the_auth_menu(hass, PANEL_SHORTNAME, panel)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "panel_ca"
    assert result["errors"] == {"base": "ca_leaf_mismatch"}
    assert not hass.config_entries.async_entries(DOMAIN)


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_a_name_the_leaf_already_covers_is_kept_and_never_swapped_for_an_address(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The host the user gave is tried first, so a panel that names it keeps it.

    This is the add-on and search-domain case: the panel serves under a
    hostname, its certificate says so, and there is nothing to work around.
    Preferring the resolved address here would have swapped a working host for
    one the certificate may not name at all.
    """
    panel.present(
        [
            x509.DNSName(PANEL_SHORTNAME),
            x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK)),
        ]
    )
    with (
        _plaintext_bootstrap_stubbed(panel),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ) as validate,
    ):
        result = await _reach_the_auth_menu(hass, PANEL_SHORTNAME, panel)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})

    assert result["type"] == FlowResultType.CREATE_ENTRY, result
    assert result["data"][CONF_HOST] == PANEL_SHORTNAME
    assert result["data"][CONF_PANEL_CA_PEM] == panel.ca_pem
    # Registration ran over the name too, not over an address substituted for it.
    assert validate.await_args.args[0] == PANEL_SHORTNAME


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_reauth_of_an_unpinned_fqdn_entry_will_not_pin_an_unnamed_host(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Reauth acquires the anchor, and the entry's own host has to survive it.

    An entry recorded against an FQDN the panel does not name reaches reauth
    unpinned, gets bootstrapped over the address like any other, and would then
    have had the anchor written beside a host that anchor rejects. Nothing here
    registers the name, so the reauth fails closed and the entry is left as it
    was.
    """
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data={
            CONF_HOST: PANEL_FQDN,
            CONF_ACCESS_TOKEN: "synthetic-token",
            CONF_API_VERSION: "v2",
            CONF_HTTPS_PORT: panel.port,
        },
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)

    with (
        _plaintext_bootstrap_stubbed(panel),
        patch(
            "custom_components.span_panel.config_flow.validate_v2_passphrase",
            new=AsyncMock(return_value=_auth_response(panel.port)),
        ),
    ):
        result = await entry.start_reauth_flow(hass)
        assert result["step_id"] == "reauth_confirm", result
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"next_step_id": "auth_passphrase"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOP_PASSPHRASE: PASSPHRASE}
        )

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "panel_ca"
    assert result["errors"] == {"base": "ca_leaf_mismatch"}
    # Nothing was written: no anchor beside a host it rejects, no new token.
    assert CONF_PANEL_CA_PEM not in entry.data
    assert entry.data[CONF_HOST] == PANEL_FQDN
    assert entry.data[CONF_ACCESS_TOKEN] == "synthetic-token"


# ---------- Case B: a pinned IP entry reconfigured to an FQDN ----------


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_reconfigure_pinned_ip_entry_to_fqdn(hass: HomeAssistant, panel: Panel) -> None:
    """A pinned entry moved to an FQDN must probe over the address the leaf names."""
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data={
            CONF_HOST: PANEL_LOOPBACK,
            CONF_ACCESS_TOKEN: "synthetic-token",
            CONF_API_VERSION: "v2",
            CONF_EBUS_BROKER_PORT: panel.port,
            CONF_HTTPS_PORT: panel.port,
            CONF_PANEL_CA_PEM: panel.ca_pem,
        },
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)

    register = AsyncMock(side_effect=_registration_adds_the_fqdn(panel))
    with (
        patch("custom_components.span_panel.config_flow.register_fqdn", new=register),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN}
        )
        assert result["type"] == FlowResultType.SHOW_PROGRESS, result
        result = await _finish_progress(hass, result)
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == PANEL_FQDN
    assert entry.data[CONF_REGISTERED_FQDN] == PANEL_FQDN
    assert entry.data[CONF_PANEL_CA_PEM] == panel.ca_pem
    assert register.await_args.args[0] == PANEL_LOOPBACK
    assert register.await_args.args[2] == PANEL_FQDN


def _pinned_entry(hass: HomeAssistant, panel: Panel) -> MockConfigEntry:
    """Add an entry already pinned to this panel and reaching it by address."""
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data={
            CONF_HOST: PANEL_LOOPBACK,
            CONF_ACCESS_TOKEN: "synthetic-token",
            CONF_API_VERSION: "v2",
            CONF_EBUS_BROKER_PORT: panel.port,
            CONF_HTTPS_PORT: panel.port,
            CONF_PANEL_CA_PEM: panel.ca_pem,
        },
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_continuing_past_a_failed_reconfigure_keeps_the_panels_address(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The reconfigure "continue anyway" makes the same trade as the install one.

    An entry that was reaching its panel by address stays that way. Writing the
    domain would move a working entry onto a host the anchor it is already
    pinned to rejects, which is a worse outcome than the move simply not
    happening.
    """
    entry = _pinned_entry(hass, panel)

    with (
        # The panel says yes and does nothing: its leaf still names only the IP.
        patch("custom_components.span_panel.config_flow.register_fqdn", new=AsyncMock()),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN}
        )
        result = await _finish_progress(hass, result)
        assert result["step_id"] == "reconfigure_fqdn_failed", result

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
    assert CONF_REGISTERED_FQDN not in entry.data
    assert entry.data[CONF_PANEL_CA_PEM] == panel.ca_pem


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_reconfigure_refuses_a_name_the_pinned_certificate_does_not_cover(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A move to a single-label name is never registered, so it must already be named.

    The address bootstrap is what lets the probe reach the panel at all; it is
    not permission to store a host the pinned certificate rejects, and nothing
    on this branch will ask the panel to start serving it.

    Refused as a *naming* failure, not a signing one. The panel answered and its
    certificate chains to the pinned anchor -- nothing else holds a key that
    anchor signed -- so telling the user it "is not signed by the authority it
    published" would accuse the network of interception over a name the panel
    simply has not been told about. The remedies differ too, and only the
    naming message can name them.
    """
    entry = _pinned_entry(hass, panel)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: PANEL_SHORTNAME}
    )

    assert result["type"] == FlowResultType.FORM, result
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "ca_name_mismatch"}
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK


# ---------- Case C: an already-configured entry follows a host only under its pin ----------


def _entry_reached_at_the_address(
    hass: HomeAssistant, ca_pem: str | None, tls_port: int
) -> MockConfigEntry:
    """Add an entry for this panel at `PANEL_ADDRESS`, pinned to `ca_pem`.

    `None` is the entry that never acquired an anchor. It is what proves the
    guard leaves that install exactly as it was rather than freezing its host.
    """
    data: dict[str, Any] = {
        CONF_HOST: PANEL_ADDRESS,
        CONF_ACCESS_TOKEN: "synthetic-token",
        CONF_API_VERSION: "v2",
        CONF_HTTPS_PORT: tls_port,
    }
    if ca_pem is not None:
        data[CONF_PANEL_CA_PEM] = ca_pem
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data=data,
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)
    return entry


async def _announce_from(
    hass: HomeAssistant, host: str, properties: dict[str, str] | None = None
) -> Any:
    """Run an `_ebus._tcp` announcement claiming this panel's serial, from `host`.

    `properties` is the TXT record, which is where an announcement publishes
    the HTTP and HTTPS ports it serves on; none publishes neither.
    """
    address = ipaddress.IPv4Address(host)
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={"source": config_entries.SOURCE_ZEROCONF},
        data=ZeroconfServiceInfo(
            ip_address=address,
            ip_addresses=[address],
            hostname="span-panel.local.",
            name="SPAN Panel._ebus._tcp.local.",
            port=8883,
            properties=properties or {},
            type="_ebus._tcp.local.",
        ),
    )


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_zeroconf_will_not_move_a_pinned_entry_to_a_host_its_anchor_rejects(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Anything on the LAN can announce this serial; only the pin decides who gets the entry.

    The listener here is the impostor: it answers on the port the entry uses,
    serves a perfectly valid leaf, and the certificate is signed by an authority
    the entry is not pinned to. Following it would point the entry at a host its
    own anchor rejects and hand the user a CA-changed repair inviting them to
    accept the impostor's fingerprint.
    """
    entry = _entry_reached_at_the_address(hass, unrelated_ca_pem(), panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(hass, PANEL_LOOPBACK)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_ADDRESS


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_zeroconf_moves_a_pinned_entry_to_a_host_the_pin_validates(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A panel that moved address is still the panel, and the entry has to follow it.

    The whole point of the host update: DHCP hands the panel a new lease, mDNS
    announces it, and the entry has to end up there. The pin is what tells the
    two cases apart, so the check has to pass here or the guard has simply
    turned discovery off. The stored host no longer answers, which is what
    lets a discovery move the entry at all.
    """
    entry = _entry_reached_at_the_address(hass, panel.ca_pem, panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(hass, PANEL_LOOPBACK)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_zeroconf_still_moves_an_unpinned_entry(hass: HomeAssistant, panel: Panel) -> None:
    """An entry with no anchor has nothing to check against, and keeps what it had.

    There is no pin to protect and no check that could be made, so refusing the
    move would only stop an unpinned entry following its panel — a regression
    against the behaviour that shipped, bought with no security at all. The
    stored host no longer answers, so there is a move to make.
    """
    entry = _entry_reached_at_the_address(hass, None, panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(hass, PANEL_LOOPBACK)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK


# ---------- Case C'': a panel announcing from a second address ----------

#: The panel's other address, as a panel with Ethernet and Wi-Fi both up
#: announces from. TEST-NET-1, so nothing routes there: only the stubbed status
#: read an announcement makes ever reaches it.
SECOND_ADDRESS = "192.0.2.20"


async def _plaintext_stubbed_pinned_real(
    host: str,
    timeout: float = 5.0,
    port: int | None = None,
    httpx_client: httpx.AsyncClient | None = None,
    ssl_context: ssl.SSLContext | None = None,
) -> DetectionResult:
    """Answer a plaintext status read with the serial; send a pinned one to the listener.

    The read an announcement makes is plaintext, and stubbed as the suite
    stubs it. The read of an entry's stored host under its pin is the real
    library call, so it meets the listener's handshake and hostname check.
    """
    if ssl_context is not None:
        return await detect_api_version(host, timeout, port, httpx_client, ssl_context)
    return _ANSWERED


def _listening(entry: MockConfigEntry) -> AsyncMock:
    """Give `entry` the update listener a set-up entry has, and return it.

    The listener is how a write to a set-up entry becomes a reload: Core calls
    it on every data write, and the integration's asks for the reload. Its
    being left uncalled is what "nothing reloads" means. Having one also makes
    the flow leave the reload to it, as it does for a set-up entry.
    """
    listener = AsyncMock()
    entry.add_update_listener(listener)
    return listener


def _flow_records_above_debug(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return what the config flow logged above DEBUG, as rendered messages."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.span_panel.config_flow"
        and record.levelno > logging.DEBUG
    ]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_leaves_a_pinned_entry_whose_host_still_answers(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """A second address's announcement does not move a pinned entry its stored host serves.

    Issue #399 as it happened: the panel's other address announces the same
    serial and, being the panel, would pass the pin check there. The pin check
    is stubbed to trust it, so the entry staying put is this flow's doing and
    nothing else's. The entry's host is the listener, which still answers under
    the pin, so the abort carries nothing: the entry is not written, the pin
    check is never asked, and nothing reloads. The stored host is read over the
    pinned transport on the TLS port the entry stores, for real, so the
    listener's handshake is what answers. Logged at DEBUG only, because a panel
    on two addresses announces all day.
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.span_panel.config_flow")
    entry = _pinned_entry(hass, panel)
    listener = _listening(entry)
    data_before = dict(entry.data)
    modified_before = entry.modified_at

    with (
        _plaintext_bootstrap_stubbed(panel, _plaintext_stubbed_pinned_real) as status,
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ) as leaf_check,
    ):
        result = await _announce_from(hass, SECOND_ADDRESS)
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == data_before
    assert entry.modified_at == modified_before
    listener.assert_not_awaited()
    leaf_check.assert_not_awaited()
    stored_host_read = status.await_args_list[-1]
    assert stored_host_read.args[0] == PANEL_LOOPBACK
    assert stored_host_read.kwargs["port"] == panel.port
    assert stored_host_read.kwargs["ssl_context"] is not None
    assert _flow_records_above_debug(caplog) == []
    assert any(
        "still answers for it" in record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG
    )


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_reads_a_pinned_stored_host_on_the_tls_port_it_stores(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The stored host is read on the TLS port the entry connects on, not the announced one.

    The announcement publishes `httpsPort`, the port the panel serves TLS on
    at the address that announced. The entry's own connections use the port it
    stores, which here answers nothing, so the entry as it stands no longer
    reaches its panel even though the stored host would answer on the
    announced port. The move then goes on, and its pin check is asked at the
    announced address on the announced port; it is stubbed to trust it, since
    nothing routes to that address.
    """
    stored_tls_port = closed_port()
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, stored_tls_port)

    with (
        _plaintext_bootstrap_stubbed(panel, _plaintext_stubbed_pinned_real) as status,
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ) as leaf_check,
    ):
        result = await _announce_from(hass, SECOND_ADDRESS, {"httpsPort": str(panel.port)})

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == SECOND_ADDRESS
    assert entry.data[CONF_HTTPS_PORT] == panel.port
    stored_host_read = status.await_args_list[-1]
    assert stored_host_read.args[0] == PANEL_LOOPBACK
    assert stored_host_read.kwargs["port"] == stored_tls_port
    assert stored_host_read.kwargs["ssl_context"] is not None
    assert leaf_check.await_args is not None
    assert leaf_check.await_args.args[:2] == (SECOND_ADDRESS, panel.port)


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_retries_an_entry_whose_host_still_answers_without_writing_it(
    hass: HomeAssistant, panel: Panel
) -> None:
    """An entry waiting to retry setup is reloaded where it is, not moved.

    Core reloads an entry in setup retry on any discovery abort for its unique
    id, whatever the abort carries, so the retry comes sooner. That is Core's,
    and the flow does not suppress it. What the flow decides is the data: the
    stored host still answers under the pin, so nothing is written, though the
    pin check at the announcing address is stubbed to trust it.
    """
    entry = _pinned_entry(hass, panel)
    entry.mock_state(hass, config_entries.ConfigEntryState.SETUP_RETRY)
    data_before = dict(entry.data)
    modified_before = entry.modified_at

    with (
        _plaintext_bootstrap_stubbed(panel, _plaintext_stubbed_pinned_real),
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ) as leaf_check,
        patch.object(hass.config_entries, "async_schedule_reload") as schedule_reload,
    ):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == data_before
    assert entry.modified_at == modified_before
    leaf_check.assert_not_awaited()
    schedule_reload.assert_called_once_with(entry.entry_id)


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_moves_a_pinned_entry_whose_host_cannot_prove_it_is_the_panel(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A stored host whose certificate the anchor rejects does not hold the entry in place.

    The listener at the stored host answers with the right serial, but under an
    authority the entry is not pinned to, so the pinned read fails and the
    stored host does not count as answering. The move then faces the pin check
    at the announced address as it always has; here that check is stubbed to
    trust it, since nothing routes to that address.
    """
    entry = _entry_at_loopback_on_ports(hass, unrelated_ca_pem(), panel.port)

    with (
        _plaintext_bootstrap_stubbed(panel, _plaintext_stubbed_pinned_real),
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ) as leaf_check,
    ):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == SECOND_ADDRESS
    assert leaf_check.await_args is not None
    assert leaf_check.await_args.args[:2] == (SECOND_ADDRESS, panel.port)


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_leaves_an_unpinned_entry_whose_host_still_answers(
    hass: HomeAssistant, panel: Panel
) -> None:
    """An unpinned entry is held in place the same way, read on the HTTP port it stores.

    Its own connections reach the panel in plaintext on the stored HTTP port,
    so that is where the stored host is read, whatever HTTP port the other
    address announces.
    """
    entry = _entry_at_loopback_on_ports(hass, None, closed_port())
    listener = _listening(entry)
    data_before = dict(entry.data)

    with _plaintext_bootstrap_stubbed(panel) as status:
        result = await _announce_from(hass, SECOND_ADDRESS, {"httpPort": str(MOVED_HTTP_PORT)})
    await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert dict(entry.data) == data_before
    listener.assert_not_awaited()
    stored_host_read = status.await_args_list[-1]
    assert stored_host_read.args[0] == PANEL_LOOPBACK
    assert stored_host_read.kwargs["port"] == STORED_HTTP_PORT
    assert stored_host_read.kwargs["ssl_context"] is None


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_moves_an_entry_whose_host_now_answers_for_another_panel(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A stored host answering with another serial is not this panel answering.

    The address was handed to something else; this panel announces from its
    new one, and the entry follows it there.
    """
    entry = _entry_at_loopback_on_ports(hass, None, closed_port())
    another_panel = DetectionResult(
        api_version="v2",
        status_info=V2StatusInfo(
            serial_number="sp3-synthetic-0009", firmware_version="2.0.0-synthetic"
        ),
    )

    async def _another_panel_at_the_stored_host(
        host: str, *args: object, **kwargs: object
    ) -> DetectionResult:
        return another_panel if host == PANEL_LOOPBACK else _ANSWERED

    with _plaintext_bootstrap_stubbed(panel, _another_panel_at_the_stored_host):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == SECOND_ADDRESS



def _flow_records_at(caplog: pytest.LogCaptureFixture, level: int) -> list[logging.LogRecord]:
    """Return what the config flow logged at exactly `level`."""
    return [
        record
        for record in caplog.records
        if record.name == "custom_components.span_panel.config_flow" and record.levelno == level
    ]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_says_at_info_why_it_moves_an_entry(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """A move off a stored host that stopped answering is logged once at INFO, naming both hosts.

    It is the one line that tells a user why an entry they pointed at one
    address now holds another. An announcement that leaves the entry where it
    is says nothing above DEBUG
    (`test_zeroconf_leaves_a_pinned_entry_whose_host_still_answers`).
    """
    caplog.set_level(logging.DEBUG, logger="custom_components.span_panel.config_flow")
    entry = _entry_at_loopback_on_ports(hass, None, closed_port())

    async def _silent_at_the_stored_host(
        host: str, *args: object, **kwargs: object
    ) -> DetectionResult:
        if host == PANEL_LOOPBACK:
            return DetectionResult(api_version="v1", probe_failed=True)
        return _ANSWERED

    with _plaintext_bootstrap_stubbed(panel, _silent_at_the_stored_host):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert entry.data[CONF_HOST] == SECOND_ADDRESS
    moves = [record.getMessage() for record in _flow_records_at(caplog, logging.INFO)]
    assert len(moves) == 1, moves
    assert PANEL_LOOPBACK in moves[0] and SECOND_ADDRESS in moves[0]
    assert "no longer answers" in moves[0]


def _real_read_at(stored_host: str) -> Callable[..., Awaitable[DetectionResult]]:
    """Return a status read that answers the announcement and asks `stored_host` for real."""

    async def _read(
        host: str,
        timeout: float = 5.0,
        port: int | None = None,
        httpx_client: httpx.AsyncClient | None = None,
        ssl_context: ssl.SSLContext | None = None,
    ) -> DetectionResult:
        if host == stored_host:
            return await detect_api_version(host, timeout, port, httpx_client, ssl_context)
        return _ANSWERED

    return _read


def _assert_the_read_failed_once_and_the_entry_moved(
    entry: MockConfigEntry, caplog: pytest.LogCaptureFixture
) -> None:
    """Assert the stored-host read failed, logged once with its traceback, and the entry moved."""
    assert entry.data[CONF_HOST] == SECOND_ADDRESS
    errors = _flow_records_at(caplog, logging.ERROR)
    assert len(errors) == 1, [record.getMessage() for record in errors]
    assert errors[0].exc_info is not None
    assert "Could not ask the configured host" in errors[0].getMessage()
    assert len(_flow_records_at(caplog, logging.INFO)) == 1


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_moves_an_entry_whose_stored_ipv6_host_cannot_be_addressed(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """An unbracketed stored IPv6 host makes the read raise, and the entry still follows its panel.

    Such a host comes only from a hand edit, since setup's own read refuses
    it. The library raises before it connects, so nothing routes anywhere:
    the error is what is under test, and it ends the read rather than the
    discovery.
    """
    caplog.set_level(logging.INFO, logger="custom_components.span_panel.config_flow")
    unbracketed = "2001:db8::5"
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data={
            CONF_HOST: unbracketed,
            CONF_ACCESS_TOKEN: "synthetic-token",
            CONF_API_VERSION: "v2",
            CONF_HTTP_PORT: STORED_HTTP_PORT,
        },
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)

    with _plaintext_bootstrap_stubbed(panel, _real_read_at(unbracketed)):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    _assert_the_read_failed_once_and_the_entry_moved(entry, caplog)


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_moves_a_pinned_entry_whose_stored_tls_port_is_80(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """A stored TLS port of 80 makes the pinned read raise, and the move goes on to the pin check.

    The library refuses a TLS read on port 80 before it connects. The pin
    check at the announcing address is stubbed to trust it, as nothing routes
    there.
    """
    caplog.set_level(logging.INFO, logger="custom_components.span_panel.config_flow")
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, 80)

    with (
        _plaintext_bootstrap_stubbed(panel, _real_read_at(PANEL_LOOPBACK)),
        patch(
            "custom_components.span_panel.config_flow.async_leaf_verdict",
            new=AsyncMock(return_value=LeafVerdict.TRUSTED),
        ) as leaf_check,
    ):
        result = await _announce_from(hass, SECOND_ADDRESS)

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    leaf_check.assert_awaited_once()
    _assert_the_read_failed_once_and_the_entry_moved(entry, caplog)

# ---------- Case C': the same host, new ports ----------

#: Where an entry last reached its panel's plaintext API, before the panel's
#: ports moved. Nothing listens here; the moved panel announces elsewhere.
STORED_HTTP_PORT = 8081
#: Where the panel's plaintext API answers after the move.
MOVED_HTTP_PORT = 8083


def _flow_warnings(caplog: pytest.LogCaptureFixture) -> list[str]:
    """The warnings the config flow itself logged, as rendered messages."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.name == "custom_components.span_panel.config_flow"
        and record.levelname == "WARNING"
    ]


def _entry_at_loopback_on_ports(
    hass: HomeAssistant, ca_pem: str | None, tls_port: int
) -> MockConfigEntry:
    """Add an entry for this panel at the listener's own host, on its old ports.

    The host is the one the panel still announces from, so anything that moves
    here is a port: the case an emulator restarting on new ports produces.
    """
    data: dict[str, Any] = {
        CONF_HOST: PANEL_LOOPBACK,
        CONF_ACCESS_TOKEN: "synthetic-token",
        CONF_API_VERSION: "v2",
        CONF_HTTP_PORT: STORED_HTTP_PORT,
        CONF_HTTPS_PORT: tls_port,
    }
    if ca_pem is not None:
        data[CONF_PANEL_CA_PEM] = ca_pem
    entry = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel",
        data=data,
        source=config_entries.SOURCE_USER,
        options={},
        unique_id=PANEL_SERIAL,
    )
    entry.add_to_hass(hass)
    return entry


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_follows_a_pinned_panel_to_new_ports_on_the_same_host(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """A panel that moved both ports is still the panel, and its pin says so.

    The announced HTTPS port serves a certificate the entry's own anchor
    validates, which nothing but the panel can do, so the entry takes both
    announced ports. Left on the old ones, it could reach nothing, and every
    later announcement would probe the panel again without changing anything.
    The host does not move, so the INFO line a host move logs is not written.
    """
    caplog.set_level(logging.INFO, logger="custom_components.span_panel.config_flow")
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, closed_port())

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(
            hass,
            PANEL_LOOPBACK,
            {"httpPort": str(MOVED_HTTP_PORT), "httpsPort": str(panel.port)},
        )

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
    assert entry.data[CONF_HTTP_PORT] == MOVED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == panel.port
    assert _flow_records_at(caplog, logging.INFO) == []


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_follows_an_http_port_move_its_pin_still_validates(
    hass: HomeAssistant, panel: Panel
) -> None:
    """An announcement that publishes no HTTPS port is checked on the one the entry has.

    The TLS port did not move, and the pin validates what is still served
    there, so only the HTTP port follows.
    """
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(hass, PANEL_LOOPBACK, {"httpPort": str(MOVED_HTTP_PORT)})

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HTTP_PORT] == MOVED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == panel.port


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_will_not_follow_new_ports_its_pin_rejects(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """The port move gets the host move's guard, and a refusal that describes it.

    The listener is the impostor here: a valid certificate, signed by an
    authority the entry is not pinned to. The entry keeps its ports, and the
    warning names the ports it refused rather than claiming to refuse a move to
    the host the entry already has.
    """
    stored_tls_port = closed_port()
    entry = _entry_at_loopback_on_ports(hass, unrelated_ca_pem(), stored_tls_port)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(
            hass,
            PANEL_LOOPBACK,
            {"httpPort": str(MOVED_HTTP_PORT), "httpsPort": str(panel.port)},
        )

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HTTP_PORT] == STORED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == stored_tls_port
    refusals = _flow_warnings(caplog)
    assert len(refusals) == 1, refusals
    assert "Refusing to move the entry" not in refusals[0]
    assert f"HTTP port {MOVED_HTTP_PORT}" in refusals[0]
    assert f"HTTPS port {panel.port}" in refusals[0]
    assert (
        f"the certificate {PANEL_LOOPBACK} serves on port {panel.port} does not chain to the "
        "authority this entry is pinned to (SHA-256 "
    ) in refusals[0]
    assert "use Reconfigure" in refusals[0]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_will_not_follow_new_ports_to_a_dead_tls_port(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """Refused as what it is: no TLS connection, rather than a certificate that failed."""
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, panel.port)
    dead_port = closed_port()

    with _plaintext_bootstrap_stubbed(panel):
        await _announce_from(
            hass,
            PANEL_LOOPBACK,
            {"httpPort": str(MOVED_HTTP_PORT), "httpsPort": str(dead_port)},
        )

    assert entry.data[CONF_HTTP_PORT] == STORED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == panel.port
    refusals = _flow_warnings(caplog)
    assert len(refusals) == 1, refusals
    assert f"no TLS connection could be made to {PANEL_LOOPBACK} on port {dead_port}" in (
        refusals[0]
    )
    assert "does not chain" not in refusals[0]
    assert "use Reconfigure" in refusals[0]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_follows_a_panel_onto_a_port_a_stale_entry_stores(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A port another entry stores does not stop a panel moving onto it.

    The emulator's restart hands out the lowest free ports again, so this panel
    lands on the HTTP port a sibling stored -- here a removed panel's leftover
    entry, which never runs and so never moves off it. Matched on that entry
    before the probe, the announcement was dropped and this panel's entry never
    followed. A stored port vouches for nothing, so the announcement is probed,
    and the serial and the pin decide.
    """
    entry = _entry_at_loopback_on_ports(hass, panel.ca_pem, closed_port())
    stale = MockConfigEntry(
        version=7,
        minor_version=1,
        domain=DOMAIN,
        title="SPAN Panel 2",
        data={
            CONF_HOST: PANEL_LOOPBACK,
            CONF_ACCESS_TOKEN: "synthetic-token",
            CONF_API_VERSION: "v2",
            CONF_HTTP_PORT: MOVED_HTTP_PORT,
        },
        source=config_entries.SOURCE_USER,
        options={},
        unique_id="sp3-synthetic-0002",
    )
    stale.add_to_hass(hass)

    with _plaintext_bootstrap_stubbed(panel):
        result = await _announce_from(
            hass,
            PANEL_LOOPBACK,
            {"httpPort": str(MOVED_HTTP_PORT), "httpsPort": str(panel.port)},
        )

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HTTP_PORT] == MOVED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == panel.port
    assert stale.data[CONF_HTTP_PORT] == MOVED_HTTP_PORT


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_zeroconf_moving_a_real_panel_writes_no_port_into_its_entry(
    hass: HomeAssistant, panel: Panel
) -> None:
    """A panel on port 80 that changes address moves its host and nothing else.

    Every real panel's entry stores no HTTP port, and a re-announcement that
    added one would change the data of every such entry on its next move.
    """
    entry = _entry_reached_at_the_address(hass, panel.ca_pem, panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        await _announce_from(hass, PANEL_LOOPBACK)

    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
    assert CONF_HTTP_PORT not in entry.data
    assert entry.data[CONF_HTTPS_PORT] == panel.port


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_refuses_a_host_its_pin_rejects_in_words_that_fit(
    hass: HomeAssistant, panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """A refused host move says where it was refused and what the certificate was."""
    entry = _entry_reached_at_the_address(hass, unrelated_ca_pem(), panel.port)

    with _plaintext_bootstrap_stubbed(panel):
        await _announce_from(hass, PANEL_LOOPBACK)

    assert entry.data[CONF_HOST] == PANEL_ADDRESS
    refusals = _flow_warnings(caplog)
    assert len(refusals) == 1, refusals
    assert refusals[0].startswith(f"Refusing to move the entry for panel {PANEL_SERIAL} to ")
    assert (
        f"the certificate {PANEL_LOOPBACK} serves on port {panel.port} does not chain to the "
        "authority this entry is pinned to (SHA-256 "
    ) in refusals[0]
    assert "there (pinned" not in refusals[0]
    assert "use Reconfigure" in refusals[0]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_zeroconf_refuses_a_host_its_pinned_panel_does_not_name_as_a_naming_failure(
    hass: HomeAssistant, moved_panel: Panel, caplog: pytest.LogCaptureFixture
) -> None:
    """The panel answered under its own anchor and named another address: not a chain failure.

    Only the panel holds a key its anchor signed, so this is the panel, and its
    certificate does not name the address it was announced from. Calling that
    a certificate that does not chain would accuse the network of
    interception over a name.
    """
    entry = _entry_reached_at_the_address(hass, moved_panel.ca_pem, moved_panel.port)

    with _plaintext_bootstrap_stubbed(moved_panel):
        await _announce_from(hass, PANEL_LOOPBACK)

    assert entry.data[CONF_HOST] == PANEL_ADDRESS
    refusals = _flow_warnings(caplog)
    assert len(refusals) == 1, refusals
    assert (
        f"the certificate {PANEL_LOOPBACK} serves on port {moved_panel.port} is signed by the "
        "authority this entry is pinned to (SHA-256 "
    ) in refusals[0]
    assert f"but does not name {PANEL_LOOPBACK}" in refusals[0]
    assert "does not chain" not in refusals[0]


@pytest.mark.usefixtures("socket_enabled")
@pytest.mark.asyncio
async def test_re_adding_a_pinned_panel_on_a_new_http_port_follows_it(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The by-hand re-add carries the port the user reached the panel on, under the pin.

    The user typed the panel's address and a new HTTP port, and the panel
    answered there with this serial. The entry's own TLS port still serves a
    certificate its anchor validates, so the entry takes the new HTTP port.
    """
    entry = _pinned_entry(hass, panel)

    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_LOOPBACK, CONF_HTTP_PORT: MOVED_HTTP_PORT}
        )

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
    assert entry.data[CONF_HTTP_PORT] == MOVED_HTTP_PORT
    assert entry.data[CONF_HTTPS_PORT] == panel.port


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_re_adding_a_pinned_panel_by_an_unserved_name_leaves_its_host_alone(
    hass: HomeAssistant, panel: Panel
) -> None:
    """Re-adding by hand goes through the same update, and reaches it before the CA step.

    A user who types a single-label name for a panel already set up gets
    `already_configured` either way — but the abort used to rewrite the entry's
    host on the way out, to a name the panel's certificate does not carry. The
    entry then could not connect to its own panel and there was no flow left to
    correct it.
    """
    entry = _pinned_entry(hass, panel)

    with _plaintext_bootstrap_stubbed(panel):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_SHORTNAME, CONF_HTTP_PORT: 8080}
        )

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_re_adding_a_pinned_panel_by_a_name_it_serves_moves_the_entry(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The same path must still let a user correct the host to a name that works.

    The stored host still answers -- the entry's address is the listener -- and
    the entry moves anyway. A user typing a new host is an explicit move, so
    the by-hand re-add never asks whether the stored host still answers; only
    a discovery does.
    """
    panel.present(
        [
            x509.DNSName(PANEL_SHORTNAME),
            x509.IPAddress(ipaddress.ip_address(PANEL_LOOPBACK)),
        ]
    )
    entry = _pinned_entry(hass, panel)

    with _plaintext_bootstrap_stubbed(panel) as status:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": config_entries.SOURCE_USER}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_SHORTNAME, CONF_HTTP_PORT: 8080}
        )

    assert [read.args[0] for read in status.await_args_list] == [PANEL_SHORTNAME]

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == PANEL_SHORTNAME


@pytest.fixture
def moved_panel(tmp_path: Any) -> Iterator[Panel]:
    """Serve a leaf naming an address the panel no longer has, as a moved lease does.

    The listener is on loopback, so the flow reaches it while its certificate
    names 10.0.0.99 and nothing else. That is what a DHCP move looks like from
    the integration's side, and it is chain-valid throughout -- the panel is
    still the panel, and still the only holder of a key the pinned anchor
    signed.
    """
    instance = Panel(tmp_path)
    instance.present([x509.IPAddress(ipaddress.ip_address("10.0.0.99"))])
    yield instance
    instance.close()


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_a_moved_panel_can_be_reconfigured_to_an_fqdn(
    hass: HomeAssistant, moved_panel: Panel
) -> None:
    """The case that had no way out before this.

    The panel's certificate names neither the address it now answers on nor the
    name being moved to, so every probe over the pinned transport failed
    hostname verification and the flow reported it unreachable. Reconfigure was
    the documented remedy and refused for the same reason, the mDNS move-guard
    refused, and reauth offers no host field -- deleting the entry was the only
    route left.

    Registration is what repairs it: the flow probes over a transport that keeps
    the pin and drops only the name binding, asks the panel to regenerate its
    certificate around the FQDN, and stores the name once the panel serves it.
    """
    entry = _pinned_entry(hass, moved_panel)

    register = AsyncMock(side_effect=_registration_adds_the_fqdn(moved_panel))
    with (
        patch("custom_components.span_panel.config_flow.register_fqdn", new=register),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN}
        )
        result = await _finish_progress(hass, result)
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT, result
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == PANEL_FQDN
    assert entry.data[CONF_REGISTERED_FQDN] == PANEL_FQDN
    # The anchor is untouched throughout: nothing here is a CA change.
    assert entry.data[CONF_PANEL_CA_PEM] == moved_panel.ca_pem
    assert register.await_args.args[2] == PANEL_FQDN


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_a_moved_panel_is_still_refused_at_a_bare_address(
    hass: HomeAssistant, moved_panel: Panel
) -> None:
    """Reaching the panel is not permission to store the address it was reached at.

    Nothing on this branch asks the panel to start naming the address, so the
    entry would be stored pointing somewhere the coordinator and the broker both
    reject -- they verify the hostname and cannot be relaxed the way one flow's
    own probe can.
    """
    entry = _pinned_entry(hass, moved_panel)

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: PANEL_LOOPBACK}
    )

    assert result["type"] == FlowResultType.FORM, result
    assert result["errors"] == {"base": "ca_name_mismatch"}
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_an_impostor_is_still_refused_as_a_signing_failure(
    hass: HomeAssistant, panel: Panel
) -> None:
    """The guarantee the relaxed probe must not weaken.

    Relaxing the name binding leaves the chain, the signature and the expiry
    verified against the pinned anchor, so a host without a key that anchor
    signed fails exactly as it did before -- and is reported as what it is,
    rather than as a naming problem.
    """
    entry = _pinned_entry(hass, panel)
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_PANEL_CA_PEM: unrelated_ca_pem()}
    )

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: PANEL_LOOPBACK}
    )

    assert result["type"] == FlowResultType.FORM, result
    assert result["errors"] == {"base": "ca_leaf_mismatch"}


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_an_unreachable_host_is_not_accused_of_interception(
    hass: HomeAssistant, panel: Panel
) -> None:
    """An unplugged cable used to be reported as an unsigned certificate.

    `async_leaf_chains_to_ca` answered False for a timeout and a verification
    failure alike, so a host that never answered produced "the certificate this
    panel serves is not signed by the authority it published" -- an accusation
    about a certificate nothing ever presented.
    """
    entry = _pinned_entry(hass, panel)

    # A port on loopback with nothing listening: connection refused, no TLS.
    hass.config_entries.async_update_entry(
        entry, data={**entry.data, CONF_HTTPS_PORT: closed_port()}
    )

    result = await entry.start_reconfigure_flow(hass)
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: PANEL_LOOPBACK}
    )

    assert result["type"] == FlowResultType.FORM, result
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.usefixtures("socket_enabled", "resolves_to_loopback")
@pytest.mark.asyncio
async def test_a_moved_panel_whose_registration_fails_has_nothing_to_continue_to(
    hass: HomeAssistant, moved_panel: Panel
) -> None:
    """"Continue anyway" must not store a name the panel never started serving.

    On every other path there is a verified address to fall back to -- the one
    the flow reached the panel by. On this one there is not: the certificate
    names neither the FQDN nor anything reachable, which is why the flow relaxed
    the name binding for its own probe in the first place, and registration was
    the single thing that would have fixed that. It failed.

    Falling back therefore has nowhere to fall back to, and continuing would
    write the unserved name and report success -- stranding every runtime
    connection on the hostname check, which the coordinator and the broker apply
    and cannot relax. The entry is left exactly as it was.
    """
    entry = _pinned_entry(hass, moved_panel)

    with (
        # The panel accepts the call and regenerates nothing, so its leaf still
        # names the address it no longer has.
        patch("custom_components.span_panel.config_flow.register_fqdn", new=AsyncMock()),
        patch("custom_components.span_panel.config_flow.asyncio.sleep", new=AsyncMock()),
    ):
        result = await entry.start_reconfigure_flow(hass)
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {CONF_HOST: PANEL_FQDN}
        )
        result = await _finish_progress(hass, result)
        assert result["step_id"] == "reconfigure_fqdn_failed", result

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {})
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.FORM, result
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "ca_name_mismatch"}
    # Untouched: the entry still points where it did, and is still pinned.
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
    assert CONF_REGISTERED_FQDN not in entry.data
    assert entry.data[CONF_PANEL_CA_PEM] == moved_panel.ca_pem

    # And the form it lands on is live, not a dead end: submitting it re-enters
    # the reconfigure step and is judged again, rather than wedging the flow.
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: PANEL_LOOPBACK}
    )
    assert result["type"] == FlowResultType.FORM, result
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "ca_name_mismatch"}
    assert entry.data[CONF_HOST] == PANEL_LOOPBACK
