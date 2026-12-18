"""A LiveKit voice agent that answers and places calls on your own phone.

agent-bluetooth puts each call in a LiveKit room, with the handset as a SIP
participant (identity "phone", sip.* attributes). So this is a regular LiveKit
telephony agent, following LiveKit's outbound-calls guide:

- Inbound: the daemon opens a room and dispatches this agent. It greets the
  caller (by name when they are in your contacts).
- Outbound: dispatch this agent with {"phone_number": ..., "task": ...}. It asks
  agent-bluetooth to dial into its room (where a SIP trunk would use
  CreateSIPParticipant), waits for sip.callStatus == "active", lets the other
  side speak first, and works on the task.

While the call runs, the owner can step in:

- `agent-bluetooth say "..."`: a data message on topic "owner"; the agent
  stops what it was saying and says that instead, in its own voice.
- Joining the room (the Mac app's Take over, or `agent-bluetooth join`): the
  agent announces the owner and goes quiet; when the owner leaves, it picks
  the call back up.

When the call ends, the transcript is written to ./calls/<room>.json and a
one-line outcome is posted to the daemon as a call.summary event, which its
sinks (Telegram, webhook) and automations deliver.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from http import HTTPStatus
from pathlib import Path
from typing import TYPE_CHECKING, Any

import aiohttp
from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    function_tool,
    get_job_context,
    room_io,
)
from livekit.agents.beta.tools import EndCallTool
from livekit.plugins import openai

if TYPE_CHECKING:
    from livekit.agents import JobContext

load_dotenv()
log = logging.getLogger("phone-agent")

AGENT_NAME = "phone-agent"
PHONE = "phone"  # identity of the handset in every call room
OWNER_TOPIC = "owner"  # data messages from `agent-bluetooth say`
DAEMON = os.getenv("AGENT_BLUETOOTH_URL", "http://127.0.0.1:8080")
DAEMON_KEY = os.getenv("AGENT_BLUETOOTH_KEY", "")
OWNER = os.getenv("OWNER_NAME", "the owner")
SUMMARY_MODEL = os.getenv("SUMMARY_MODEL", "gpt-5.2").strip()  # set empty to skip summary LLM call
KEY_GAP = float(os.getenv("KEY_GAP", "0.8"))  # seconds between DTMF tones; menus drop fast ones
ANSWER_TIMEOUT = 60  # seconds of ringing before giving up
TRANSCRIPTS = Path("calls")


def _daemon_headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {DAEMON_KEY}"} if DAEMON_KEY else {}


DTMF = {str(n): n for n in range(10)} | {
    "*": 10,
    "#": 11,
    "A": 12,
    "B": 13,
    "C": 14,
    "D": 15,
}


class PhoneAgent(Agent):
    """One agent for both directions. Inbound it is a receptionist; outbound it
    calls on the owner's behalf to get `task` done."""

    def __init__(self, *, number: str, name: str = "", task: str = "") -> None:
        self.number, self.name, self.task = number, name, task
        if task:
            role = (
                f"You are calling {number} on behalf of {OWNER}. Your task: {task}\n"
                "They just picked up. Say who you are and why you're calling. "
                "Stay on the task, confirm details back, "
                "and end the call once it's done or clearly can't be done. "
                "If you reach voicemail, leave one short message and end the call."
            )
        else:
            who = f" It's {name}, from {OWNER}'s contacts." if name else ""
            role = f"You answer {OWNER}'s phone. The caller is {number}.{who}"
        super().__init__(
            instructions=(
                f"{role}\nYou are on a live phone call: one or two short spoken "
                "sentences at a time, no lists or markdown. Use press_keys for "
                "phone menus."
            ),
            tools=[
                EndCallTool(
                    delete_room=True,  # the daemon hangs up once the room is empty
                    end_instructions="Say one short goodbye.",
                )
            ],
        )

    async def on_enter(self) -> None:
        if self.task:
            # Outbound: give them a moment to say "hello?" first.
            await asyncio.sleep(1.5)
            if self.session.user_state != "speaking" and not self._heard_them():
                self._safe_reply("Introduce yourself and say why you're calling.")
            return
        hello = f"Greet {self.name} by first name" if self.name else "Greet the caller"
        self._safe_reply(f"{hello}, say you're {OWNER}'s assistant, ask how you can help.")

    def _safe_reply(self, instructions: str) -> None:
        try:
            self.session.generate_reply(instructions=instructions)
        except RuntimeError:
            log.debug("session already closing; skipped reply", exc_info=True)

    def _heard_them(self) -> bool:
        return any(getattr(i, "role", None) == "user" for i in self.session.history.items)

    @function_tool
    async def press_keys(self, digits: str) -> str:
        """Press keys on the call, e.g. to navigate a phone menu.

        Args:
            digits: Keys in order. Allowed: 0-9, * and #.
        """
        keys = digits.strip().upper()
        if not keys or any(k not in DTMF for k in keys):
            return f"Nothing pressed: use only 0-9, * or #. Got {digits!r}."
        room = get_job_context().room
        for key in keys:
            await room.local_participant.publish_dtmf(code=DTMF[key], digit=key)
            await asyncio.sleep(KEY_GAP)
        return f"Pressed {keys}."

    # the owner steps in ----------------------------------------------------
    def owner_says(self, text: str) -> None:
        """`agent-bluetooth say`: drop the current sentence, say this instead."""
        log.info("owner says: %s", text)
        self.session.interrupt(force=True)
        self._safe_reply(
            f'{OWNER} just told you: "{text}". Act on it right now: say it to the '
            "person on the line in your own words, in the first person, as if you had "
            "meant to all along. Do not mention that you were told or that anyone is typing."
        )

    async def owner_joined(self) -> None:
        """The owner unmuted their mic: stop speaking immediately so they don't
        get talked over, cancel any open ask_owner prompt, and step aside."""
        log.info("owner took over the call; stepping aside")
        if cancel := getattr(self, "cancel_owner_wait", None):
            cancel()
        self.session.interrupt(force=True)
        self.session.input.set_audio_enabled(False)
        self.session.output.set_audio_enabled(False)

    def owner_left(self) -> None:
        log.info("owner muted/left the call; taking it back")
        self.session.input.set_audio_enabled(True)
        self.session.output.set_audio_enabled(True)
        self._safe_reply(f"{OWNER} handed the call back to you. Carry on with the call.")


async def place_call(room: str, number: str) -> None:
    """agent-bluetooth's stand-in for CreateSIPParticipant: dial `number` on the
    phone and join the line into `room` as participant "phone"."""
    async with (
        aiohttp.ClientSession(headers=_daemon_headers()) as http,
        http.post(f"{DAEMON}/api/calls", json={"number": number, "room": room}) as resp,
    ):
        if resp.status != HTTPStatus.OK:
            raise RuntimeError(f"agent-bluetooth: {resp.status} {await resp.text()}")


async def wait_until_answered(ctx: JobContext) -> bool:
    """Like wait_until_answered=True: True once the callee picks up, False on
    hangup or disconnect. The caller bounds the wait with asyncio.timeout."""
    phone = await ctx.wait_for_participant(identity=PHONE)
    status: asyncio.Queue[str] = asyncio.Queue()

    def _changed(changed: dict[str, str], p: rtc.Participant) -> None:
        if p.identity == PHONE and "sip.callStatus" in changed:
            status.put_nowait(changed["sip.callStatus"])

    def _left(p: rtc.RemoteParticipant) -> None:
        if p.identity == PHONE:
            status.put_nowait("hangup")

    def _disconnected(*_: object) -> None:
        status.put_nowait("hangup")

    ctx.room.on("participant_attributes_changed", _changed)
    ctx.room.on("participant_disconnected", _left)
    ctx.room.on("disconnected", _disconnected)
    current = (
        phone.attributes.get("sip.callStatus", "")
        if PHONE in ctx.room.remote_participants
        else "hangup"
    )
    try:
        while current not in ("active", "hangup"):
            current = await status.get()
    finally:
        ctx.room.off("participant_attributes_changed", _changed)
        ctx.room.off("participant_disconnected", _left)
        ctx.room.off("disconnected", _disconnected)
    return current == "active"


async def answered_in_time(ctx: JobContext) -> bool:
    try:
        async with asyncio.timeout(ANSWER_TIMEOUT):
            return await wait_until_answered(ctx)
    except TimeoutError:
        return False


def _is_owner(p: rtc.Participant) -> bool:
    """Anyone in the room who is neither the phone line nor an agent."""
    return p.identity != PHONE and p.kind != rtc.ParticipantKind.PARTICIPANT_KIND_AGENT


def _owner_speaking(room: rtc.Room) -> bool:
    """True when an owner participant has a live (published, unmuted) audio track.
    Agent Phone auto-joins agent calls with mic: false to listen, so joining alone
    must not mute the agent."""
    return any(
        _is_owner(p)
        and any(
            pub.kind == rtc.TrackKind.KIND_AUDIO and not pub.muted
            for pub in p.track_publications.values()
        )
        for p in room.remote_participants.values()
    )


async def serve_owner(ctx: JobContext, agent: PhoneAgent) -> None:
    """Owner lines and mic takeovers arrive as room events; handle them in order
    until the room is gone."""
    inbox: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    on_audio = lambda *_: inbox.put_nowait(("audio", None))  # noqa: E731 - short callback
    ctx.room.on("data_received", lambda packet: inbox.put_nowait(("data", packet)))
    for event_name in (
        "track_published",
        "track_unpublished",
        "track_muted",
        "track_unmuted",
        "participant_disconnected",
    ):
        ctx.room.on(event_name, on_audio)
    ctx.room.on("disconnected", lambda *_: inbox.put_nowait(("gone", None)))
    inbox.put_nowait(("audio", None))  # catch an owner whose mic is already live
    owner_active = False
    while True:
        kind, item = await inbox.get()
        if kind == "gone":
            return
        if kind == "data" and item.topic == OWNER_TOPIC:
            agent.owner_says(str(json.loads(item.data).get("text", "")))
        elif kind == "audio":
            owner_active = await _sync_owner_mic(ctx, agent, active=owner_active)


async def _sync_owner_mic(ctx: JobContext, agent: PhoneAgent, *, active: bool) -> bool:
    speaking = _owner_speaking(ctx.room)
    if speaking and not active:
        await agent.owner_joined()
        return True
    if not speaking and active:
        if PHONE in ctx.room.remote_participants:
            agent.owner_left()
        return False
    return active


# the report ----------------------------------------------------------------
def transcript_lines(session: AgentSession) -> list[str]:
    lines = []
    for item in session.history.items:
        role, text = getattr(item, "role", ""), getattr(item, "text_content", "")
        if role in ("user", "assistant") and text:
            lines.append(f"{'Them' if role == 'user' else 'Agent'}: {text}")
    return lines


async def summarize(task: str, lines: list[str], *, error: str = "") -> str:
    """One or two sentences on what came of the call: the thing that is worth
    a text message to the owner."""
    if not lines:
        if error:
            return f"Call failed: {error}"
        return "Nobody picked up." if task else "The caller hung up before saying anything."
    if not SUMMARY_MODEL:
        return "The call ended; see the transcript."
    client = openai.LLM(model=SUMMARY_MODEL)
    prompt = (
        f"A phone agent made a call for {OWNER}. Task: {task or 'answer the phone'}\n\n"
        + "\n".join(lines)
        + f"\n\nWrite one or two sentences to {OWNER} about what came of the call: what was "
        "agreed, any time, price, name or confirmation number, and anything left for "
        f"{OWNER} to do. Plain text, no preamble, address {OWNER} as 'you'."
    )
    chat = client.chat(chat_ctx=_user_message(prompt))
    text = "".join([chunk.delta.content or "" async for chunk in chat if chunk.delta])
    return text.strip() or "The call ended; see the transcript."


def _user_message(text: str) -> Any:  # noqa: ANN401 - the plugin's ChatContext is not exported for typing
    from livekit.agents import ChatContext  # noqa: PLC0415 - only needed for the report

    chat_ctx = ChatContext()
    chat_ctx.add_message(role="user", content=text)
    return chat_ctx


async def post_summary(room: str, outcome: str, *, details: str = "", transcript: str = "") -> None:
    body = {"room": room, "outcome": outcome, "details": details, "transcript": transcript}
    async with (
        aiohttp.ClientSession(headers=_daemon_headers()) as http,
        http.post(f"{DAEMON}/api/calls/summary", json=body) as resp,
    ):
        if resp.status != HTTPStatus.OK:
            log.warning("summary not accepted: %s %s", resp.status, await resp.text())


async def report(
    ctx: JobContext, session: AgentSession, info: dict[str, Any], *, error: str = ""
) -> None:
    """Shutdown: write the transcript, then tell the daemon how it went."""
    lines = transcript_lines(session)
    path = TRANSCRIPTS / f"{ctx.room.name}.json"
    data = json.dumps({**info, **session.history.to_dict()}, indent=2)
    await asyncio.to_thread(_write_file, path, data)
    log.info("transcript: %s", path)
    try:
        outcome = await summarize(info.get("task", ""), lines, error=error)
    except Exception:  # the report must reach the owner even if the model is down
        log.exception("could not summarize the call")
        outcome = "The call ended; see the transcript."
    await post_summary(
        ctx.room.name, outcome, details="\n".join(lines[-12:]), transcript=str(path.resolve())
    )
    log.info("outcome: %s", outcome)


def _write_file(path: Path, data: str) -> None:
    path.parent.mkdir(exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(data)


def _format_error(err: object) -> str:
    inner = getattr(err, "error", None)
    return str(inner or err)


server = AgentServer(
    host=os.getenv("AGENT_HOST", "127.0.0.1"),
    shutdown_process_timeout=float(os.getenv("AGENT_SHUTDOWN_TIMEOUT", "30")),
)


@server.rtc_session(agent_name=AGENT_NAME)
async def phone_agent(ctx: JobContext) -> None:
    # Dispatch metadata. Ours, to place a call: {"phone_number", "task"}.
    # From the daemon: the call itself ({"number", "direction", "task", ...}).
    meta = json.loads(ctx.job.metadata or "{}")
    dial = meta.get("phone_number")
    task = meta.get("task", "")

    await ctx.connect()
    if dial:
        await place_call(ctx.room.name, dial)
    phone = await ctx.wait_for_participant(identity=PHONE)
    attrs = phone.attributes
    number = dial or attrs.get("sip.phoneNumber") or meta.get("number") or "unknown"

    if dial or attrs.get("phone.direction") == "out":
        if not await answered_in_time(ctx):
            log.info("%s didn't answer", number)
            await post_summary(ctx.room.name, "Nobody picked up.")
            ctx.shutdown()
            return
        log.info("%s answered", number)
        agent = PhoneAgent(number=number, task=task or f"Call {number}.")
    else:
        known = attrs.get("phone.contact") == "true"
        log.info("call from %s", number)
        agent = PhoneAgent(number=number, name=attrs.get("phone.name", "") if known else "")

    # Started once someone's on the line, as LiveKit's outbound guide advises.
    session = AgentSession(llm=openai.realtime.RealtimeModel(voice="marin"))
    errors: list[str] = []

    def _record_error(ev: Any) -> None:  # noqa: ANN401 - livekit CloseEvent/ErrorEvent
        if getattr(ev, "error", None):
            errors.append(_format_error(ev.error))

    session.on("error", _record_error)
    session.on("close", _record_error)
    info = {"number": number, "task": agent.task}
    ctx.add_shutdown_callback(lambda: report(ctx, session, info, error=errors[0] if errors else ""))
    await session.start(
        agent=agent,
        room=ctx.room,
        room_options=room_io.RoomOptions(
            participant_identity=PHONE,
            delete_room_on_close=True,  # session ends for any reason -> line hangs up
        ),
    )
    await serve_owner(ctx, agent)


if __name__ == "__main__":
    from livekit.agents.__main__ import main

    raise SystemExit(main(["start", "--dev"]))
