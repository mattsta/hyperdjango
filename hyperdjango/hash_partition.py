"""Validated, fixed PostgreSQL hash layouts shared by all model DDL consumers."""

from dataclasses import dataclass
from typing import TYPE_CHECKING

from hyperdjango.sqlident import qi, validate_identifier

if TYPE_CHECKING:
    from hyperdjango.models import TableMeta


@dataclass(frozen=True, slots=True)
class HashPartition:
    """Partition a table by one declared column into 2–128 power-of-two leaves.

    This declares a fixed layout. Changing an existing table's layout requires an
    explicit migration; CREATE IF NOT EXISTS does not reconcile or repartition it.
    """

    field: str
    count: int

    def __post_init__(self):
        validate_identifier(
            self.field, kind="column", source="HashPartition.field", lowercase=True
        )
        if (
            type(self.count) is not int
            or not 2 <= self.count <= 128
            or self.count & (self.count - 1)
        ):
            raise ValueError(
                "HashPartition.count must be a power of two between 2 and 128"
            )

    def table_names(self, table: str) -> tuple[str, ...]:
        validate_identifier(
            table, kind="table", source="hash-partitioned table", lowercase=True
        )
        # Each child is the table's name plus "_pNN": 58 + 4 stays within
        # PostgreSQL's 63-byte identifier.
        if len(table) > 58:
            raise ValueError(
                "Hash-partitioned table names must be lowercase identifiers of at most 58 bytes"
            )
        return tuple(f"{table}_p{remainder:02d}" for remainder in range(self.count))


def hash_partition_ddl(meta: TableMeta) -> tuple[str, list[str]]:
    """Validate constraints before emitting any parent/child DDL."""
    spec = meta.hash_partition
    if spec is None:
        return "", []
    if not isinstance(spec, HashPartition):
        raise ValueError("Meta.hash_partition must be a HashPartition")
    names = spec.table_names(meta.table)
    if meta.unlogged:
        raise ValueError("Hash-partitioned tables must be logged")
    if spec.field not in meta.fields or spec.field not in meta.pk_fields:
        raise ValueError(
            "The declared hash partition field must be part of the primary key"
        )
    for name, column in meta.fields.items():
        if column.unique and name != spec.field:
            raise ValueError(
                "Every UNIQUE constraint must include the hash partition field"
            )
    for columns in meta.unique_together:
        if spec.field not in columns:
            raise ValueError(
                "Every UNIQUE constraint must include the hash partition field"
            )
    for index in meta.indexes:
        if index.unique and (
            index.expressions
            or spec.field not in tuple(name.lstrip("-") for name in index.fields)
        ):
            raise ValueError(
                "Unique hash-partition indexes require the partition field and no expressions"
            )
    if meta.change_token == spec.field:
        raise ValueError("A change token cannot change a row's hash partition")
    return f" PARTITION BY HASH ({qi(spec.field)})", [
        f"CREATE TABLE IF NOT EXISTS {qi(name)} PARTITION OF {qi(meta.table)} "
        f"FOR VALUES WITH (MODULUS {spec.count}, REMAINDER {remainder})"
        for remainder, name in enumerate(names)
    ]
