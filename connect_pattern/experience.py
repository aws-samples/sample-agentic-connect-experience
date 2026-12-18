"""``Experience``: one thing a caller can do, whatever the business is.

An experience is the smallest unit a caller can reach. It bundles the pieces
that always go together:

- an AI agent: its prompt, its tools, the knowledge base it searches, and the
  security profile that lets it use them;
- the language rows it greets and speaks with, one per country code;
- the contact flow that connects a caller to that agent.

Nothing here knows what the agent is for. The use case is entirely in what is
passed in: the prompt, the tools, the documents and the language rows.

An experience creates everything it owns under itself and only reads from the
``ConnectPattern``. It can therefore live in the stack of the pattern or in a
stack of its own, which is then deployed and destroyed independently.
"""

from typing import Dict, Mapping, Optional, Sequence

from aws_cdk import (
    Fn,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    custom_resources as cr,
)
from constructs import Construct

from .agents import create_agent, create_agent_security_profile
from .construct import ConnectPattern
from .contact_flows import (
    AGENTIC_VOICE_FLOW_PATH,
    DEFAULT_SESSION_DATA,
    content_fingerprint,
    render_flow_template,
)
from .data_tables import create_language_table
from .instance import deployment_id
from .knowledge_base import KnowledgeBase
from .mcp_tools import register_lambda_tool
from .props import ConnectPatternProps
from .voice import TurnTaking, set_voice_designer_metadata, set_voice_parameters


class Experience(Construct):
    def __init__(
            self,
            scope: Construct,
            construct_id: str,
            *,
            pattern: ConnectPattern,
            prompt: str,
            languages: Dict[str, Dict[str, str]],
            time_zone: str,
            name: Optional[str] = None,
            model_id: Optional[str] = None,
            tools: Sequence[ConnectPatternProps.McpTool] = (),
            knowledge_base: Optional[KnowledgeBase] = None,
            phone_number: Optional[connect.CfnPhoneNumber] = None,
            turn_taking: Optional[TurnTaking] = None,
            fallback_country_code: Optional[str] = None,
            flow_template: Optional[str] = None,
            session_data: Optional[Mapping[str, str]] = None,
    ):
        """
        :param pattern: the ``ConnectPattern`` this experience belongs to.
        :param prompt: the agent's orchestration prompt (YAML). Write it by
            hand or with ``connect_pattern.prompts.voice_agent_prompt``.
        :param languages: one row per country calling code (``"+34"``), with
            the columns the flow reads: language, voices, welcome prompt, error
            message. Every row needs the same columns.
        :param time_zone: time zone of the language table (``"Europe/Madrid"``).
        :param name: name of the experience and of its contact flow. The agent
            is ``<name>Agent-<suffix>`` and the language table
            ``<name>DataTable``; the suffix is 8 characters that are new with
            every deployment of the stack. Defaults to the construct ID.
            Unique within the pattern.
        :param model_id: model that runs the agent. Defaults to the default of
            ``ConnectPatternProps.Prompt``.
        :param tools: Lambda functions the agent can call as MCP tools.
        :param knowledge_base: documents the agent can search.
        :param phone_number: a phone number this experience answers. A number
            is answered by one experience.
        :param turn_taking: how the bot listens in this experience. Defaults
            to the turn-taking of the pattern's voice profile.
        :param fallback_country_code: the language row used when the caller's
            country has none. Defaults to the fallback of the pattern.
        :param flow_template: contact flow template. Defaults to the agentic
            voice flow shipped with the pattern (see ``contact_flows.py``).
        :param session_data: ``{{$.Custom.<name>}}`` prompt variables and the
            flow values they take. Defaults to the language name and the
            customer's address.
        """
        super().__init__(scope, construct_id)

        self.name = name or construct_id
        self.pattern = pattern

        fallback_country_code = fallback_country_code or pattern.country_code_detection_fallback

        # The flow reads the fallback row whenever it cannot tell the caller's
        # country, so the row must exist.
        if fallback_country_code not in languages:
            raise ValueError(
                f"Experience '{self.name}' has no language row for the fallback country code "
                f"'{fallback_country_code}'."
            )

        language_table = ConnectPatternProps.DataTable(
            name=f"{self.name}DataTable",
            time_zone=time_zone,
            table_definition=languages,
        )

        pattern.register_experience(self)

        # The agent, its prompt, its security profile and its tool gateways
        # have names that must be unique in the assistant, the instance or the
        # account. A suffix that is new with every deployment of the stack lets
        # an experience be destroyed and deployed again, also when a failed
        # deployment left something behind under the old name.
        name_suffix = f"-{deployment_id(self)}"

        self.data_table = create_language_table(self, pattern.instance, language_table)

        mcp_tools = [
            register_lambda_tool(
                self, pattern.instance, pattern.gateway_audience_updater, tool,
                name_prefix=self.name,
                name_suffix=name_suffix,
            )
            for tool in tools
        ]

        prompt_props = {"name": f"{self.name}Prompt", "text": prompt}

        if model_id:
            prompt_props["model_id"] = model_id

        self.agent, self.agent_version = create_agent(
            self, pattern.instance, pattern.assistant, pattern.assistant_association,
            ConnectPatternProps.Agent(
                name=f"{self.name}Agent",
                prompt=ConnectPatternProps.Prompt(**prompt_props),
            ),
            mcp_tools,
            knowledge_base.association if knowledge_base else None,
            name_suffix=name_suffix,
        )

        create_agent_security_profile(
            self, pattern.instance, self.agent, mcp_tools,
            name=f"{self.name}Agent",
            name_suffix=name_suffix,
        )

        self.contact_flow = self._create_contact_flow(
            template=flow_template,
            country_codes=language_table.country_codes,
            fallback_country_code=fallback_country_code,
            turn_taking=turn_taking or pattern.voice.turn_taking,
            session_data=session_data,
        )

        if phone_number:
            self.answer_calls_to(phone_number)

    def _create_contact_flow(
            self,
            *,
            template: Optional[str],
            country_codes: Sequence[str],
            fallback_country_code: str,
            turn_taking: TurnTaking,
            session_data: Optional[Mapping[str, str]],
    ) -> connect.CfnContactFlow:
        """Fill in the placeholders of the template (see ``contact_flows.py``):

        - ``${CONTACT_FLOW_NAME}``: the name of the experience
        - ``${WISDOM_ASSISTANT_ARN}``: the assistant
        - ``${AI_AGENT_VERSION_ARN}`` and ``${AI_AGENT_NAME}``: the agent
        - ``${LEX_BOT_ALIAS_ARN}``, ``${LEX_BOT_ALIAS_NAME}`` and ``${LEX_BOT_NAME}``: the Lex bot
        - ``${DATA_TABLE_ID}`` and ``${DATA_TABLE_NAME}``: the language table
        - ``${SESSION_DATA_UPDATER_FUNC_ARN}`` and ``..._FUNC_NAME``: the Lambda that
          sets the session data
        - ``${COUNTRY_CODE_EXTRACTOR_FUNC_ARN}`` and ``..._FUNC_NAME``: the Lambda that
          finds the country code
        - ``${ESCALATION_QUEUE_ARN}`` and ``${ESCALATION_QUEUE_NAME}``: the escalation
          queue (the pattern must have one)
        - ``${ESCALATION_HOLD_FLOW_ARN}`` and ``${ESCALATION_HOLD_FLOW_NAME}``: the
          flow a caller waits in after an escalation
        - ``"${SESSION_DATA_ATTRS}"``: the session data
        - ``"${COUNTRY_CODE_ATTRS}"``: the country codes that have a language
          row, and the fallback
        - ``"${LEX_SESSION_ATTRS}"``: the Lex session attributes of "Get customer
          input": the agent, the session, and the turn-taking
        - ``"${VOICE_PARAMETERS}"``: the "Set voice" parameters of the voice provider
        - ``"${TTS_PARAMETERS}"``: what the flow designer needs to display "Set voice"
        """
        pattern = self.pattern
        secret = pattern.voice_provider_secret

        values = {
            "WISDOM_ASSISTANT_ARN": pattern.assistant.attr_assistant_arn,
            "LEX_BOT_ALIAS_ARN": pattern.bot_alias.attr_arn,
            "LEX_BOT_ALIAS_NAME": pattern.bot_alias.bot_alias_name,
            "LEX_BOT_NAME": pattern.lex_bot_name,
            "AI_AGENT_VERSION_ARN": self.agent.attr_ai_agent_arn,
            "AI_AGENT_NAME": self.agent.name,
            "SESSION_DATA_UPDATER_FUNC_ARN": pattern.session_data_updater_func.function_arn,
            "SESSION_DATA_UPDATER_FUNC_NAME": pattern.session_data_updater_func.function_name,
            "COUNTRY_CODE_EXTRACTOR_FUNC_ARN": pattern.country_code_extractor_func.function_arn,
            "COUNTRY_CODE_EXTRACTOR_FUNC_NAME": pattern.country_code_extractor_func.function_name,
            "SESSION_DATA_ATTRS": dict(DEFAULT_SESSION_DATA if session_data is None else session_data),
            "COUNTRY_CODE_ATTRS": {
                "supported_country_codes": ",".join(country_codes),
                "fallback_country_code": fallback_country_code,
            },
            "LEX_SESSION_ATTRS": {
                "x-amz-lex:q-in-connect:ai-agent-arn": self.agent.attr_ai_agent_arn,
                "x-amz-lex:q-in-connect:session-arn": "$.Wisdom.SessionArn",
                **turn_taking.lex_session_attributes(),
            },
            "VOICE_PARAMETERS": set_voice_parameters(
                pattern.voice_provider,
                secret.secret_arn if secret else None,
            ),
            "TTS_PARAMETERS": set_voice_designer_metadata(pattern.voice_provider),
            "CONTACT_FLOW_NAME": self.name,
            "DATA_TABLE_NAME": self.data_table.name,
            "DATA_TABLE_ID": Fn.select(3, Fn.split("/", self.data_table.attr_arn)),
        }

        if pattern.escalation_queue:
            values["ESCALATION_QUEUE_ARN"] = pattern.escalation_queue.attr_queue_arn
            values["ESCALATION_QUEUE_NAME"] = pattern.escalation_queue.name
            values["ESCALATION_HOLD_FLOW_ARN"] = pattern.escalation_hold_flow.attr_contact_flow_arn
            values["ESCALATION_HOLD_FLOW_NAME"] = pattern.escalation_hold_flow.name

        if template is None:
            template = AGENTIC_VOICE_FLOW_PATH.read_text()

        content = render_flow_template(template, values)

        return connect.CfnContactFlow(
            self, "ContactFlow",
            description=content_fingerprint(Stack.of(self), content),
            instance_arn=pattern.instance.attr_arn,
            name=self.name,
            content=content,
            type="CONTACT_FLOW",
            state="ACTIVE",
        )

    def answer_calls_to(self, phone_number: connect.CfnPhoneNumber) -> None:
        """Make this experience answer the calls to ``phone_number``."""
        self.pattern.register_phone_number_owner(self, phone_number)

        physical_id = cr.PhysicalResourceId.of(f"{phone_number.node.id}-flow-association")

        associate = cr.AwsSdkCall(
            service="Connect",
            action="associatePhoneNumberContactFlow",
            parameters={
                "PhoneNumberId": phone_number.attr_phone_number_arn,
                "InstanceId": self.pattern.instance.attr_arn,
                "ContactFlowId": self.contact_flow.attr_contact_flow_arn,
            },
            physical_resource_id=physical_id,
        )

        association = cr.AwsCustomResource(
            self, "PhoneNumberAssociation",
            on_create=associate,
            on_update=associate,
            on_delete=cr.AwsSdkCall(
                service="Connect",
                action="disassociatePhoneNumberContactFlow",
                parameters={
                    "PhoneNumberId": phone_number.attr_phone_number_arn,
                    "InstanceId": self.pattern.instance.attr_arn,
                },
                physical_resource_id=physical_id,
                # Nothing to undo when the number was never associated.
                ignore_error_codes_matching="InvalidParameterException|InvalidRequestException|ResourceNotFoundException",
            ),
            policy=cr.AwsCustomResourcePolicy.from_statements([
                iam.PolicyStatement(
                    actions=[
                        "connect:AssociatePhoneNumberContactFlow",
                        "connect:DisassociatePhoneNumberContactFlow",
                    ],
                    # Not narrowed to the number and the flow: that form has
                    # not been through a deployment, and this one has.
                    resources=["*"],
                )
            ]),
        )

        association.node.add_dependency(self.contact_flow)
