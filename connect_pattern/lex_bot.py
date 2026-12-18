"""The Lex V2 bot that carries the voice conversation: it listens to the
customer and hands every utterance to the AI agent through
``AMAZON.QInConnectIntent``.

CloudFormation creates the bot but does not wait for its locales to build, and
an alias that points at a half-built version fails at call time. A custom
resource therefore builds every locale and waits; only then are the version
and the alias created.
"""

import hashlib
import json
from typing import Optional

from aws_cdk import (
    CfnTag,
    CustomResource,
    Duration,
    Stack,
    aws_connect as connect,
    aws_iam as iam,
    aws_lambda as _lambda,
    aws_lex as lex,
    aws_secretsmanager as secretsmanager,
    aws_wisdom as wisdom,
    custom_resources as cr,
)
from constructs import Construct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .instance import ConnectInstance, depend_on_instance
from .props import ConnectPatternProps
from .voice import VoiceProfile

FALLBACK_INTENT = "FallbackIntent"
AI_AGENT_INTENT = "QInConnect"

BOT_ALIAS_NAME = "Prod"


def _connect_enabled_tag() -> CfnTag:
    """Connect only uses bots, and aliases, that carry this tag when they were
    created outside the Connect admin website."""
    return CfnTag(key="AmazonConnectEnabled", value="True")


def _speech_recognition_settings(
        voice: VoiceProfile,
        deepgram_secret: Optional[secretsmanager.ISecret],
) -> Optional[lex.CfnBot.SpeechRecognitionSettingsProperty]:
    """Who transcribes the customer. ``None`` leaves the locale as Lex creates it."""
    if voice.speech_recognition is None:
        return None

    if voice.speech_recognition != "Deepgram":
        return lex.CfnBot.SpeechRecognitionSettingsProperty(
            speech_model_preference=voice.speech_recognition,
        )

    if deepgram_secret is None:
        raise ValueError("Deepgram speech recognition needs the secret that holds the Deepgram API key.")

    return lex.CfnBot.SpeechRecognitionSettingsProperty(
        speech_model_preference="Deepgram",
        speech_model_config=lex.CfnBot.SpeechModelConfigProperty(
            deepgram_config=lex.CfnBot.DeepgramSpeechModelConfigProperty(
                api_token_secret_arn=deepgram_secret.secret_arn,
                model_id=voice.speech_to_text_model,
            )
        ),
    )


def _create_bot_role(scope: Construct, assistant: wisdom.CfnAssistant) -> iam.Role:
    """The role the bot runs with.

    A role of its own, rather than the account-wide service-linked role that
    bots created in the Connect admin website share. That shared role only
    reaches an assistant after "Enable Lex Bot Management" is ticked by hand in
    the Connect console; without it every call fails with "Your Lex bot role
    doesn't have permission to access the Q In Connect Session".

    The permissions are the ones the Lex guide lists for a bot that uses
    ``AMAZON.QInConnectIntent`` with a role of its own.
    """
    stack = Stack.of(scope)

    role = iam.Role(
        scope, "LexBotRole",
        assumed_by=iam.ServicePrincipal("lexv2.amazonaws.com"),
        description="Lets the Lex bot of the contact center talk to its AI agents assistant.",
    )

    role.add_to_policy(iam.PolicyStatement(
        sid="QInConnectAssistantPolicy",
        actions=["wisdom:CreateSession", "wisdom:GetAssistant"],
        resources=[assistant.attr_assistant_arn, f"{assistant.attr_assistant_arn}/*"],
    ))

    role.add_to_policy(iam.PolicyStatement(
        sid="QInConnectSessionsPolicy",
        actions=["wisdom:SendMessage", "wisdom:GetNextMessage"],
        resources=[
            f"arn:{stack.partition}:wisdom:*:{stack.account}:session/{assistant.attr_assistant_id}/*",
        ],
    ))

    # Speech synthesis cannot be limited to a resource.
    role.add_to_policy(iam.PolicyStatement(
        sid="SynthesizeSpeech",
        actions=["polly:SynthesizeSpeech"],
        resources=["*"],
    ))

    return role


def create_lex_bot(
        scope: Construct,
        instance: ConnectInstance,
        assistant: wisdom.CfnAssistant,
        props: ConnectPatternProps.LexBot,
        voice: Optional[VoiceProfile] = None,
        deepgram_secret: Optional[secretsmanager.ISecret] = None,
) -> lex.CfnBotAlias:
    voice = voice or VoiceProfile()
    role = _create_bot_role(scope, assistant)

    bot = lex.CfnBot(
        scope, "LexBot",
        role_arn=role.role_arn,
        name=props.name,
        data_privacy={"ChildDirected": False},
        idle_session_ttl_in_seconds=300,
        auto_build_bot_locales=False,
        bot_tags=[_connect_enabled_tag()],
        bot_locales=[
            lex.CfnBot.BotLocaleProperty(
                locale_id=locale,
                nlu_confidence_threshold=0.40,
                speech_recognition_settings=_speech_recognition_settings(voice, deepgram_secret),
                intents=[
                    lex.CfnBot.IntentProperty(
                        name=FALLBACK_INTENT,
                        parent_intent_signature="AMAZON.FallbackIntent",
                    ),
                    lex.CfnBot.IntentProperty(
                        name=AI_AGENT_INTENT,
                        parent_intent_signature="AMAZON.QInConnectIntent",
                        q_in_connect_intent_configuration=lex.CfnBot.QInConnectIntentConfigurationProperty(
                            q_in_connect_assistant_configuration=lex.CfnBot.QInConnectAssistantConfigurationProperty(
                                assistant_arn=assistant.attr_assistant_arn,
                            )
                        ),
                    ),
                ],
            )
            for locale in props.locales
        ],
    )

    # The role and its policy must exist before Lex tries to use them.
    bot.node.add_dependency(role)

    # Build every locale of DRAFT and wait until all of them are built.
    locales_built = _build_locales(scope, bot, assistant, props, voice, role)

    # Now it is safe to snapshot DRAFT into a version. A version never changes:
    # it keeps the role and the speech recognition it was created with, and
    # the alias that answers calls points at a version. So a change of either
    # has to produce a new version. The description names both: when it
    # changes, CloudFormation updates this resource, which publishes a new
    # version from DRAFT, and the alias below follows it.
    made_with = [f"Role: {role.role_name}"]

    if voice.speech_recognition_fingerprint:
        made_with.append(f"Speech recognition: {voice.speech_recognition_fingerprint}")

    bot_version = lex.CfnBotVersion(
        scope, "LexBotVersion",
        bot_id=bot.attr_id,
        description="; ".join(made_with),
        bot_version_locale_specification=[
            lex.CfnBotVersion.BotVersionLocaleSpecificationProperty(
                locale_id=locale,
                bot_version_locale_details=lex.CfnBotVersion.BotVersionLocaleDetailsProperty(
                    source_bot_version="DRAFT",
                ),
            )
            for locale in props.locales
        ],
    )
    bot_version.node.add_dependency(locales_built)

    bot_alias = lex.CfnBotAlias(
        scope, "LexBotAlias",
        bot_id=bot.attr_id,
        bot_alias_name=BOT_ALIAS_NAME,
        bot_alias_tags=[_connect_enabled_tag()],
        bot_version=bot_version.attr_bot_version,
        bot_alias_locale_settings=[
            lex.CfnBotAlias.BotAliasLocaleSettingsItemProperty(
                locale_id=locale,
                bot_alias_locale_setting=lex.CfnBotAlias.BotAliasLocaleSettingsProperty(
                    enabled=True,
                ),
            )
            for locale in props.locales
        ],
    )
    bot_alias.node.add_dependency(bot_version)

    association = connect.CfnIntegrationAssociation(
        scope, "LexBotAssociation",
        instance_id=instance.attr_arn,
        integration_arn=bot_alias.attr_arn,
        integration_type="LEX_BOT",
    )

    depend_on_instance(instance, association)
    association.node.add_dependency(bot_alias)

    return bot_alias


def _build_locales(
        scope: Construct,
        bot: lex.CfnBot,
        assistant: wisdom.CfnAssistant,
        props: ConnectPatternProps.LexBot,
        voice: VoiceProfile,
        role: iam.IRole,
) -> CustomResource:
    def build_function(construct_id: str, handler: str, timeout: Duration, actions: list) -> _lambda.Function:
        function = _lambda.Function(
            scope, construct_id,
            runtime=LAMBDA_RUNTIME,
            architecture=_lambda.Architecture.ARM_64,
            handler=handler,
            timeout=timeout,
            code=_lambda.Code.from_asset(str(ASSETS_PATH / "lex_bot_build")),
        )

        function.add_to_role_policy(
            iam.PolicyStatement(
                actions=actions,
                resources=[bot.attr_arn],
            )
        )

        return function

    provider = cr.Provider(
        scope, "LexBuildWaiterProvider",
        on_event_handler=build_function(
            "FuncOnEventBotBuild", "on_event.handler", Duration.minutes(1),
            ["lex:DescribeBotLocale", "lex:BuildBotLocale"],
        ),
        is_complete_handler=build_function(
            "FuncIsCompleteBotBuild", "is_complete.handler", Duration.minutes(15),
            ["lex:DescribeBotLocale"],
        ),
        query_interval=Duration.seconds(15),
        total_timeout=Duration.minutes(15),
    )

    # A change to any property below makes the custom resource build again.
    # The hash covers what is known at synth time; the assistant ARN is only
    # known at deploy time, so it is passed as a property of its own.
    config = {
        "locales": props.locales,
        "intents": [FALLBACK_INTENT, AI_AGENT_INTENT],
    }

    if voice.speech_recognition_fingerprint:
        config["speech_recognition"] = voice.speech_recognition_fingerprint

    config_hash = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()[:16]

    locales_built = CustomResource(
        scope, "LexBuildWaiter",
        service_token=provider.service_token,
        properties={
            "BotId": bot.attr_id,
            "Locales": props.locales,
            "ConfigHash": config_hash,
            "AssistantArn": assistant.attr_assistant_arn,
            "RoleArn": role.role_arn,
        },
    )
    locales_built.node.add_dependency(bot)

    return locales_built
