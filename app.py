import os

import aws_cdk as cdk

from stacks import ChargerDoctorStack, CustomerSupportStack, SharedStack, TechnicianVisitStack

app = cdk.App()

env = cdk.Environment(
    account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region="us-east-1",
)

# What every experience shares: the Connect instance, the Lex bot, the voice...
shared = SharedStack(app, "AgenticConnectStack", env=env)

# One stack per experience. Deploy the ones you want; each deploys the shared
# stack first if it is not there yet.
CustomerSupportStack(app, "CustomerSupportStack", shared=shared, env=env)
TechnicianVisitStack(app, "TechnicianVisitStack", shared=shared, env=env)
ChargerDoctorStack(app, "ChargerDoctorStack", shared=shared, env=env)

cdk.Tags.of(app).add(key="auto-delete", value="false")

app.synth()
