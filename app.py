import os

import aws_cdk as cdk

from stacks import ChargerDoctorStack, CustomerSupportStack, FrontDoorStack, SharedStack, TechnicianVisitStack

app = cdk.App()

env = cdk.Environment(
    account=app.node.try_get_context("account") or os.environ.get("CDK_DEFAULT_ACCOUNT"),
    region="us-east-1",
)

# Every stack can be destroyed: termination protection is switched off, also
# on a stack where something had switched it on.
stack_props = dict(env=env, termination_protection=False)

# What every experience shares: the Connect instance, the Lex bot, the voice...
shared = SharedStack(app, "AgenticConnectStack", **stack_props)

# One stack per experience. Deploy the ones you want; each deploys the shared
# stack first if it is not there yet.
customer_support = CustomerSupportStack(app, "CustomerSupportStack", shared=shared, **stack_props)
technician_visit = TechnicianVisitStack(app, "TechnicianVisitStack", shared=shared, **stack_props)
charger_doctor = ChargerDoctorStack(app, "ChargerDoctorStack", shared=shared, **stack_props)

# The experience that answers the phone number. It finds out what the caller
# needs and hands them to one of the others, so it is deployed after them.
FrontDoorStack(
    app, "FrontDoorStack",
    shared=shared,
    experiences=[customer_support.experience, technician_visit.experience, charger_doctor.experience],
    **stack_props,
)

# On the app, so that every stack and every resource in it carries the tag.
cdk.Tags.of(app).add(key="auto-delete", value="false")

app.synth()
