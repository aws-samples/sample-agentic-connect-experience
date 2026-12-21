"""Customer support: answers questions from the support articles, and tells
customers what is on file about them.

Its agent is the one of the sample that is given business context: before
every answer, Connect reads the customer profile of the caller and puts it
into the agent's prompt, where the prompt names it. That is all it takes for
the agent to know the customer's name, their account number and their last
call: no tool, and nothing the flow passes field by field.

Callers reach it through the front door, which answers the customers and
hands them over. The outbound caller of the shared stack reaches it too:
{"customer_phone": "+34600000000", "experience": "CustomerSupport"}
"""

from aws_cdk import Stack
from constructs import Construct

from connect_pattern import BusinessContext, Experience

from .common import AGENT_MODEL_ID, ASSETS_PATH, SESSION_DATA, TIME_ZONE, read_json
from .shared_stack import SharedStack

CONTENT_PATH = ASSETS_PATH / "customer_support"


class CustomerSupportStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, *, shared: SharedStack, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        self.experience = Experience(
            self, "CustomerSupport",
            pattern=shared.connect_pattern,
            prompt=(CONTENT_PATH / "prompt.yaml").read_text(),
            model_id=AGENT_MODEL_ID,
            knowledge_base=shared.support_articles,
            languages=read_json(CONTENT_PATH / "languages.json"),
            time_zone=TIME_ZONE,
            session_data=SESSION_DATA,
            # The customer profile of the caller: the prompt names it as
            # {{$.SessionContext.customer}}, and rule 10 says what it is for.
            context=[BusinessContext()],
        )
