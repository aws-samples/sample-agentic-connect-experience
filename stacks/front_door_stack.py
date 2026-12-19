"""Front door: finds out what a customer needs and transfers them to the
experience that deals with it.

The phone number is answered by the sign-up experience, whose flow hands
every caller who has an account straight to this one (see
``sign_up_stack.py``). So this is what a customer hears when they call.

Its agent has no documents and no tools of its own, only one tool for each
experience it can transfer a caller to. It listens to what the caller wants
and transfers them. The other experience takes the call from there: the
caller hears its voice and talks to its agent, which knows what was said.
When to transfer a caller to which experience is written in
``assets/front_door/transfers.json``, one text per experience.

Call the number, or try it from the terminal:
python scripts/try_agent.py --contact last --experience FrontDoor "Mi cargador muestra un error"
"""

from typing import Sequence

from aws_cdk import Stack
from constructs import Construct

from connect_pattern import Experience, Transfer
from connect_pattern.prompts import voice_agent_prompt

from .common import AGENT_MODEL_ID, ASSETS_PATH, SESSION_DATA, SESSION_VARIABLES, TIME_ZONE, read_json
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
        """``experiences`` are the ones callers are transferred to. Each needs
        its text in ``transfers.json``, under its name."""
        super().__init__(scope, construct_id, **kwargs)

        when = read_json(CONTENT_PATH / "transfers.json")

        self.experience = Experience(
            self, "FrontDoor",
            pattern=shared.connect_pattern,
            prompt=voice_agent_prompt(
                role=(CONTENT_PATH / "role.txt").read_text(),
                instructions=(CONTENT_PATH / "instructions.txt").read_text(),
                session_variables=SESSION_VARIABLES,
            ),
            model_id=AGENT_MODEL_ID,
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
            session_data=SESSION_DATA,
            transfers=[Transfer(experience, when=when[experience.name]) for experience in experiences],
        )
