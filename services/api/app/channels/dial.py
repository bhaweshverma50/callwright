"""003's ``OutboundDialProvider`` (010 T032): what a ``sip_outbound`` claim dials, the number's
outbound trunk, the two numbers and the ring timeout stored on the call. The same trunk dials the
destination of a warm transfer."""

from __future__ import annotations

from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.calls.ports import OutboundDial
from app.channels.phone_numbers.models import PhoneNumber


class SipOutboundDial:
    async def trunk_id(self, session: AsyncSession, call: Any) -> str | None:
        number = await session.get(PhoneNumber, call.phone_number_id) if call.phone_number_id else None
        return number.lk_outbound_trunk_id if number is not None else None

    async def dial_spec(self, session: AsyncSession, call: Any) -> OutboundDial | None:
        trunk_id = await self.trunk_id(session, call)
        if trunk_id is None or not call.to_number or not call.from_number:
            return None
        return OutboundDial(
            sip_trunk_id=trunk_id,
            to_number=call.to_number,
            from_number=call.from_number,
            ring_timeout_s=int(call.ring_timeout_s or 30),
        )
