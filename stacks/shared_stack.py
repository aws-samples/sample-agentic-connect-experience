"""What every experience of the sample shares.

The Connect instance and everything there is one of (``ConnectPattern``), the
support articles two experiences answer from, the chargers of the customers,
and the Lambda function that places outbound calls. No experience lives
here: each one is a stack of its own that reads from this one.
"""

from aws_cdk import (
    CfnOutput,
    RemovalPolicy,
    Stack,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
    aws_s3_deployment as s3_deployment,
)
from constructs import Construct

from connect_pattern import (
    ConnectPattern,
    ConnectPatternProps,
    KnowledgeBase,
    OutboundCaller,
    TurnTaking,
    VoiceProfile,
)

from .common import ASSETS_PATH, CALL_MEMORY, ESCALATION_SUMMARY, TIME_ZONE

INSTANCE_ALIAS = "agentic-connect-experience"


class SharedStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        self.connect_pattern = ConnectPattern(
            self, "ConnectPattern",
            ConnectPatternProps(
                # Amazon voices: no API key to bring. The agent takes the
                # caller's turn as finished after 0.8 seconds of silence; with
                # the pattern's 1.5 seconds it was slow to answer.
                voice=VoiceProfile.amazon(
                    turn_taking=TurnTaking(end_of_turn_timeout_ms=800),
                ),
                country_code_detection_fallback="+1",
                instance=ConnectPatternProps.Instance(
                    alias=INSTANCE_ALIAS,
                    # Aliases are unique across all AWS accounts: each
                    # deployment gets its own, "<alias>-<8 characters>".
                    unique_alias_suffix=True,
                ),
                phone_number=ConnectPatternProps.PhoneNumber(
                    country_code="ES",
                ),
                escalation_queue=ConnectPatternProps.EscalationQueue(
                    time_zone=TIME_ZONE,
                ),
                # No password here: the stack asks for it when it is deployed
                # (--parameters AgenticConnectStack:ConnectAdminPassword=...).
                admin_user=ConnectPatternProps.AdminUser(
                    username="admin",
                ),
                lex_bot=ConnectPatternProps.LexBot(
                    name="AgenticConnectBot",
                    locales=["en_US", "es_ES"],
                ),
                # How a call ended is kept on the customer's profile, for the
                # agents of their next call.
                call_memory=CALL_MEMORY,
                # When an agent passes a caller to a person, that person sees
                # what the call is about next to it, in the agent workspace.
                escalation_summary=ESCALATION_SUMMARY,
            ),
        )

        # The support articles, searched by more than one experience.
        self.support_articles = KnowledgeBase(
            self, "SupportArticles",
            pattern=self.connect_pattern,
            bucket=self._create_support_articles_bucket(),
        )

        # The chargers of every account, with what each one last reported.
        # Signing up gives an account its chargers; the charger doctor reads
        # and restarts them.
        self.chargers = dynamodb.Table(
            self, "ChargersTable",
            partition_key=dynamodb.Attribute(name="AccountNumber", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="ChargerId", type=dynamodb.AttributeType.STRING),
            removal_policy=RemovalPolicy.DESTROY,
        )

        # Places a call that runs any experience:
        # {"customer_phone": "+34600000000", "experience": "TechnicianVisit"}
        self.outbound_caller = OutboundCaller(
            self, "OutboundCaller",
            pattern=self.connect_pattern,
        )

        # What you need after a deploy, printed by "cdk deploy".
        CfnOutput(self, "PhoneNumber", value=self.connect_pattern.phone_number.attr_address)
        CfnOutput(self, "OutboundCallerFunctionName", value=self.outbound_caller.function.function_name)
        CfnOutput(
            self, "ConnectLoginUrl",
            value=f"https://{self.connect_pattern.instance.instance_alias}.my.connect.aws",
        )

    def _create_support_articles_bucket(self) -> s3.Bucket:
        bucket = s3.Bucket(
            self, "SupportArticlesBucket",
            removal_policy=RemovalPolicy.DESTROY,
            auto_delete_objects=True,
            enforce_ssl=True,
        )

        s3_deployment.BucketDeployment(
            self, "DeploySupportArticles",
            sources=[s3_deployment.Source.asset(str(ASSETS_PATH / "customer_support" / "docs"))],
            destination_bucket=bucket,
            prune=True,
            retain_on_delete=False,
        )

        return bucket
