"""Connect Data Tables that hold the language configuration: one row per
country calling code, read by the contact flow at contact time."""

from aws_cdk import aws_connect as connect
from constructs import Construct

from .instance import ConnectInstance
from .props import ConnectPatternProps

# Primary column of every language table.
COUNTRY_CODE_ATTRIBUTE = "country_code"


def create_language_table(
        scope: Construct,
        instance: ConnectInstance,
        props: ConnectPatternProps.DataTable,
) -> connect.CfnDataTable:
    data_table = connect.CfnDataTable(
        scope, f"DataTable{props.name}",
        instance_arn=instance.attr_arn,
        name=props.name,
        description=props.description,
        time_zone=props.time_zone,
        value_lock_level="NONE",
        status="PUBLISHED",
    )

    # Sorted, so that two synths of the same app give the same template.
    attribute_names = sorted({*props.columns, COUNTRY_CODE_ATTRIBUTE})

    attributes = {
        name: connect.CfnDataTableAttribute(
            scope, f"{props.name}{name}Attr",
            instance_arn=instance.attr_arn,
            data_table_arn=data_table.attr_arn,
            name=name,
            value_type="TEXT",
            primary=name == COUNTRY_CODE_ATTRIBUTE,
        )
        for name in attribute_names
    }

    # Attributes are created one after the other: each waits for the previous one.
    previous = None

    for attribute in attributes.values():
        if previous:
            attribute.node.add_dependency(previous)

        previous = attribute

    for country_code, row in props.table_definition.items():
        record = connect.CfnDataTableRecord(
            scope, f"Record{props.name}{country_code}",
            instance_arn=instance.attr_arn,
            data_table_arn=data_table.attr_arn,
            data_table_record=connect.CfnDataTableRecord.DataTableRecordProperty(
                primary_values=[
                    connect.CfnDataTableRecord.ValueProperty(
                        attribute_id=attributes[COUNTRY_CODE_ATTRIBUTE].attr_attribute_id,
                        attribute_value=country_code,
                    )
                ],
                values=[
                    connect.CfnDataTableRecord.ValueProperty(
                        attribute_id=attributes[name].attr_attribute_id,
                        attribute_value=value,
                    )
                    for name, value in row.items()
                ],
            ),
        )

        # Records wait for the whole chain of attributes.
        record.node.add_dependency(previous)

    return data_table
