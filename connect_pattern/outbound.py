"""``OutboundCaller``: call a customer and run an experience.

A Lambda function that places an outbound call from the pattern's phone
number into the contact flow of any experience, chosen by name at call time.
It is how a system of yours (a monitoring alarm, a scheduler, a CRM) starts a
proactive conversation, and a quick way to try an experience without
changing which one answers the phone number.
"""

from typing import Optional

from aws_cdk import (
    Duration,
    aws_connect as connect,
    aws_iam as iam,
    aws_lambda as _lambda,
)
from constructs import Construct

from ._common import ASSETS_PATH, LAMBDA_RUNTIME
from .construct import ConnectPattern


class OutboundCaller(Construct):
    def __init__(
            self,
            scope: Construct,
            construct_id: str,
            *,
            pattern: ConnectPattern,
            phone_number: Optional[connect.CfnPhoneNumber] = None,
    ):
        """
        :param pattern: the ``ConnectPattern`` whose experiences can be run.
        :param phone_number: the number calls are placed from. Defaults to the
            phone number of the pattern.
        """
        super().__init__(scope, construct_id)

        phone_number = phone_number or pattern.phone_number

        if phone_number is None:
            raise ValueError("OutboundCaller needs a phone number to call from.")

        instance_arn = pattern.instance.attr_arn

        # Invoke with {"customer_phone": "+34600000000", "experience": "<name>"}.
        self.function = _lambda.Function(
            self, "Function",
            runtime=LAMBDA_RUNTIME,
            architecture=_lambda.Architecture.ARM_64,
            handler="index.handler",
            code=_lambda.Code.from_asset(str(ASSETS_PATH / "func_start_outbound_call")),
            timeout=Duration.seconds(30),
            environment={
                "INSTANCE_ID": pattern.instance.attr_id,
                "SOURCE_PHONE": phone_number.attr_address,
            },
        )

        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["connect:ListContactFlows"],
                resources=[instance_arn, f"{instance_arn}/contact-flow/*"],
            )
        )

        self.function.add_to_role_policy(
            iam.PolicyStatement(
                actions=["connect:StartOutboundVoiceContact"],
                resources=[f"{instance_arn}/contact-flow/*", f"{instance_arn}/contact/*"],
            )
        )
