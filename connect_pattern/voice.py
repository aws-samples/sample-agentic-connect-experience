"""How the agent hears and speaks.

``VoiceProfile`` is what a consumer declares: the provider that speaks, who
transcribes the customer, and the turn-taking. The rest of the module turns it
into what each part of the deployment needs: the provider's API key secret,
the parameters of a flow's "Set voice" block, and Lex session attributes.

The voice and the model are not fixed here. A flow reads them at contact time
from the caller's language row (see ``data_tables.py``), from the columns
``<provider>_voice`` and ``<provider>_model``.
"""

from dataclasses import dataclass, field
from typing import Any, Dict, Literal, Optional, Tuple, get_args

from aws_cdk import (
    RemovalPolicy,
    SecretValue,
    aws_iam as iam,
    aws_kms as kms,
    aws_secretsmanager as secretsmanager,
)
from constructs import Construct

VoiceProviderName = Literal["amazon", "deepgram", "elevenlabs"]

SUPPORTED_VOICE_PROVIDERS = get_args(VoiceProviderName)

# Providers that are called with an API key kept in Secrets Manager.
THIRD_PARTY_VOICE_PROVIDERS = ("deepgram", "elevenlabs")

# The provider that says a flow's error message, whoever speaks the rest of the
# call: the one that needs no API key and no service outside AWS. When a
# third-party voice fails (a missing or wrong key, a model the provider
# refuses), an error message in that same voice fails too, and the caller
# hears silence and then the line going dead.
FALLBACK_VOICE_PROVIDER = "amazon"

# Name of the Data Table query the flow template runs to load the language row.
LANG_CONFIG_QUERY = "LangConfig"


@dataclass(frozen=True)
class TurnTaking:
    """How the bot decides that the customer has started and finished speaking.

    Every value becomes a Lex session attribute on the flow's "Get customer
    input" block. ``None`` leaves the Lex default in place.
    """

    # Silence allowed before the customer starts to speak.
    start_timeout_ms: int = 5000
    # Silence after which the customer's turn is over.
    end_of_turn_timeout_ms: int = 1500
    # Longest single utterance.
    max_utterance_ms: int = 30000
    # Whether the customer can interrupt the agent (Lex default: yes).
    barge_in: Optional[bool] = None
    # How sure the recognizer must be that the customer has finished, 0.5 to
    # 0.9 (Advanced speech recognition only; Lex default: 0.7).
    end_of_turn_confidence: Optional[float] = None
    # Languages the customers speak, most likely first, when they are not only
    # the bot locale's (Advanced speech recognition only). Example: ("es", "en-US").
    language_hints: Tuple[str, ...] = ()

    def __post_init__(self):
        confidence = self.end_of_turn_confidence

        if confidence is not None and not 0.5 <= confidence <= 0.9:
            raise ValueError("end_of_turn_confidence must be between 0.5 and 0.9.")

        if len(self.language_hints) > 10:
            raise ValueError("At most 10 language_hints are applied.")

    def lex_session_attributes(self) -> Dict[str, str]:
        attributes = {
            "x-amz-lex:audio:start-timeout-ms:*:*": str(self.start_timeout_ms),
            "x-amz-lex:audio:end-timeout-ms:*:*": str(self.end_of_turn_timeout_ms),
            "x-amz-lex:audio:max-length-ms:*:*": str(self.max_utterance_ms),
        }

        if self.barge_in is not None:
            attributes["x-amz-lex:allow-interrupt:*:*"] = "true" if self.barge_in else "false"

        if self.end_of_turn_confidence is not None:
            attributes["x-amz-lex:audio:end-confidence-threshold:*:*"] = str(self.end_of_turn_confidence)

        if self.language_hints:
            # This attribute takes no intent and slot suffix.
            attributes["x-amz-lex:audio:locale-override"] = ",".join(self.language_hints)

        return attributes


@dataclass(frozen=True)
class VoiceProfile:
    """How the agent hears and speaks. Build one with ``VoiceProfile.amazon()``,
    ``VoiceProfile.deepgram()`` or ``VoiceProfile.elevenlabs()``.

    The voice itself is not chosen here: the flow reads it at contact time
    from the caller's language row.
    """

    # Who turns the agent's text into speech.
    provider: VoiceProviderName = "amazon"
    # Lex speech model preference for every bot locale: "Standard", "Neural",
    # "Advanced" or "Deepgram". None leaves the bot as Lex creates it.
    speech_recognition: Optional[str] = None
    # Deepgram model that transcribes the customer, when speech_recognition is "Deepgram".
    speech_to_text_model: Optional[str] = None
    # API key of the third-party provider (see providers_with_api_key). When
    # given, the provider's secret is created with the key in it; otherwise
    # the key is put in after the deploy.
    api_key: Optional[SecretValue] = None
    turn_taking: TurnTaking = field(default_factory=TurnTaking)

    def __post_init__(self):
        if self.provider not in SUPPORTED_VOICE_PROVIDERS:
            raise ValueError(
                f"Unsupported voice provider '{self.provider}'. "
                f"Choose one of: {', '.join(SUPPORTED_VOICE_PROVIDERS)}."
            )

        if self.speech_recognition == "Deepgram" and not self.speech_to_text_model:
            raise ValueError("Deepgram speech recognition needs a speech_to_text_model.")

    @classmethod
    def amazon(
            cls,
            *,
            advanced_speech_recognition: bool = False,
            turn_taking: Optional[TurnTaking] = None,
    ) -> "VoiceProfile":
        """Amazon Connect agentic voices. ``advanced_speech_recognition`` turns
        on the recognizer that predicts the end of the customer's turn."""
        return cls(
            provider="amazon",
            speech_recognition="Advanced" if advanced_speech_recognition else None,
            turn_taking=turn_taking or TurnTaking(),
        )

    @classmethod
    def deepgram(
            cls,
            *,
            speech_to_text: bool = False,
            speech_to_text_model: str = "nova-3-general",
            api_key: Optional[SecretValue] = None,
            turn_taking: Optional[TurnTaking] = None,
    ) -> "VoiceProfile":
        """Deepgram voices. With ``speech_to_text`` Deepgram also transcribes
        the customer, on every bot locale."""
        return cls(
            provider="deepgram",
            speech_recognition="Deepgram" if speech_to_text else None,
            speech_to_text_model=speech_to_text_model if speech_to_text else None,
            api_key=api_key,
            turn_taking=turn_taking or TurnTaking(),
        )

    @classmethod
    def elevenlabs(
            cls,
            *,
            api_key: Optional[SecretValue] = None,
            turn_taking: Optional[TurnTaking] = None,
    ) -> "VoiceProfile":
        """ElevenLabs voices. The customer is transcribed by Lex."""
        return cls(provider="elevenlabs", api_key=api_key, turn_taking=turn_taking or TurnTaking())

    @property
    def providers_with_api_key(self) -> Tuple[str, ...]:
        """Third-party providers this profile calls, each of which needs its
        API key in a secret. ``api_key`` is the key of the first one."""
        providers = []

        if self.provider in THIRD_PARTY_VOICE_PROVIDERS:
            providers.append(self.provider)

        if self.speech_recognition == "Deepgram" and "deepgram" not in providers:
            providers.append("deepgram")

        return tuple(providers)

    @property
    def speech_recognition_fingerprint(self) -> Optional[str]:
        """Text that changes whenever the bot locales must be built again."""
        if self.speech_recognition is None:
            return None

        return ":".join(filter(None, [self.speech_recognition, self.speech_to_text_model]))


def _lang_config(column: str) -> str:
    """JSONPath of a column of the language row loaded by the flow."""
    return f"$.DataTables.{LANG_CONFIG_QUERY}.{column}"


# The services that read a provider's API key on behalf of a contact.
def _speech_services():
    return [
        iam.ServicePrincipal("lex.amazonaws.com"),
        iam.ServicePrincipal("connect.amazonaws.com"),
    ]


def create_voice_secrets_key(scope: Construct) -> kms.Key:
    """Key that encrypts the API key secrets. Connect and Lex cannot read a
    secret encrypted with the default ``aws/secretsmanager`` key."""
    kms_key = kms.Key(
        scope, "VoiceSecretsKey",
        enable_key_rotation=True,
        removal_policy=RemovalPolicy.DESTROY,
    )

    kms_key.add_to_resource_policy(
        iam.PolicyStatement(
            sid="AllowLexDecrypt",
            effect=iam.Effect.ALLOW,
            principals=_speech_services(),
            actions=[
                "kms:Decrypt",
                "kms:DescribeKey",
            ],
            resources=["*"],
        )
    )

    return kms_key


def create_voice_provider_secret(
        scope: Construct,
        provider: str,
        encryption_key: kms.IKey,
        api_key: Optional[SecretValue] = None,
) -> secretsmanager.Secret:
    """Create the secret for the provider's API key, readable by Lex and Connect.

    Without ``api_key`` the key is put in after the first deploy, as
    ``{"apiToken": "..."}``.
    """
    secret = secretsmanager.Secret(
        scope, f"{provider}ApiKey",
        description=f"{provider} API key for STT/TTS",
        encryption_key=encryption_key,
        removal_policy=RemovalPolicy.DESTROY,
        secret_object_value={"apiToken": api_key} if api_key else None,
    )

    secret.add_to_resource_policy(
        iam.PolicyStatement(
            sid="LexTrust",
            effect=iam.Effect.ALLOW,
            principals=_speech_services(),
            actions=[
                "secretsmanager:GetSecretValue",
            ],
            resources=["*"],
        )
    )

    return secret


def set_voice_parameters(provider: str, secret_arn: Optional[str] = None) -> Dict[str, str]:
    """Parameters of the flow's "Set voice" action for the given provider."""
    parameters = {
        "TextToSpeechVoice": _lang_config(f"{provider}_voice"),
        "TextToSpeechEngine": _lang_config(f"{provider}_model"),
    }

    if provider in THIRD_PARTY_VOICE_PROVIDERS:
        if secret_arn is None:
            raise ValueError(f"Voice provider '{provider}' needs the ARN of its API key secret.")

        parameters["ExternalCredentialSecretARN"] = secret_arn

    return parameters


def set_voice_designer_metadata(provider: str) -> Dict[str, Any]:
    """What the flow designer needs to display the "Set voice" block correctly."""
    if provider in THIRD_PARTY_VOICE_PROVIDERS:
        return {
            "TextToSpeechEngine": {
                "useDynamic": True,
                "voiceProvider": provider,
            },
            "TextToSpeechVoice": {
                "useDynamic": True,
            },
        }

    return {
        "TextToSpeechEngine": {
            "voiceProvider": "connect:agentic",
        },
        "TextToSpeechVoice": {
            "useDynamic": True,
            "languageCode": _lang_config("language_code"),
        },
    }
