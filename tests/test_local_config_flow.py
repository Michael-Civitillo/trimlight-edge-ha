"""Tests for setting up a controller over the local network."""

import logging
from contextlib import contextmanager
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers.selector import SelectSelector

from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.trimlight.const import (
    CONF_CLIENT_ID,
    CONF_CLIENT_SECRET,
    CONF_CONNECTION,
    CONF_DEVICE_CODE,
    CONF_HOST,
    CONF_NAME,
    CONNECTION_LOCAL,
    DOMAIN,
)
from custom_components.trimlight.local import (
    DiscoveredController,
    TrimlightLocalConnectError,
    TrimlightLocalNoAnswerError,
)

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")

HOST = "192.168.1.50"
FRONT = DiscoveredController(HOST, "TL12345678", "Front House")
GARAGE = DiscoveredController("192.168.1.51", "TL87654321", "Garage")


@contextmanager
def _network(*, broadcast=(), unicast=None, probe_error=None):
    """Stand in for the network a setup dialog talks to.

    ``broadcast`` is what answers a search of the network, ``unicast`` what
    answers when one address is asked directly, keyed by that address, and
    ``probe_error`` what connecting to a controller raises.
    """
    unicast = unicast or {}

    async def discover(targets, **kwargs):
        targets = list(targets)
        if len(targets) == 1 and targets[0] in unicast:
            return [unicast[targets[0]]]
        if any(target.endswith(".255") for target in targets):
            return list(broadcast)
        return []

    probe = MagicMock()
    probe.get_device = AsyncMock(side_effect=probe_error, return_value={})
    probe.async_close = AsyncMock(return_value=None)
    with (
        patch(
            "custom_components.trimlight.config_flow.async_discover",
            side_effect=discover,
        ) as discover_mock,
        patch(
            "custom_components.trimlight.config_flow.TrimlightLocalApi",
            return_value=probe,
        ) as api_class,
        patch(
            "custom_components.trimlight.async_setup_entry", return_value=True
        ) as setup,
    ):
        yield MagicMock(
            discover=discover_mock, api_class=api_class, probe=probe, setup=setup
        )


async def _start_local(hass):
    """Open the setup dialog and choose the local network."""
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "local"}
    )


async def _submit(hass, result, host):
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {CONF_HOST: host}
    )


def _host_selector(result):
    (selector,) = result["data_schema"].schema.values()
    return selector


def _local_entry(**overrides):
    values = {
        "domain": DOMAIN,
        "title": "Front House",
        "unique_id": FRONT.device_code,
        "data": {
            CONF_CONNECTION: CONNECTION_LOCAL,
            CONF_HOST: HOST,
            CONF_DEVICE_CODE: FRONT.device_code,
            CONF_NAME: "Front House",
        },
    }
    return MockConfigEntry(**{**values, **overrides})


# ---------------------------------------------------------------------- #
# Finding a controller                                                     #
# ---------------------------------------------------------------------- #


async def test_controllers_found_on_the_network_are_offered(hass):
    with _network(broadcast=[FRONT, GARAGE]) as net:
        result = await _start_local(hass)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "local"
    assert result["errors"] == {}
    selector = _host_selector(result)
    assert isinstance(selector, SelectSelector)
    assert selector.config["options"] == [
        {"value": HOST, "label": "Front House (192.168.1.50)"},
        {"value": "192.168.1.51", "label": "Garage (192.168.1.51)"},
    ]
    # One that discovery did not reach can still be typed.
    assert selector.config["custom_value"] is True
    # The search goes out as a broadcast.
    assert "255.255.255.255" in net.discover.await_args.args[0]


async def test_with_nothing_found_the_address_is_typed(hass):
    with _network():
        result = await _start_local(hass)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "local"
    assert _host_selector(result) is str


async def test_a_search_that_fails_still_lets_the_address_be_typed(hass):
    with _network() as net:
        net.discover.side_effect = OSError("network is unreachable")
        result = await _start_local(hass)
    assert result["type"] == FlowResultType.FORM
    assert _host_selector(result) is str


async def test_controllers_already_set_up_are_not_offered_again(hass):
    _local_entry().add_to_hass(hass)
    with _network(broadcast=[FRONT, GARAGE]):
        result = await _start_local(hass)
    assert _host_selector(result).config["options"] == [
        {"value": "192.168.1.51", "label": "Garage (192.168.1.51)"}
    ]


async def test_controller_without_a_name_is_listed_by_its_code(hass):
    with _network(broadcast=[DiscoveredController(HOST, "TL12345678", "")]):
        result = await _start_local(hass)
    assert _host_selector(result).config["options"] == [
        {"value": HOST, "label": "TL12345678 (192.168.1.50)"}
    ]


# ---------------------------------------------------------------------- #
# Creating the entry                                                       #
# ---------------------------------------------------------------------- #


async def test_picking_a_found_controller_creates_the_entry(hass):
    with _network(broadcast=[FRONT]) as net:
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Front House"
    assert result["data"] == {
        CONF_CONNECTION: CONNECTION_LOCAL,
        CONF_HOST: HOST,
        CONF_DEVICE_CODE: "TL12345678",
        CONF_NAME: "Front House",
    }
    assert result["result"].unique_id == "TL12345678"
    # It was connected to before being accepted, and given back afterwards.
    net.api_class.assert_called_once()
    assert net.api_class.call_args.args[0] == HOST
    net.probe.get_device.assert_awaited_once()
    net.probe.async_close.assert_awaited_once()
    # Already identified by the search, so not asked a second time.
    assert net.discover.await_count == 1


async def test_typed_address_is_asked_who_it_is(hass):
    with _network(unicast={HOST: FRONT}) as net:
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Front House"
    assert result["data"][CONF_DEVICE_CODE] == "TL12345678"
    assert result["result"].unique_id == "TL12345678"
    assert net.discover.await_args.args[0] == [HOST]


async def test_controller_that_cannot_be_identified_goes_by_its_address(hass):
    """Discovery does not get through everywhere; the connection is enough."""
    with _network():
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert result["title"] == "Trimlight Edge (192.168.1.50)"
    assert result["data"] == {
        CONF_CONNECTION: CONNECTION_LOCAL,
        CONF_HOST: HOST,
        CONF_DEVICE_CODE: None,
        CONF_NAME: "Trimlight Edge (192.168.1.50)",
    }
    assert result["result"].unique_id == HOST


async def test_typed_address_is_stripped_of_whitespace(hass):
    with _network(unicast={HOST: FRONT}) as net:
        result = await _start_local(hass)
        result = await _submit(hass, result, f"  {HOST}\n")
    assert result["data"][CONF_HOST] == HOST
    assert net.api_class.call_args.args[0] == HOST


# ---------------------------------------------------------------------- #
# Errors                                                                   #
# ---------------------------------------------------------------------- #


@pytest.mark.parametrize(
    ("error", "key"),
    [
        (TrimlightLocalConnectError("Cannot connect"), "cannot_connect_local"),
        (TrimlightLocalNoAnswerError("did not answer"), "no_answer"),
        (RuntimeError("boom"), "unknown"),
    ],
)
async def test_connection_problems_are_explained(hass, error, key):
    with _network(probe_error=error) as net:
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "local"
    assert result["errors"] == {"base": key}
    net.probe.async_close.assert_awaited_once()
    net.setup.assert_not_called()


async def test_unexpected_error_is_logged(hass, caplog):
    with _network(probe_error=RuntimeError("boom")), caplog.at_level(logging.ERROR):
        result = await _start_local(hass)
        await _submit(hass, result, HOST)
    assert "Unexpected error connecting to the controller" in caplog.text


async def test_form_keeps_the_address_after_an_error(hass):
    with _network(probe_error=TrimlightLocalNoAnswerError("busy")):
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)
    (key,) = result["data_schema"].schema
    assert key.description == {"suggested_value": HOST}


async def test_second_attempt_after_an_error_succeeds(hass):
    """Closing the Trimlight app and pressing Submit again is the usual fix."""
    with _network(
        unicast={HOST: FRONT}, probe_error=TrimlightLocalNoAnswerError("busy")
    ) as net:
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)
        assert result["errors"] == {"base": "no_answer"}

        net.probe.get_device.side_effect = None
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.CREATE_ENTRY


# ---------------------------------------------------------------------- #
# Controllers that are already set up                                      #
# ---------------------------------------------------------------------- #


async def test_known_controller_at_a_new_address_has_its_address_updated(hass):
    """Adding it again is how a controller whose address changed is fixed."""
    entry = _local_entry()
    entry.add_to_hass(hass)
    moved = DiscoveredController("192.168.1.77", FRONT.device_code, FRONT.name)

    with _network(unicast={"192.168.1.77": moved}):
        result = await _start_local(hass)
        result = await _submit(hass, result, "192.168.1.77")
        await hass.async_block_till_done()

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert entry.data[CONF_HOST] == "192.168.1.77"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_address_set_up_before_it_could_be_identified_is_not_added_twice(hass):
    _local_entry(
        unique_id=HOST,
        data={CONF_CONNECTION: CONNECTION_LOCAL, CONF_HOST: HOST, CONF_DEVICE_CODE: None},
    ).add_to_hass(hass)

    with _network(unicast={HOST: FRONT}):
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_cloud_and_local_entries_for_one_home_coexist(hass):
    """Someone moving from the cloud to local has both for a while."""
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="my_client_id",
        data={CONF_CLIENT_ID: "my_client_id", CONF_CLIENT_SECRET: "secret"},
    ).add_to_hass(hass)

    with _network(broadcast=[FRONT]):
        result = await _start_local(hass)
        result = await _submit(hass, result, HOST)

    assert result["type"] == FlowResultType.CREATE_ENTRY
    assert len(hass.config_entries.async_entries(DOMAIN)) == 2


# ---------------------------------------------------------------------- #
# Changing the address                                                     #
# ---------------------------------------------------------------------- #


async def _start_reconfigure(hass, entry):
    return await hass.config_entries.flow.async_init(
        DOMAIN,
        context={
            "source": config_entries.SOURCE_RECONFIGURE,
            "entry_id": entry.entry_id,
        },
    )


async def test_reconfigure_shows_the_current_address(hass):
    entry = _local_entry()
    entry.add_to_hass(hass)
    with _network():
        result = await _start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    (key,) = result["data_schema"].schema
    assert key.description == {"suggested_value": HOST}


async def test_reconfigure_takes_a_new_address(hass):
    entry = _local_entry()
    entry.add_to_hass(hass)
    moved = DiscoveredController("192.168.1.77", FRONT.device_code, FRONT.name)

    with (
        _network(unicast={"192.168.1.77": moved}) as net,
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        result = await _start_reconfigure(hass, entry)
        result = await _submit(hass, result, " 192.168.1.77 ")

    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.77"
    # Everything else about the entry, its identity included, is unchanged.
    assert entry.data[CONF_DEVICE_CODE] == FRONT.device_code
    assert entry.unique_id == FRONT.device_code
    reload.assert_awaited_once_with(entry.entry_id)
    assert net.api_class.call_args.args[0] == "192.168.1.77"


async def test_reconfigure_accepts_an_address_that_will_not_identify_itself(hass):
    entry = _local_entry()
    entry.add_to_hass(hass)
    with (
        _network(),
        patch.object(hass.config_entries, "async_reload", AsyncMock()),
    ):
        result = await _start_reconfigure(hass, entry)
        result = await _submit(hass, result, "192.168.1.77")
    assert result["reason"] == "reconfigure_successful"
    assert entry.data[CONF_HOST] == "192.168.1.77"


async def test_reconfigure_refuses_another_controller(hass):
    """Its lights would end up under this controller's entity and automations."""
    entry = _local_entry()
    entry.add_to_hass(hass)
    with (
        _network(unicast={GARAGE.host: GARAGE}),
        patch.object(hass.config_entries, "async_reload", AsyncMock()) as reload,
    ):
        result = await _start_reconfigure(hass, entry)
        result = await _submit(hass, result, GARAGE.host)

    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "different_controller"}
    assert entry.data[CONF_HOST] == HOST
    reload.assert_not_awaited()


async def test_reconfigure_reports_a_controller_it_cannot_reach(hass):
    entry = _local_entry()
    entry.add_to_hass(hass)
    with _network(probe_error=TrimlightLocalConnectError("Cannot connect")):
        result = await _start_reconfigure(hass, entry)
        result = await _submit(hass, result, "192.168.1.77")
    assert result["type"] == FlowResultType.FORM
    assert result["errors"] == {"base": "cannot_connect_local"}
    assert entry.data[CONF_HOST] == HOST


async def test_reconfigure_is_for_local_controllers_only(hass):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="my_client_id",
        data={CONF_CLIENT_ID: "my_client_id", CONF_CLIENT_SECRET: "secret"},
    )
    entry.add_to_hass(hass)
    with _network():
        result = await _start_reconfigure(hass, entry)
    assert result["type"] == FlowResultType.ABORT
    assert result["reason"] == "reconfigure_cloud"


# ---------------------------------------------------------------------- #
# Wording                                                                  #
# ---------------------------------------------------------------------- #


def test_every_step_error_and_abort_has_its_text():
    """A key with no translation shows up in the dialog as the bare key."""
    import json
    import pathlib

    import custom_components.trimlight as integration

    strings = json.loads(
        (pathlib.Path(integration.__file__).parent / "strings.json").read_text()
    )["config"]
    assert set(strings["step"]) == {
        "user",
        "local",
        "cloud",
        "reconfigure",
        "reauth_confirm",
    }
    assert set(strings["step"]["user"]["menu_options"]) == {"local", "cloud"}
    assert {
        "cannot_connect",
        "invalid_auth",
        "cannot_connect_local",
        "no_answer",
        "different_controller",
        "unknown",
    } == set(strings["error"])
    assert {
        "already_configured",
        "reauth_successful",
        "reauth_failed",
        "reconfigure_successful",
        "reconfigure_failed",
        "reconfigure_cloud",
    } == set(strings["abort"])
