"""``ConnectPattern``: what every experience of a contact center shares.

It creates the Connect instance and the resources there is one of: the
Customer Profiles domain, the phone number, the escalation queue, the admin
user, the AI agents assistant, the Lex bot that carries the voice loop, the
voice provider secrets, and the two Lambda functions every flow invokes. With
an escalation queue come the routing profile that serves it, which the admin
user gets, so that someone can take the contacts the AI agents escalate, and
the flow a caller waits in until that person answers.

What callers can actually do is added with ``Experience`` constructs, in the
same stack or in stacks of their own. An experience only reads from the
pattern, so the stack of the pattern never depends on the stack of an
experience.
"""

from typing import TYPE_CHECKING, Dict, Optional

from aws_cdk import (
    CfnOutput,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

from .assistant import create_assistant
from .contact_flows import create_escalation_summary_flow, create_queue_hold_flow
from .functions import create_call_memory_function, create_country_code_extractor, create_session_data_updater
from .instance import (
    claim_phone_number,
    create_admin_user,
    create_customer_profiles_domain,
    create_escalation_queue,
    create_escalation_routing_profile,
    create_instance,
    create_instance_finder,
    find_in_instance,
)
from .lex_bot import create_lex_bot
from .mcp_tools import create_gateway_audience_updater
from .props import ConnectPatternProps
from .voice import VoiceProfile, create_voice_provider_secret, create_voice_secrets_key

if TYPE_CHECKING:
    from .experience import Experience


class ConnectPattern(Construct):
    def __init__(self, scope: Construct, construct_id: str, props: ConnectPatternProps):
        super().__init__(scope, construct_id)

        self.voice: VoiceProfile = props.voice
        self.voice_provider = props.voice.provider
        self.country_code_detection_fallback = props.country_code_detection_fallback
        self.lex_bot_name = props.lex_bot.name

        self.instance = create_instance(self, props.instance)
        self.customer_profiles_domain, self._customer_profiles_key = create_customer_profiles_domain(
            self, self.instance, props.instance,
        )

        self.session_data_updater_func = create_session_data_updater(self, self.instance)
        self.country_code_extractor_func = create_country_code_extractor(
            self, self.instance,
            fallback_country_code=props.country_code_detection_fallback,
        )

        # Remembering calls: what to keep them in, and the function that the
        # flows of the experiences invoke when a call ends. None when the
        # pattern does not remember calls.
        self.call_memory = props.call_memory
        self.call_memory_func = None

        if self.call_memory:
            self.call_memory_func = create_call_memory_function(self, self.instance, self.customer_profiles_domain_name)
            self.call_memory_func.node.add_dependency(self.customer_profiles_domain)
            self.grant_customer_profiles(self.call_memory_func, "profile:SearchProfiles", "profile:UpdateProfile")

        self.assistant, self.assistant_association = create_assistant(self, self.instance)

        # One secret per third-party provider the voice profile uses, and none
        # with Amazon voices.
        self._voice_provider_secrets: Dict[str, secretsmanager.Secret] = {}
        providers = self.voice.providers_with_api_key

        if providers:
            secrets_key = create_voice_secrets_key(self)

            for provider in providers:
                secret = create_voice_provider_secret(
                    self, provider, secrets_key,
                    api_key=self.voice.api_key if provider == providers[0] else None,
                )

                self._voice_provider_secrets[provider] = secret
                CfnOutput(self, f"{provider.capitalize()}SecretArn", value=secret.secret_arn)

        self.bot_alias = create_lex_bot(
            self, self.instance, self.assistant, props.lex_bot,
            voice=self.voice,
            deepgram_secret=self._voice_provider_secrets.get("deepgram"),
        )

        self.phone_number: Optional[connect.CfnPhoneNumber] = None
        self.escalation_queue: Optional[connect.CfnQueue] = None
        self.escalation_routing_profile: Optional[connect.CfnRoutingProfile] = None
        self.escalation_hold_flow: Optional[connect.CfnContactFlow] = None
        # What the person who takes an escalated call is told about it, and
        # the flow that shows it to them. None when the pattern has no summary.
        self.escalation_summary = props.escalation_summary
        self.escalation_summary_flow: Optional[connect.CfnContactFlow] = None

        if props.phone_number:
            self.phone_number = claim_phone_number(self, self.instance, props.phone_number)

        # Looks up what the instance is created with: profiles and prompts.
        finder = None

        if props.escalation_queue or props.admin_user:
            finder = create_instance_finder(self, self.instance)

        if props.escalation_queue:
            self.escalation_queue = create_escalation_queue(self, self.instance, props.escalation_queue)

            # Whoever has this routing profile takes the escalated contacts.
            self.escalation_routing_profile = create_escalation_routing_profile(
                self, self.instance, self.escalation_queue,
            )

            # What an escalated caller hears until a person answers: audio
            # only. The queue flow of the instance would speak to them in
            # English, whatever language the call was in.
            self.escalation_hold_flow = create_queue_hold_flow(
                self, self.instance,
                name=f"{props.escalation_queue.name} hold",
                prompt_arn=find_in_instance(
                    self, "EscalationHoldPrompt", self.instance, finder,
                    kind="Prompt",
                    name=props.escalation_queue.hold_prompt,
                    resource_type="Custom::ConnectPrompt",
                ),
                prompt_name=props.escalation_queue.hold_prompt,
            )

            # What the agent workspace shows the person who gets the call.
            # The flows of the experiences name this flow when they escalate.
            if self.escalation_summary:
                self.escalation_summary_flow = create_escalation_summary_flow(
                    self, self.instance, self.escalation_summary,
                    name=f"{props.escalation_queue.name} summary",
                )

        if props.admin_user:
            create_admin_user(
                self, self.instance, props.admin_user, finder,
                routing_profile=self.escalation_routing_profile,
            )

        # Shared by every experience that exposes Lambda functions as tools.
        self.gateway_audience_updater = create_gateway_audience_updater(self)

        self.experiences: Dict[str, "Experience"] = {}
        self._phone_number_owners: Dict[str, str] = {}

    @property
    def voice_provider_secret(self) -> Optional[secretsmanager.Secret]:
        """Secret that holds the API key of the provider that speaks.
        ``None`` when the provider is Amazon."""
        return self._voice_provider_secrets.get(self.voice_provider)

    @property
    def customer_profiles_domain_name(self) -> str:
        """The name of the Customer Profiles domain of the instance: where the
        flows look callers up, and what a tool that reads or writes customer
        profiles is given."""
        return self.customer_profiles_domain.domain_name

    def grant_customer_profiles(self, grantee: iam.IGrantable, *actions: str) -> None:
        """Let ``grantee`` (the Lambda function of a tool, say) use the
        customer profiles of the instance:
        ``pattern.grant_customer_profiles(function, "profile:SearchProfiles", "profile:CreateProfile")``.

        The profiles are encrypted with a key of their own, which ``grantee``
        is allowed to use as well."""
        grantee.grant_principal.add_to_principal_policy(iam.PolicyStatement(
            actions=list(actions),
            resources=[Stack.of(self).format_arn(
                service="profile", resource="domains", resource_name=self.customer_profiles_domain_name,
            )],
        ))
        self._customer_profiles_key.grant_encrypt_decrypt(grantee)

    def register_experience(self, experience: "Experience") -> None:
        """Called by ``Experience``. Names must be unique: they name the agent,
        the language table and the contact flow."""
        if experience.name in self.experiences:
            raise ValueError(f"There is already an experience called '{experience.name}'.")

        self.experiences[experience.name] = experience

    def register_phone_number_owner(self, experience: "Experience", phone_number: connect.CfnPhoneNumber) -> None:
        """Called by ``Experience``. A phone number is answered by one experience."""
        owner = self._phone_number_owners.setdefault(phone_number.node.addr, experience.name)

        if owner != experience.name:
            raise ValueError(
                f"The phone number is already answered by '{owner}'; "
                f"it cannot also be answered by '{experience.name}'."
            )
