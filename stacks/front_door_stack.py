"""Front door: answers the phone number and hands each caller to the
experience that deals with what they need.

Its agent has no tools and no documents of its own. It listens to what the
caller wants and passes the conversation to the agent of another experience,
which talks to the caller from then on and gives the conversation back when
it is done. When to pass a caller to which experience is written in
``assets/front_door/handoffs.json``, one text per experience.

Call the number, or try it from the terminal:
python scripts/try_agent.py --contact last --experience FrontDoor "Mi cargador muestra un error"
"""

from typing import Sequence

from aws_cdk import Stack
from constructs import Construct

from connect_pattern import Experience, Handoff
from connect_pattern.prompts import voice_agent_prompt

from .common import AGENT_MODEL_ID, ASSETS_PATH, TIME_ZONE, read_json
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "front_door"


class FrontDoorStack(Stack):
    def __init__(
            self,
            scope: Construct,
            construct_id: str,
            *,
            shared: SharedStack,
            experiences: Sequence[Experience],
            **kwargs,
    ):
        """``experiences`` are the ones callers are handed to. Each needs its
        text in ``handoffs.json``, under its name."""
        super().__init__(scope, construct_id, **kwargs)

        when = read_json(CONTENT_PATH / "handoffs.json")

        self.experience = Experience(
            self, "FrontDoor",
            pattern=shared.connect_pattern,
            prompt=voice_agent_prompt(
                role=(CONTENT_PATH / "role.txt").read_text(),
                instructions=(CONTENT_PATH / "instructions.txt").read_text(),
                # When another agent gives the conversation back, the goodbye
                # has been said: this agent must be able to end the call
                # without adding a word.
                message_prefill=False,
            ),
            model_id=AGENT_MODEL_ID,
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
            phone_number=shared.connect_pattern.phone_number,
            handoffs=[Handoff(experience, when=when[experience.name]) for experience in experiences],
        )
