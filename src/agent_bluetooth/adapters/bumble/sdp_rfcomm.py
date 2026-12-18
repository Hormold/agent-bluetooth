"""SDP lookup for an RFCOMM channel by service class UUID.

Bumble's own `rfcomm.find_rfcomm_channels()` (still in bumble 0.0.236) sends
`attribute_ids=[0x0004, 0x0001]` in descending order, violating Bluetooth Core
Spec Vol 3 Part B §4.7.2 (AttributeIDList must be ascending). Strict stacks
like iOS drop `0x0001`, making PBAP and MAP fail with "no service". Querying
SDP directly with ascending `[0x0001, 0x0004]` works on both iOS and Android.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from bumble import core, sdp

if TYPE_CHECKING:
    from bumble.core import UUID
    from bumble.device import Connection

_RFCOMM_DESCRIPTOR_LEN = 2


async def find_rfcomm_channel(connection: Connection, service_uuid: UUID) -> int | None:
    """Return the RFCOMM channel advertising `service_uuid`, or None."""
    async with sdp.Client(connection) as sdp_client:
        records = await sdp_client.search_attributes(
            uuids=[service_uuid],
            attribute_ids=[
                sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID,  # 0x0001
                sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID,  # 0x0004
            ],
        )
    for attributes in records:
        if (channel := _channel_from_record(attributes, service_uuid)) is not None:
            return channel
    return None


def _channel_from_record(attributes: list[sdp.ServiceAttribute], service_uuid: UUID) -> int | None:
    classes: list[object] = []
    channel: int | None = None
    for attr in attributes:
        if attr.id == sdp.SDP_SERVICE_CLASS_ID_LIST_ATTRIBUTE_ID:
            classes = [item.value for item in attr.value.value]
        elif attr.id == sdp.SDP_PROTOCOL_DESCRIPTOR_LIST_ATTRIBUTE_ID:
            channel = _extract_rfcomm_channel(attr.value.value)
    if channel is None or (classes and service_uuid not in classes):
        return None
    return channel


def _extract_rfcomm_channel(descriptors: list[sdp.DataElement]) -> int | None:
    for proto in descriptors:
        items = proto.value
        if (
            isinstance(items, list)
            and len(items) >= _RFCOMM_DESCRIPTOR_LEN
            and items[0].value == core.BT_RFCOMM_PROTOCOL_ID
            and isinstance(items[1].value, int)
        ):
            return items[1].value
    return None
