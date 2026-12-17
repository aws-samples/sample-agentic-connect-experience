"""Configuration dataclasses for :class:`connect_pattern.ConnectPattern`.

Everything a consumer of the pattern declares lives in ``ConnectPatternProps``
and its nested classes, so one value describes a whole experience.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List, Optional

from aws_cdk import (
    SecretValue,
    aws_bedrockagentcore as agentcore,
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
        (``alias`` must then be that instance's alias)."""

        alias: str
        arn: Optional[str] = None
        default_domain_expiration_days: int = 365
        domain_rule_based_matching: profiles.CfnDomain.RuleBasedMatchingProperty = field(
            default_factory=_default_rule_based_matching
        )
        attributes: connect.CfnInstance.AttributesProperty = field(
            default_factory=_default_instance_attributes
        )

    @dataclass
    class EscalationQueue:
        """The queue the ``ESCALATE`` tool hands contacts to."""

        time_zone: str
        name: str = "Escalation queue"
        config: List[connect.CfnHoursOfOperation.HoursOfOperationConfigProperty] = field(
            default_factory=_default_hours_of_operation
        )

    @dataclass
    class McpTool:
        """A Lambda function exposed to an agent as an MCP tool.

        ``name`` must match the tool name declared in ``schema``.
        """

        function: _lambda.Function
        schema: agentcore.ToolSchema
        name: str

    @dataclass
    class Agent:
        """An orchestration AI agent. Only ``type='ORCHESTRATION'`` is supported."""

        name: str
        prompt: ConnectPatternProps.Prompt
        type: str = "ORCHESTRATION"

    @dataclass
    class LexBot:
        """The Lex V2 bot that carries the voice loop, one locale per language
        (``en_US``, ``es_ES``…).

        ``create_service_linked_role`` creates the account-wide
        ``AWSServiceRoleForLexV2Bots_AmazonConnect_<account>`` role. Only one
        can exist per account: set it on the first deploy in an account only.
        """

        name: str
        locales: List[str] = field(default_factory=list)
        create_service_linked_role: bool = False

    @dataclass
    class AdminUser:
        password: SecretValue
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

