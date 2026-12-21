"""``Experience``: one thing a caller can do, whatever the business is.

An experience is the smallest unit a caller can reach. It bundles the pieces
that always go together:

- an AI agent: its prompt, its tools, the knowledge base it searches, and the
  security profile that lets it use them;
- the language rows it greets and speaks with, one per country code;
- the contact flow that connects a caller to that agent.

An experience can also pass its callers on to other experiences. That is how
one phone number reaches several experiences. Its agent finds out what the
caller needs, and then:

- ``Transfer``: the caller moves to the other experience. Its contact flow
  takes the call: the caller hears its voice and its greeting, and its agent
  goes on with the conversation;
- ``Handoff``: the other agent joins this experience's conversation, with the
  voice the caller has been hearing, and gives it back when it is done.

An experience can also leave the callers it knows to another experience
before it says a word (``KnownCallers``).

And its agent can be given what Connect has on record about the customer,
without a tool and without the flow passing each field (``BusinessContext``).

Nothing here knows what the agent is for. The use case is entirely in what is
passed in: the prompt, the tools, the documents and the language rows.

An experience creates everything it owns under itself and only reads from the
``ConnectPattern``. It can therefore live in the stack of the pattern or in a
stack of its own, which is then deployed and destroyed independently.
"""

import hashlib
import json
import re
from dataclasses import dataclass
from typing import ClassVar, Dict, Mapping, Optional, Sequence

from aws_cdk import (
    Annotations,
    Fn,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    custom_resources as cr,
)
from constructs import Construct

from .agents import (
    COMPLETE_TOOL,
    ESCALATE_TOOL,
    MAX_HANDOFFS,
    bind_security_profile,
    create_agent,
    create_agent_security_profile,
    create_context_setter,
    create_profile_binder,
    publish_for_handoff,
    security_profile_id,
    set_business_context,
    set_handoffs,
    transfer_tool_name,
)
from .construct import ConnectPattern
from .contact_flows import (
    AGENTIC_VOICE_FLOW_PATH,
    DEFAULT_SESSION_DATA,
    SESSION_VARIABLES_PARAMETER,
    TRANSFERRED_ATTRIBUTE,
    add_call_memory,
    add_escalation_summary,
    add_known_callers,
    add_transfers,
    block_names,
    check_block_names,
    content_fingerprint,
    profile_fields,
    put_customer_on_contact,
    render_flow_template,
    say_last_words,
)
from .data_tables import create_language_table
from .instance import deployment_id
from .knowledge_base import KnowledgeBase
from .mcp_tools import register_lambda_tool
from .prompts import (
    BUSINESS_CONTEXT_VARIABLE,
    HANDOVER_TAG,
    accepts_message_prefill,
    opens_a_message,
    with_last_words_given,
    without_message_prefill,
)
from .props import ConnectPatternProps
from .voice import (
    FALLBACK_VOICE_PROVIDER,
    TurnTaking,
    set_voice_designer_metadata,
    set_voice_parameters,
)


@dataclass(frozen=True)
class Handoff:
    """Another experience this one can hand its callers to.

    The agent of the other experience then talks to the caller, with its own
    prompt and its own tools, until it is done or needs a person. It then
    gives the conversation back, and this experience's agent ends the call or
    escalates it.

    ``when`` is all this experience's agent knows about the other one: when to
    pass the caller on, and what the other agent does and does not do
    ("Transfer the customer to this agent when they ask where an order is.
    The agent looks the order up. Do not use it for returns.").
    """

    experience: "Experience"
    when: str


@dataclass(frozen=True)
class Transfer:
    """Another experience this one can transfer its callers to.

    The caller leaves this experience: the contact flow of the other one
    takes the call from its start. The caller hears the other experience's
    voice say its transfer prompt, and then talks to its agent, which is
    given everything that was said so far. When that agent is done, its own
    flow ends the call or queues the caller for a person; the call does not
    come back.

    ``when`` is what this experience's agent is told about the tool that
    transfers the caller: when to use it, and what the team behind it does
    and does not do ("Use this tool when the customer asks where an order
    is. The orders team looks the order up. Do not use it for returns.").
    """

    experience: "Experience"
    when: str


@dataclass(frozen=True)
class KnownCallers:
    """The callers an experience does not answer itself: the ones it knows.

    The flow of the experience looks every caller up in Customer Profiles by
    the number they are calling from. A caller whose profile has a number in
    ``field`` is handed to the flow of ``experience`` before anything is
    said, and that experience answers them as its own caller. Anyone else is
    answered by this experience.

    That makes this experience the one for callers who are not customers
    yet, on a number whose customers are answered elsewhere.

    ``field`` is a field of the profile that only a customer of yours has a
    number in: a profile alone does not make a customer, since Connect makes
    a profile for every number that calls. The flow can tell that the field
    holds a number of 1 or more, not that it holds any text: use an account
    number made of digits, or an attribute of your own that you set to 1
    (``"Attributes.Customer"``).
    """

    experience: "Experience"
    field: str = "AccountNumber"


# Business context a prompt names: {{$.SessionContext.<key>}}.
_CONTEXT_VARIABLE = re.compile(r"\{\{\$\.SessionContext\.([A-Za-z0-9_]+)\}\}")


@dataclass(frozen=True)
class BusinessContext:
    """What Connect has on record about the customer, given to the agent of
    an experience in every conversation.

    Connect reads the records itself, before the model is asked anything,
    and puts them into the agent's prompt where the prompt names them. The
    agent does not use a tool for it, and the flow does not pass each field.
    The records are those of the customer profile the flow found for the
    caller's number: the name, the phone number, the account number and the
    attributes of the profile. A caller without a profile has none, and the
    agent answers all the same.

    ``key`` is the name the records go by in the prompt:
    ``{{$.SessionContext.<key>}}``. ``voice_agent_prompt`` writes the section
    for it (``business_context=["customer"]``); a prompt written by hand
    names the variable itself, once.

    The records are read before each turn of the agent, so the agent sees
    what changed during the call. With ``every_turn=False`` they are read
    once, when the conversation starts, and stay as they were then.

    ``most_characters`` is how much of the records the agent is given at
    most. Connect gives up to 100,000 characters when it is not said.

    The customer profile is the one source the pattern knows. Connect has
    others (cases, the email or the task of a contact), each of which needs
    more than this to be in place.
    """

    key: str = "customer"
    every_turn: bool = True
    most_characters: Optional[int] = None

    # What Connect calls the source, and what lets an agent view it: a
    # permission of the agent's security profile, by its name in the API.
    SOURCE: ClassVar[str] = "CUSTOMER_PROFILE"
    PERMISSION: ClassVar[str] = "CustomerProfiles.View"
    # As many characters as Connect takes for one source.
    MOST_CHARACTERS: ClassVar[int] = 150000

    def __post_init__(self):
        if not re.fullmatch(r"[A-Za-z0-9_]{1,64}", self.key):
            raise ValueError(f"The key of business context is 1 to 64 letters, digits and underscores: '{self.key}' is not.")

        # A number, and not True: Connect takes neither text nor a truth value here.
        if self.most_characters is not None and (
                type(self.most_characters) is not int or not 1 <= self.most_characters <= self.MOST_CHARACTERS):
            raise ValueError(f"most_characters is a number between 1 and {self.MOST_CHARACTERS}: {self.most_characters!r} is not.")

    @property
    def variable(self) -> str:
        """How a prompt names the records."""
        return BUSINESS_CONTEXT_VARIABLE.format(key=self.key)

    @property
    def entry(self) -> dict:
        """The source as the configuration of an agent has it in the Connect API."""
        request = {"dataRequestType": self.SOURCE}

        if self.most_characters is not None:
            request["maxSingleContextCharacters"] = self.most_characters

        return {
            "destinationConfiguration": {"destinationType": "CONTEXT_DATA", "destination": {"contextData": {"key": self.key}}},
            "dataConfiguration": {
                "contextFulfillmentTiming": "BEFORE_EACH_TURN" if self.every_turn else "SESSION_INITIALIZATION",
                "contextFulfillmentConfiguration": {"dataRequestFulfillmentConfiguration": request},
            },
        }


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
            handoffs: Sequence[Handoff] = (),
            transfers: Sequence[Transfer] = (),
            known_callers: Optional[KnownCallers] = None,
            turn_taking: Optional[TurnTaking] = None,
            fallback_country_code: Optional[str] = None,
            flow_template: Optional[str] = None,
            session_data: Optional[Mapping[str, str]] = None,
            flow_says_last_words: Optional[bool] = None,
            context: Sequence[BusinessContext] = (),
    ):
        """
        :param pattern: the ``ConnectPattern`` this experience belongs to.
        :param prompt: the agent's orchestration prompt (YAML). Write it by
            hand or with ``connect_pattern.prompts.voice_agent_prompt``.
        :param languages: one row per country calling code (``"+34"``), with
            the columns the flow reads: language, voices, welcome prompt, error
            message. Every row needs the same columns. A row can also have a
            ``transfer_prompt``: what a caller hears instead of the welcome
            prompt when another experience transfers them to this one
            (without it they hear the welcome prompt).
        :param time_zone: time zone of the language table (``"Europe/Madrid"``).
        :param name: name of the experience and of its contact flow. The agent
            is ``<name>Agent-<suffix>`` and the language table
            ``<name>DataTable``; the suffix is 8 characters that are new with
            every deployment of the stack. Defaults to the construct ID.
            Unique within the pattern.
        :param model_id: model that runs the agent. Defaults to the default of
            ``ConnectPatternProps.Prompt``. Some models refuse a prompt that
            ends with the opening of a spoken message, which is how the
            prompt templates of Connect and ``voice_agent_prompt`` end. For
            those the experience leaves that ending out of the prompt
            (``connect_pattern.prompts.accepts_message_prefill``). An agent
            whose prompt does not end that way can end its part of a call
            without a word, so its tools take its last words to the customer
            and its flow says them (``flow_says_last_words``; see
            ``connect_pattern.prompts.with_last_words_given``).
        :param tools: Lambda functions the agent can call as MCP tools.
        :param knowledge_base: documents the agent can search.
        :param phone_number: a phone number this experience answers. A number
            is answered by one experience.
        :param handoffs: the experiences this one can hand its callers to, at
            most five. They can be in other stacks, and they cannot hand
            callers on themselves: Connect allows one level. Deploy the stack
            of this experience after changing one of them, so that callers
            who are handed over get the change. The voice does not change
            when a caller is handed over, so the prompts of those experiences
            should make their agents say who they are (``introduction`` of
            ``voice_agent_prompt``); synth warns about the ones that do not.
        :param transfers: the experiences this one can transfer its callers
            to. They can be in other stacks. Each keeps its own voice, its
            own greeting and its own way of ending the call, and a change to
            one of them reaches the callers who are transferred to it
            without deploying this experience again.
        :param known_callers: where the callers this experience knows go
            instead of being answered by it: ``KnownCallers(experience)``.
        :param turn_taking: how the bot listens in this experience. Defaults
            to the turn-taking of the pattern's voice profile.
        :param fallback_country_code: the language row used when the caller's
            country has none. Defaults to the fallback of the pattern.
        :param flow_template: contact flow template. Defaults to the agentic
            voice flow shipped with the pattern (see ``contact_flows.py``).
        :param session_data: ``{{$.Custom.<name>}}`` prompt variables and the
            flow values they take. Defaults to the language name and the
            customer's address. The flow looks the caller up in Customer
            Profiles by their number, and a value such as
            ``"$.Customer.FirstName"`` is that field of the profile it found.
            A variable the flow has no value for reads ``(none)``.
        :param flow_says_last_words: whether the tools that end the agent's
            part of a call take the agent's last words to the customer, for
            the flow to say. By default they do when the agent can end its
            part without a word: when its prompt, as it is saved, does not
            end with the opening of a spoken message. Pass ``False`` for
            such an agent when it is meant to end a call in silence: an
            agent that only ends the calls another agent hands back to it,
            after that agent's goodbye, is the case.
        :param context: what Connect has on record about the customer, for
            the agent to be given in every conversation:
            ``[BusinessContext()]``. The prompt names it once, where the
            records go (``voice_agent_prompt(business_context=["customer"])``).
            The experience sees to the rest: the agent's configuration names
            the source, its security profile lets it view the source, and the
            flow puts the customer on the contact. An agent without context
            is given none, whatever its prompt names.
        """
        super().__init__(scope, construct_id)

        self.name = name or construct_id
        self.pattern = pattern
        # An agent whose prompt ends with the opening of a spoken message
        # says something in every reply, so also in the one in which it ends
        # its part of the call: its last words to the customer are its own to
        # say. A model that refuses that opening can end its part without a
        # word, and so can an agent whose prompt was written without it. The
        # last words of such an agent are something its tools take, and the
        # flow says them.
        speaks_in_every_reply = accepts_message_prefill(model_id) and opens_a_message(prompt)

        if flow_says_last_words and speaks_in_every_reply:
            raise ValueError(
                f"Experience '{self.name}': the prompt of its agent ends with the opening of a spoken message, so the "
                "agent says its last words itself, and the flow would say them a second time. Leave "
                "flow_says_last_words out, or write the prompt without that ending (message_prefill=False)."
            )

        self.flow_says_last_words = not speaks_in_every_reply if flow_says_last_words is None else flow_says_last_words
        # What is saved as the agent's prompt. A prompt that ends with the
        # opening of a message is not saved for a model that refuses one.
        self.prompt = prompt = without_message_prefill(prompt) if not speaks_in_every_reply else prompt

        if self.flow_says_last_words:
            self.prompt = prompt = with_last_words_given(prompt)
        self.handoffs = tuple(handoffs)
        self.transfers = tuple(transfers)
        self.known_callers = known_callers
        self.context = tuple(context)
        self.country_codes = tuple(sorted(languages))

        self._check_context()
        self._check_handoffs()
        self._warn_about_unannounced_handoffs()
        self._check_transfers()

        if known_callers and known_callers.experience.pattern is not pattern:
            raise ValueError(
                f"Experience '{self.name}' cannot send the callers it knows to "
                f"'{known_callers.experience.name}': it belongs to another ConnectPattern."
            )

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
            table_definition={
                # The flow reads a transfer prompt from every row.
                country_code: {"transfer_prompt": row["welcome_prompt"], **row} if "welcome_prompt" in row else row
                for country_code, row in languages.items()
            },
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
            transfers=[(transfer.experience.name, transfer.when) for transfer in self.transfers],
            # What its tool asks for when it passes a caller to a person.
            escalation_summary=pattern.escalation_summary,
            flow_says_last_words=self.flow_says_last_words,
        )

        self.security_profile, profile_binding = create_agent_security_profile(
            self, pattern.instance, self.agent, mcp_tools,
            name=f"{self.name}Agent",
            name_suffix=name_suffix,
            # An agent is only given the records it may view.
            permissions=[context.PERMISSION for context in self.context],
        )

        # Changes when the agent does: its prompt, its model, its tools.
        self.fingerprint = hashlib.sha256(json.dumps(
            Stack.of(self).resolve({
                "prompt": prompt,
                "model": model_id,
                "configuration": self.agent.configuration,
            }),
            sort_keys=True,
        ).encode()).hexdigest()[:8]

        if self.handoffs:
            self._hand_callers_over(after=profile_binding)

        self.business_context = None

        if self.context:
            self.business_context = set_business_context(
                self, "BusinessContext", create_context_setter(self, pattern.assistant), pattern.assistant, self.agent,
                entries=[context.entry for context in self.context],
                # Whatever CloudFormation saves the agent for takes its context
                # away: what this agent is made of, and whom it hands callers to.
                fingerprint=hashlib.sha256(json.dumps(
                    [self.fingerprint, [[handoff.experience.fingerprint, handoff.when] for handoff in self.handoffs]],
                ).encode()).hexdigest()[:8],
            )
            # Once the agent is whole: its security profile is on it.
            self.business_context.node.add_dependency(profile_binding)

        self.contact_flow = self._create_contact_flow(
            template=flow_template,
            country_codes=language_table.country_codes,
            fallback_country_code=fallback_country_code,
            turn_taking=turn_taking or pattern.voice.turn_taking,
            session_data=session_data,
        )

        if phone_number:
            self.answer_calls_to(phone_number)

        # What an experience in another stack reads from this one when it
        # passes callers to it, exported whether one does or not.
        # CloudFormation refuses to remove an export that another stack still
        # imports, and it updates this stack first. With the exports always
        # there, starting or stopping to pass callers to this experience, or
        # changing how, only changes the stack that passes them on.
        for value in (
                self.agent.attr_ai_agent_arn,
                self.agent.attr_ai_agent_id,
                self.security_profile.attr_security_profile_arn,
                self.contact_flow.attr_contact_flow_arn,
        ):
            Stack.of(self).export_value(value)

    def _check_context(self) -> None:
        """An agent is given its records where its prompt names them, and
        nothing where the prompt names records it does not have."""
        if len(self.context) > 1:
            raise ValueError(
                f"Experience '{self.name}' has {len(self.context)} sources of business context. An agent takes "
                "each source once, and the customer profile is the one source the pattern knows."
            )

        keys = {context.key for context in self.context}
        named = _CONTEXT_VARIABLE.findall(self.prompt)

        for context in self.context:
            if named.count(context.key) != 1:
                raise ValueError(
                    f"Experience '{self.name}' is given business context under the key '{context.key}', and its prompt "
                    f"names {context.variable} {named.count(context.key)} times. Connect puts the records where the "
                    f"prompt names them, once: write the prompt with voice_agent_prompt(business_context=[\"{context.key}\"]), "
                    "or name the variable once in a prompt written by hand."
                )

        unknown = sorted(set(named) - keys)

        if unknown:
            raise ValueError(
                f"The prompt of experience '{self.name}' names business context the experience does not have "
                f"({', '.join(unknown)}): the agent would read nothing there. Give the experience "
                "context=[BusinessContext(key=...)], or take the variable out of the prompt."
            )

    def _check_handoffs(self) -> None:
        """What Connect refuses, said before anything is deployed."""
        if len(self.handoffs) > MAX_HANDOFFS:
            raise ValueError(
                f"Experience '{self.name}' hands callers to {len(self.handoffs)} experiences; "
                f"Connect allows {MAX_HANDOFFS}."
            )

        names = [handoff.experience.name for handoff in self.handoffs]

        for handoff in self.handoffs:
            other = handoff.experience

            if other.pattern is not self.pattern:
                raise ValueError(
                    f"Experience '{self.name}' cannot hand callers to '{other.name}': "
                    f"it belongs to another ConnectPattern."
                )

            if other.handoffs:
                raise ValueError(
                    f"Experience '{self.name}' cannot hand callers to '{other.name}', which hands "
                    f"callers on itself: Connect allows one level of hand-offs."
                )

            if names.count(other.name) > 1:
                raise ValueError(f"Experience '{self.name}' hands callers to '{other.name}' more than once.")

            if not handoff.when.strip():
                raise ValueError(
                    f"Experience '{self.name}' does not say when to hand callers to '{other.name}'. "
                    f"What 'when' says is all its agent knows about the other one."
                )

    def _check_transfers(self) -> None:
        names = [transfer.experience.name for transfer in self.transfers]
        tools = [transfer_tool_name(name) for name in names]

        for transfer, tool in zip(self.transfers, tools):
            other = transfer.experience

            if other.pattern is not self.pattern:
                raise ValueError(
                    f"Experience '{self.name}' cannot transfer callers to '{other.name}': "
                    f"it belongs to another ConnectPattern."
                )

            if names.count(other.name) > 1:
                raise ValueError(f"Experience '{self.name}' transfers callers to '{other.name}' more than once.")

            if tools.count(tool) > 1:
                raise ValueError(
                    f"Experience '{self.name}' transfers callers to experiences whose names differ only "
                    f"in characters a tool name cannot have: both would get the tool '{tool}'."
                )

            if not transfer.when.strip():
                raise ValueError(
                    f"Experience '{self.name}' does not say when to transfer callers to '{other.name}'. "
                    f"What 'when' says is all its agent knows about the tool that transfers them."
                )

            # Not refused: the other experience then uses its fallback row.
            # But the caller hears another language in the middle of the call.
            missing = sorted(set(self.country_codes) - set(other.country_codes))

            if missing:
                Annotations.of(self).add_warning_v2(
                    f"connect-pattern:transfer-changes-language:{other.name}",
                    f"Experience '{self.name}' transfers callers to '{other.name}', which has no language "
                    f"row for {', '.join(missing)}. Callers from there are spoken to in the language of "
                    f"its fallback row after the transfer.",
                )

    def _warn_about_unannounced_handoffs(self) -> None:
        """A hand-off to an agent that does not say who it is works, and the
        caller cannot tell that it happened: the voice stays the same."""
        for handoff in self.handoffs:
            other = handoff.experience

            if HANDOVER_TAG not in other.prompt:
                Annotations.of(self).add_warning_v2(
                    f"connect-pattern:handoff-without-introduction:{other.name}",
                    f"Experience '{self.name}' hands callers to '{other.name}', whose prompt does not "
                    f"say what to do when a conversation is handed to it. Its agent will carry on "
                    f"in the same voice without a word about who it is, and the caller will not "
                    f"notice the change. Write its prompt with voice_agent_prompt(introduction=...), "
                    f"or add a {HANDOVER_TAG} section to a prompt written by hand.",
                )

    def _hand_callers_over(self, *, after: Construct) -> None:
        """Make the agent able to pass the conversation to the agents of
        ``self.handoffs`` (what Connect asks of a hand-off is in ``agents.py``).

        Everything is created here, under the experience that hands over, and
        nothing under the others: they are only read."""
        pattern = self.pattern
        binder = create_profile_binder(self, pattern.instance, pattern.assistant)
        targets = []

        # One at a time: every one of these changes the security profiles of
        # this experience's agent.
        previous = after

        for handoff in self.handoffs:
            other = handoff.experience
            profile_id = security_profile_id(other.security_profile)

            targets.append((
                publish_for_handoff(
                    self, binder, pattern.instance, pattern.assistant,
                    name=other.name,
                    agent=other.agent,
                    profile_id=profile_id,
                    fingerprint=other.fingerprint,
                ),
                handoff.when,
            ))

            # A tool the other agent calls is also checked against the
            # security profiles of the agent that handed over. The other
            # agent's profile is lent to this one where it was when that
            # worked: on the agent and on its published version.
            for where, version_number in (("Agent", None), ("Version", self.agent_version.attr_version_number)):
                binding = bind_security_profile(
                    self, f"{other.name}ProfileOn{where}", binder, pattern.instance,
                    agent_arn=self.agent.attr_ai_agent_arn,
                    profile_id=profile_id,
                    version_number=version_number,
                )
                binding.node.add_dependency(previous)
                binding.node.add_dependency(self.agent_version)
                previous = binding

        set_handoffs(self.agent, targets)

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
        - ``"${SESSION_DATA_ATTRS}"``: the session data, and the names of its variables
        - ``"${PROFILE_FIELDS}"``: the fields of the caller's customer profile
          that the session data reads
        - ``"${COUNTRY_CODE_ATTRS}"``: the country codes that have a language
          row, and the fallback
        - ``"${LEX_SESSION_ATTRS}"``: the Lex session attributes of "Get customer
          input": the agent, the session, and the turn-taking
        - ``"${VOICE_PARAMETERS}"``: the "Set voice" parameters of the voice provider
        - ``"${TTS_PARAMETERS}"``: what the flow designer needs to display "Set voice"
        - ``"${FALLBACK_VOICE_PARAMETERS}"`` and ``"${FALLBACK_TTS_PARAMETERS}"``: the
          same two for the voice that says the error message, which is an Amazon
          voice whatever the provider (see ``voice.FALLBACK_VOICE_PROVIDER``)
        - ``${COMPLETE_TOOL}`` and ``${ESCALATE_TOOL}``: the names of the two tools
          with which the agent gives the contact back to the flow, to branch on
        - ``${TRANSFERRED_ATTRIBUTE}``: the contact attribute that says that the
          caller was transferred here by another experience

        The branches that transfer callers to other experiences are not in
        the template: they are added to the rendered flow, one for each of
        ``transfers`` (see ``contact_flows.add_transfers``). So is the branch
        that hands the callers the experience knows to another one
        (``contact_flows.add_known_callers``), the block that says the
        last words of an agent that does not say them itself
        (``contact_flows.say_last_words``), the blocks that write down how
        a call ended (``contact_flows.add_call_memory``) and the ones that
        keep what the agent said of a call it passes to a person
        (``contact_flows.add_escalation_summary``).
        """
        pattern = self.pattern
        secret = pattern.voice_provider_secret
        session_data = dict(DEFAULT_SESSION_DATA if session_data is None else session_data)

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
            "SESSION_DATA_ATTRS": {**session_data, SESSION_VARIABLES_PARAMETER: ",".join(session_data)},
            # What the look-up of the caller keeps: what the agent is given,
            # and what the person who takes an escalated call is shown.
            "PROFILE_FIELDS": profile_fields({
                **session_data, **(pattern.escalation_summary.also if pattern.escalation_summary else {}),
            }),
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
            "FALLBACK_VOICE_PARAMETERS": set_voice_parameters(FALLBACK_VOICE_PROVIDER),
            "FALLBACK_TTS_PARAMETERS": set_voice_designer_metadata(FALLBACK_VOICE_PROVIDER),
            "COMPLETE_TOOL": COMPLETE_TOOL,
            "ESCALATE_TOOL": ESCALATE_TOOL,
            "TRANSFERRED_ATTRIBUTE": TRANSFERRED_ATTRIBUTE,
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
        of_the_template = block_names(content)
        # For an agent that can end its part of the call without a word:
        # whichever tool it gives the call back with, the flow first says the
        # last words the agent gave that tool.
        if self.flow_says_last_words:
            content = say_last_words(content)

        if self.transfers:
            content = add_transfers(content, [
                (
                    transfer_tool_name(transfer.experience.name),
                    transfer.experience.name,
                    transfer.experience.contact_flow.attr_contact_flow_arn,
                )
                for transfer in self.transfers
            ])

        if self.known_callers:
            content = add_known_callers(
                content,
                self.known_callers.experience.name,
                self.known_callers.experience.contact_flow.attr_contact_flow_arn,
                self.known_callers.field,
            )

        # Straight after the look-up, for the callers it finds a profile for:
        # also the ones a flow then hands to another experience.
        content = put_customer_on_contact(content, required=bool(self.context))

        if pattern.call_memory:
            content = add_call_memory(
                content,
                pattern.call_memory_func.function_arn,
                pattern.call_memory_func.function_name,
                self.name,
                pattern.call_memory.attribute,
                ends=(COMPLETE_TOOL, ESCALATE_TOOL),
                escalates=ESCALATE_TOOL,
            )

        # Last, so that the summary is kept before anything else is done
        # with a call that is passed to a person.
        if pattern.escalation_summary:
            content = add_escalation_summary(
                content,
                pattern.escalation_summary,
                pattern.escalation_summary_flow.attr_contact_flow_arn,
                pattern.escalation_summary_flow.name,
                self.name,
                escalates=ESCALATE_TOOL,
            )

        check_block_names(content, of_the_template)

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
