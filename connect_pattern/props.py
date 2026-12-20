"""Configuration dataclasses for :class:`connect_pattern.ConnectPattern`.

Everything a consumer of the pattern declares lives in ``ConnectPatternProps``
and its nested classes, so one value describes a whole experience.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Union

from aws_cdk import (
    SecretValue,
    aws_connect as connect,
    aws_customerprofiles as profiles,
    aws_lambda as _lambda,
)

from .voice import SUPPORTED_VOICE_PROVIDERS, VoiceProfile, VoiceProviderName

# One language row, keyed by country calling code, with the columns the agentic
# voice flow reads. A starting point for the ``languages`` of an experience.
DEFAULT_LANG_DEFINITION: Dict[str, Dict[str, str]] = {
    "+1": {
        "language_code": "en-US",
        "language_name": "English",
        "deepgram_voice": "arcas",
        "deepgram_model": "deepgram:aura-2",
        "elevenlabs_voice": "s3TPKV1kjDlVtZbl4Ksh",
        "elevenlabs_model": "elevenlabs:eleven_flash_v2_5",
        "amazon_voice": "BLAKE",
        "amazon_model": "connect:agentic",
        "welcome_prompt": "Welcome, how can we help you?",
        "error_message": "We're currently experiencing a technical issue. We'll call you back shortly — apologies for the inconvenience.",
    }
}

WEEKDAYS = ["MONDAY", "TUESDAY", "WEDNESDAY", "THURSDAY", "FRIDAY"]


def _default_rule_based_matching() -> profiles.CfnDomain.RuleBasedMatchingProperty:
    """Match and merge Customer Profiles on the phone number."""
    return profiles.CfnDomain.RuleBasedMatchingProperty(
        enabled=True,
        matching_rules=[
            profiles.CfnDomain.MatchingRuleProperty(
                rule=["PhoneNumber"],
            ),
        ],
        max_allowed_rule_level_for_matching=1,
        max_allowed_rule_level_for_merging=1,
        attribute_types_selector=profiles.CfnDomain.AttributeTypesSelectorProperty(
            attribute_matching_model="ONE_TO_ONE",
            phone_number=["PhoneNumber"],
            email_address=["EmailAddress"],
        ),
        conflict_resolution=profiles.CfnDomain.ConflictResolutionProperty(
            conflict_resolving_model="RECENCY",
        ),
    )


def _default_instance_attributes() -> connect.CfnInstance.AttributesProperty:
    return connect.CfnInstance.AttributesProperty(
        inbound_calls=True,
        outbound_calls=True,
        contactflow_logs=True,
        contact_lens=True,
        auto_resolve_best_voices=True,
        high_volume_out_bound=True,
    )


def _default_hours_of_operation() -> List[connect.CfnHoursOfOperation.HoursOfOperationConfigProperty]:
    """Monday to Friday, 08:00 to 20:00."""
    return [
        connect.CfnHoursOfOperation.HoursOfOperationConfigProperty(
            day=day,
            start_time=connect.CfnHoursOfOperation.HoursOfOperationTimeSliceProperty(
                hours=8, minutes=0
            ),
            end_time=connect.CfnHoursOfOperation.HoursOfOperationTimeSliceProperty(
                hours=20, minutes=0
            ),
        )
        for day in WEEKDAYS
    ]


def check_tool_inputs(tool_name: str, schema) -> None:
    """Refuse a tool whose input schema would not reach Connect as written.

    The schema of a tool is part of the agent, and CloudFormation hands a
    number in it to Connect as text: ``"maxLength": 500`` arrived as
    ``"maxLength": "500"``. Connect stored the tool, and the agent failed on
    every reply from then on, every call with it ("There was an
    orchestration error"; seen in a deployment, December 2026). The same
    agent with the number as a number answered. So a schema with a number in
    it is refused here, when the app is synthesized, and so is one with a
    true or false, which is not text either (not seen: a precaution).
    """
    def not_text(value, path=""):
        if isinstance(value, (bool, int, float)):
            yield f"{path} ({json.dumps(value)})"
        elif isinstance(value, dict):
            for key, inner in value.items():
                yield from not_text(inner, f"{path}.{key}" if path else str(key))
        elif isinstance(value, (list, tuple)):
            for number, inner in enumerate(value):
                yield from not_text(inner, f"{path}[{number}]")

    found = list(not_text(schema))

    if found:
        raise ValueError(
            f"The input schema of the tool {tool_name} has a number or a true/false at {', '.join(found)}. CloudFormation "
            "hands Connect such a value as text, Connect stores the tool all the same, and the agent then fails on every "
            "reply. Leave it out of the schema and say it in the description (\"500 characters at most\")."
        )


@dataclass
class ConnectPatternProps:
    @dataclass
    class Prompt:
        """The AI prompt behind an agent. ``text`` is the YAML prompt template."""

        text: str
        name: str
        model_id: str = "us.amazon.nova-pro-v1:0"
        template_type: str = "TEXT"
        api_format: str = "MESSAGES"
        type: str = "ORCHESTRATION"

    @dataclass
    class PhoneNumber:
        """The phone number to claim. ``country_code`` is ISO 3166 (``US``, ``ES``)."""

        country_code: str
        type: str = "TOLL_FREE"

    @dataclass
    class Instance:
        """The Connect instance. Set ``arn`` to deploy into an existing instance
        (``alias`` must then be that instance's alias).

        An alias has to be unique across all AWS accounts, because it is part
        of the instance's web address. ``unique_alias_suffix`` appends eight
        characters taken from the ID of the stack, so that every deployment
        gets an alias of its own: ``my-alias-0a1b2c3d``.
        """

        alias: str
        arn: Optional[str] = None
        unique_alias_suffix: bool = False
        default_domain_expiration_days: int = 365
        domain_rule_based_matching: profiles.CfnDomain.RuleBasedMatchingProperty = field(
            default_factory=_default_rule_based_matching
        )
        attributes: connect.CfnInstance.AttributesProperty = field(
            default_factory=_default_instance_attributes
        )

        def __post_init__(self):
            if self.unique_alias_suffix and self.arn is not None:
                raise ValueError("unique_alias_suffix cannot be used with an existing instance (arn).")

            # An alias holds at most 62 characters; the suffix takes 9 of them.
            if self.unique_alias_suffix and len(self.alias) > 53:
                raise ValueError("With unique_alias_suffix the alias can have at most 53 characters.")

    @dataclass
    class EscalationQueue:
        """The queue the ``Escalate`` tool hands contacts to.

        ``hold_prompt`` is the audio a caller hears while waiting for a person:
        the name of a prompt of the instance. The default is the music the
        queue flow of a new instance plays. The wait has no spoken message, so
        it suits callers of any language; the agent says the transfer is
        coming, in the caller's language, before it escalates.
        """

        time_zone: str
        name: str = "Escalation queue"
        hold_prompt: str = "Music_Pop_ThisAndThatIsLife_Inst.wav"
        config: List[connect.CfnHoursOfOperation.HoursOfOperationConfigProperty] = field(
            default_factory=_default_hours_of_operation
        )

    @dataclass
    class McpTool:
        """A Lambda function exposed to an agent as an MCP tool.

        ``schema`` is the path of the JSON file that describes the tool, in
        the form an AgentCore gateway takes: a list with the definition of
        the tool (``name``, ``description``, ``inputSchema`` and, if you
        like, ``outputSchema``). ``name`` is the name of the tool in it.

        The file is given to the gateway, and its description and input
        schema are also written into the agent. An agent keeps its own copy
        of what a tool takes; this way the copy is the file's, and changes
        when the file does.
        """

        function: _lambda.Function
        schema: Union[str, Path]
        name: str
        # The definition of the tool, read from ``schema``.
        definition: Dict[str, Any] = field(init=False, repr=False)

        def __post_init__(self):
            definitions = json.loads(Path(self.schema).read_text())
            named = [
                definition for definition in (definitions if isinstance(definitions, list) else [definitions])
                if definition.get("name") == self.name
            ]

            if len(named) != 1:
                raise ValueError(f"The tool schema '{self.schema}' describes {len(named)} tools called '{self.name}'.")

            (self.definition,) = named

            for key in ("description", "inputSchema"):
                if not self.definition.get(key):
                    raise ValueError(f"The tool schema '{self.schema}' gives '{self.name}' no {key}.")

            # What the agent is told the tool takes goes through CloudFormation.
            check_tool_inputs(self.name, self.definition["inputSchema"])

    @dataclass
    class Agent:
        """An orchestration AI agent. Only ``type='ORCHESTRATION'`` is supported."""

        name: str
        prompt: ConnectPatternProps.Prompt
        type: str = "ORCHESTRATION"

    @dataclass
    class LexBot:
        """The Lex V2 bot that carries the voice loop, one locale per language
        (``en_US``, ``es_ES``…)."""

        name: str
        locales: List[str] = field(default_factory=list)

    @dataclass
    class AdminUser:
        """A user with the Admin security profile.

        Leave ``password`` out to be asked for it at deploy time: the pattern
        then adds a ``NoEcho`` parameter called ``ConnectAdminPassword`` to the
        stack (``cdk deploy --parameters <stack>:ConnectAdminPassword=...``).
        Pass a ``SecretValue`` to take the password from somewhere else, such
        as a secret of yours.
        """

        password: Optional[SecretValue] = None
        username: str = "admin"

    @dataclass
    class DataTable:
        """A Connect Data Table of language configuration.

        ``table_definition`` maps a country calling code (``+34``) to the row
        for that country. Every row must carry the same columns.
        """

        name: str
        table_definition: Dict[str, Dict[str, str]]
        time_zone: str
        description: str = "."

        def __post_init__(self):
            if not self.table_definition:
                raise ValueError(f"Data table '{self.name}' needs at least one row.")

            rows = list(self.table_definition.items())
            _, first_row = rows[0]

            for country_code, row in rows[1:]:
                if set(row) != set(first_row):
                    difference = sorted(set(row) ^ set(first_row))
                    raise ValueError(
                        f"Data table '{self.name}': row '{country_code}' does not have the same "
                        f"columns as row '{rows[0][0]}' (difference: {', '.join(difference)})."
                    )

        @property
        def country_codes(self) -> List[str]:
            return sorted(self.table_definition)

        @property
        def columns(self) -> List[str]:
            """Column names, without the ``country_code`` primary column."""
            return sorted(next(iter(self.table_definition.values())))

    @dataclass
    class CallMemory:
        """Remember each customer's last call.

        When an agent ends a call, or passes the caller to a person, the flow
        writes down the reason the agent gave, with the date and the name of
        the experience, in one attribute of the caller's customer profile.
        The flow of the next call reads it with the profile: give it to an
        agent as a session variable (``session_data={"last_call": memory.reference}``)
        and say in the agent's instructions what to do with it.

        One call is remembered, in at most 255 characters, for callers who
        have exactly one customer profile.
        """

        # The profile attribute the last call is kept in.
        attribute: str = "LastContact"

        def __post_init__(self):
            if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,63}", self.attribute):
                raise ValueError(
                    f"'{self.attribute}' cannot name a profile attribute here: letters, digits and underscores, starting with a letter."
                )

        @property
        def reference(self) -> str:
            """Where a flow reads the last call from, for ``session_data``."""
            return f"$.Customer.Attributes.{self.attribute}"

    @dataclass
    class EscalationSummary:
        """Tell the person who takes a call from an AI agent what it is about.

        An agent passes a caller to a person with its ``Escalate`` tool. With
        a summary, the tool asks the agent for more than a reason: what the
        customer wants, what was said and tried, and the customer's mood. The
        flow keeps what the agent gave in attributes of the contact
        (``escalation_reason``, ``escalation_customer_intent``,
        ``escalation_summary``, ``escalation_sentiment``, and
        ``escalated_by`` with the name of the experience), and the agent
        workspace shows them in a panel next to the call, from the moment
        the call is offered to the person.

        ``also`` is what else the panel shows, as ``{label: where a flow
        finds it}``: ``{"Customer": "$.Customer.FirstName", "Last call":
        memory.reference}``. Each is kept in an attribute named after its
        label (``escalation_customer``, ``escalation_last_call``).

        ``language`` is the language the agent writes in for the person. Left
        out, it writes in the language it speaks with the customer.

        ``heading`` is the title of the panel, ``labels`` what its four fixed
        entries are called (to change one: ``labels={"sentiment":
        "Customer mood"}``), and ``seconds`` how long the panel stays.

        The panel shows in the agent workspace of Connect, not in the Contact
        Control Panel, to people whose security profile has "Agent
        Applications - Custom views". The pattern needs an escalation queue.
        """

        # The attributes of the contact start with this.
        PREFIX = "escalation_"
        # The attribute with the name of the experience whose agent passed the caller on.
        ESCALATED_BY = "escalated_by"
        # What the customer's mood is one of.
        SENTIMENTS = ("positive", "neutral", "frustrated")
        # What the tool asks the agent for, besides the reason it always asks
        # for. Each is a text with a description and nothing else: what a
        # value may be is said in words. The example of the Connect guide
        # limits the summary with "maxLength": 500. A number in the schema of
        # a tool does not survive CloudFormation (it reaches Connect as the
        # text "500"), and an agent with such a tool fails on every reply:
        # see ``check_tool_inputs``.
        INPUTS = {
            "customer_intent": {"type": "string", "description": "What the customer wants, in a brief phrase"},
            "summary": {
                "type": "string",
                "description": ("For the person who takes over: what the customer asked for and what you did or tried, "
                                "in two or three sentences, 500 characters at most"),
            },
            "sentiment": {
                "type": "string",
                "description": "The customer's mood during the conversation. One of these words: " + ", ".join(SENTIMENTS),
            },
        }
        # The inputs the agent writes in a language: the mood is one of three words.
        WRITTEN = ("customer_intent", "summary")
        REASON = "reason"
        LABELS = {
            "customer_intent": "Wants",
            "sentiment": "Mood",
            "experience": "Passed on by",
            "reason": "Why a person",
        }

        heading: str = "Passed on by an AI agent"
        also: Mapping[str, str] = field(default_factory=dict)
        language: Optional[str] = None
        seconds: int = 3600
        labels: Mapping[str, str] = field(default_factory=dict)

        def __post_init__(self):
            unknown = sorted(set(self.labels) - set(self.LABELS))

            if unknown:
                raise ValueError(f"The panel has no entry called {', '.join(unknown)} to label. It has: {', '.join(self.LABELS)}.")

            self.labels = {**self.LABELS, **self.labels}

            if not 60 <= self.seconds <= 86400:
                raise ValueError("seconds: a panel stays between a minute (60) and a day (86400).")

            taken = {self.PREFIX + name for name in (self.REASON, *self.INPUTS)}

            for label, reference in self.also.items():
                attribute = self.attribute_of(label)

                if not reference.startswith("$."):
                    raise ValueError(
                        f"also['{label}'] is '{reference}': it has to be where a flow finds the value, such as $.Customer.FirstName."
                    )

                if attribute == self.PREFIX or attribute in taken:
                    raise ValueError(
                        f"also['{label}'] would be kept in the contact attribute '{attribute}', which "
                        + ("has no name of its own" if attribute == self.PREFIX else "is taken")
                        + ". Give it another label."
                    )

                taken.add(attribute)

        @classmethod
        def attribute_of(cls, label: str) -> str:
            """The contact attribute something the panel shows is kept in."""
            return cls.PREFIX + re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")

        @property
        def tool_inputs(self) -> Dict[str, dict]:
            """What the ``Escalate`` tool asks the agent for besides the
            reason, as the properties of a JSON schema."""
            return {
                name: {**schema, "description": self.in_language(schema["description"]) if name in self.WRITTEN else schema["description"]}
                for name, schema in self.INPUTS.items()
            }

        def in_language(self, description: str) -> str:
            """A description of something the agent writes, with the language to write it in."""
            return f"{description}. Write it in {self.language}" if self.language else description

    instance: Instance
    lex_bot: LexBot
    country_code_detection_fallback: str

    phone_number: Optional[PhoneNumber] = None
    escalation_queue: Optional[EscalationQueue] = None
    admin_user: Optional[AdminUser] = None
    # Shorthand for ``voice=VoiceProfile(provider=...)``. Ignored when ``voice`` is set.
    voice_provider: VoiceProviderName = "amazon"
    # How the agent hears and speaks: provider, speech recognition, turn-taking.
    voice: Optional[VoiceProfile] = None
    # Remember each customer's last call. Off when left out.
    call_memory: Optional[CallMemory] = None
    # Tell the person who takes an escalated call what it is about. Off when left out.
    escalation_summary: Optional[EscalationSummary] = None

    def __post_init__(self):
        if self.voice_provider not in SUPPORTED_VOICE_PROVIDERS:
            raise ValueError(
                f"Unsupported voice_provider '{self.voice_provider}'. "
                f"Choose one of: {', '.join(SUPPORTED_VOICE_PROVIDERS)}."
            )

        if self.voice is None:
            self.voice = VoiceProfile(provider=self.voice_provider)
        else:
            self.voice_provider = self.voice.provider

        if self.escalation_summary and not self.escalation_queue:
            raise ValueError(
                "escalation_summary is for the person who takes a call from an AI agent, and without escalation_queue "
                "no call reaches a person. Give the pattern an escalation queue too."
            )

