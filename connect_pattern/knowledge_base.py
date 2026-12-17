"""``KnowledgeBase``: documents an agent can search.

A knowledge base is a construct of its own, and not part of an experience,
because several experiences often answer from the same documents.
"""

from typing import Optional

from aws_cdk import aws_s3 as s3
from constructs import Construct

from .assistant import add_s3_knowledge_base
from .construct import ConnectPattern


class KnowledgeBase(Construct):
    def __init__(
            self,
            scope: Construct,
            construct_id: str,
            *,
            pattern: ConnectPattern,
            bucket: s3.IBucket,
            name: Optional[str] = None,
    ):
        """
        :param pattern: the ``ConnectPattern`` whose assistant gets the knowledge base.
        :param bucket: the bucket that holds the documents.
        :param name: name of the knowledge base. Defaults to the construct ID.
        """
        super().__init__(scope, construct_id)

        self.name = name or construct_id
        self.bucket = bucket

        # What the Retrieve tool of an agent is bound to.
        self.association = add_s3_knowledge_base(self, pattern.assistant, bucket, self.name)
