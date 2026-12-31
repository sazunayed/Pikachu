import logging
import sys
from pathlib import Path

from dotenv import load_dotenv
from livekit import rtc
from livekit.agents import (
    Agent,
    AgentServer,
    AgentSession,
    JobContext,
    cli,
    room_io,
)
from livekit.plugins import ai_coustics, google

logger = logging.getLogger("agent")

load_dotenv(".env.local")

# Browser control is optional: it needs browser.py and tools.py next to this file.
sys.path.insert(0, str(Path(__file__).resolve().parent))
from google_tools import GoogleWorkspaceTools  # noqa: E402
from local_tools import LocalTools  # noqa: E402
from prompts import (  # noqa: E402
    BASE_INSTRUCTIONS,
    BROWSER_INSTRUCTIONS,
    GOOGLE_INSTRUCTIONS,
    LOCAL_INSTRUCTIONS,
)

try:
    from browser import BrowserManager
    from tools import PlaywrightTools
except ImportError as exc:
    logger.warning("Browser tools are disabled: %s", exc)
    BrowserManager = PlaywrightTools = None


class Assistant(Agent):
    def __init__(self, browser=None, local_tools=None, google_tools=None) -> None:
        tools = []
        instructions = BASE_INSTRUCTIONS
        if browser:
            tools.extend(PlaywrightTools(browser).get_tools())
            instructions += BROWSER_INSTRUCTIONS
        if local_tools:
            tools.extend(local_tools.get_tools())
            instructions += LOCAL_INSTRUCTIONS
        if google_tools:
            tools.extend(google_tools.get_tools())
            instructions += GOOGLE_INSTRUCTIONS
        super().__init__(
            llm=google.realtime.RealtimeModel(
                model="gemini-3.8-live",
                voice="Enceladus",
            ),
            instructions=instructions,
            tools=tools,
        )


server = AgentServer()


@server.rtc_session(agent_name="pikachu")
async def my_agent(ctx: JobContext):
    ctx.log_context_fields = {"room": ctx.room.name}

    @ctx.room.on("track_subscribed")
    def on_track(track, publication, participant):
        if track.kind == rtc.TrackKind.KIND_VIDEO:
            logger.info("VIDEO TRACK RECEIVED")

    browser = None
    if BrowserManager is not None:
        browser = BrowserManager()
        ctx.add_shutdown_callback(browser.close)

    local_tools = LocalTools()
    google_tools = GoogleWorkspaceTools()

    # Gemini Live handles speech recognition, turn detection and speech itself.
    session = AgentSession()

    await session.start(
        agent=Assistant(browser, local_tools, google_tools),
        room=ctx.room,
        room_options=room_io.RoomOptions(
            video_input=True,
            audio_input=room_io.AudioInputOptions(
                noise_cancellation=ai_coustics.audio_enhancement(
                    model=ai_coustics.EnhancerModel.QUAIL_VF_S
                ),
            ),
        ),
    )

    await ctx.connect()

    await session.generate_reply(instructions="Greet the user and offer to help.")


if __name__ == "__main__":
    cli.run_app(server)
