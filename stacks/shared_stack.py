"""What every experience of the sample shares.

The Connect instance and everything there is one of (``ConnectPattern``), the
support articles two experiences answer from, and the Lambda function that
places outbound calls. No experience lives here: each one is a stack of its
own that reads from this one.
"""

from aws_cdk import (
    CfnOutput,
    CfnParameter,
    RemovalPolicy,
    SecretValue,
    Stack,
    aws_s3 as s3,
    aws_s3_deployment as s3_deployment,
)
from constructs import Construct

from connect_pattern import ConnectPattern, ConnectPatternProps, KnowledgeBase, OutboundCaller

from .common import ASSETS_PATH, TIME_ZONE

INSTANCE_ALIAS = "agentic-connect-experience"


class SharedStack(Stack):
    def __init__(self, scope: Construct, construct_id: str, **kwargs):
        super().__init__(scope, construct_id, **kwargs)

        self.connect_pattern = ConnectPattern(
            self, "ConnectPattern",
            ConnectPatternProps(
                voice_provider="amazon",
                country_code_detection_fallback="+1",
                instance=ConnectPatternProps.Instance(
                    alias=INSTANCE_ALIAS,
                ),
                phone_number=ConnectPatternProps.PhoneNumber(
                    country_code="ES",
                ),
                escalation_queue=ConnectPatternProps.EscalationQueue(
                    time_zone=TIME_ZONE,
                ),
                admin_user=ConnectPatternProps.AdminUser(
                    username="admin",
                    password=self._admin_password(),
                ),
                lex_bot=ConnectPatternProps.LexBot(
                    name="AgenticConnectBot",
                    locales=["en_US", "es_ES"],
                ),
            ),
        )

        # The support articles, searched by more than one experience.
        self.support_articles = KnowledgeBase(
            self, "SupportArticles",
            pattern=self.connect_pattern,
            bucket=self._create_support_articles_bucket(),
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
        CfnOutput(self, "ConnectLoginUrl", value=f"https://{INSTANCE_ALIAS}.my.connect.aws")

    def _admin_password(self) -> SecretValue:
        parameter = CfnParameter(
            self, "ConnectAdminPassword",
            type="String",
            no_echo=True,
            allowed_pattern=r"^(?=.*[a-z])(?=.*[A-Z])(?=.*\d)\S{8,64}$",
            constraint_description=(
                "Password must be 8-64 characters, without spaces, and contain at least "
                "one uppercase letter, one lowercase letter, and one number."
            ),
        )

        return SecretValue.unsafe_plain_text(parameter.value_as_string)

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
