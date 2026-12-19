"""Sign-up: answers the phone number, and registers a caller whose number
has no account.

Its flow looks every caller up. A caller whose customer profile has an
account number is a customer: the flow hands them to the front door before
it says a word. Anyone else is answered here. The agent asks the caller's
name and registers them with one tool, which puts an account number and the
name on the customer profile of the number the caller is calling from, and
gives the account two chargers to call about (see ``assets/sign_up/tool``).
The agent then transfers the caller to the front door.

Try it from the terminal, with any number:
python scripts/try_agent.py --contact last --experience SignUp --caller +10000000009 "Hola" "Me llamo Ana García"
"""

from aws_cdk import (
    Duration,
    Stack,
    aws_lambda as _lambda,
)
from constructs import Construct

from connect_pattern import ConnectPatternProps, Experience, KnownCallers, Transfer
from connect_pattern.prompts import voice_agent_prompt

from .common import (
    AGENT_MODEL_ID,
    ASSETS_PATH,
    LAMBDA_ARCHITECTURE,
    LAMBDA_RUNTIME,
    SESSION_DATA,
    SESSION_VARIABLES,
    TIME_ZONE,
    read_json,
)
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "sign_up"


class SignUpStack(Stack):
    def __init__(
            self,
            scope: Construct,
            construct_id: str,
            *,
            shared: SharedStack,
            front_door: Experience,
            **kwargs,
    ):
        """``front_door`` is the experience that answers the callers who have
        an account, and the one a caller is transferred to once they are
        registered."""
        super().__init__(scope, construct_id, **kwargs)

        register = _lambda.Function(
            self, "FuncRegisterCustomer",
            runtime=LAMBDA_RUNTIME,
            architecture=LAMBDA_ARCHITECTURE,
            timeout=Duration.seconds(30),
            code=_lambda.Code.from_asset(str(CONTENT_PATH / "tool")),
            handler="index.handler",
            environment={
                "DOMAIN_NAME": shared.connect_pattern.customer_profiles_domain_name,
                "TABLE_NAME": shared.chargers.table_name,
            },
        )

        shared.chargers.grant_read_write_data(register)
        shared.connect_pattern.grant_customer_profiles(
            register, "profile:SearchProfiles", "profile:CreateProfile", "profile:UpdateProfile",
        )

        when = read_json(CONTENT_PATH / "transfers.json")

        self.experience = Experience(
            self, "SignUp",
            pattern=shared.connect_pattern,
            prompt=voice_agent_prompt(
                role=(CONTENT_PATH / "role.txt").read_text(),
                instructions=(CONTENT_PATH / "instructions.txt").read_text(),
                session_variables=SESSION_VARIABLES,
            ),
            model_id=AGENT_MODEL_ID,
            tools=[
                ConnectPatternProps.McpTool(
                    name="REGISTER_CUSTOMER",
                    function=register,
                    schema=CONTENT_PATH / "register_customer_tool_schema.json",
                )
            ],
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
            session_data=SESSION_DATA,
            phone_number=shared.connect_pattern.phone_number,
            # A caller with an account number on their customer profile is
            # not answered here.
            known_callers=KnownCallers(front_door, field="AccountNumber"),
            transfers=[Transfer(front_door, when=when[front_door.name])],
        )
