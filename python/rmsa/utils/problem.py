"""Domain model for static RMSA with a single working route per demand."""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType

Link = tuple[int, int]
Path = tuple[int, ...]


@dataclass(frozen=True, slots=True)
class Demand:
    id: int
    source: int
    target: int
    bitrate_gbps: int


@dataclass(frozen=True, slots=True)
class Modulation:
    name: str
    line_rate_gbps: int
    reach_km: int
    payload_slots: int


DEFAULT_MODULATIONS = (
    Modulation("SC-DP-QPSK", 100, 2000, 3),
    Modulation("SC-DP-16QAM", 200, 700, 3),
    Modulation("DP-16QAM", 400, 500, 6),
)


@dataclass(frozen=True, slots=True)
class Problem:
    """Directed link lengths in km and all demands to be served together.

    The default grid has 320 slots of 12.5 GHz. Each demand reserves one
    contiguous block containing all of its transponders and a trailing guard.
    """

    nodes: tuple[int, ...]
    link_lengths_km: Mapping[Link, int]
    demands: tuple[Demand, ...]
    modulations: tuple[Modulation, ...] = DEFAULT_MODULATIONS
    slots_per_link: int = 320
    guard_slots: int = 1

    def __post_init__(self) -> None:
        object.__setattr__(self, "nodes", tuple(self.nodes))
        object.__setattr__(self, "demands", tuple(self.demands))
        object.__setattr__(self, "modulations", tuple(self.modulations))
        object.__setattr__(
            self, "link_lengths_km", MappingProxyType(dict(self.link_lengths_km))
        )

        nodes = set(self.nodes)
        if not nodes or len(nodes) != len(self.nodes):
            raise ValueError("Nodes must be nonempty and unique")
        if self.slots_per_link <= 0 or not 0 <= self.guard_slots < self.slots_per_link:
            raise ValueError("The spectrum grid must have room for payload and guard slots")
        for (source, target), length in self.link_lengths_km.items():
            if source not in nodes or target not in nodes or source == target or length <= 0:
                raise ValueError(f"Invalid directed link {(source, target)} with length {length}")

        if len({demand.id for demand in self.demands}) != len(self.demands):
            raise ValueError("Demand IDs must be unique")
        for demand in self.demands:
            if (
                demand.source not in nodes
                or demand.target not in nodes
                or demand.source == demand.target
                or demand.bitrate_gbps <= 0
            ):
                raise ValueError(f"Invalid demand {demand.id}")

        names = {modulation.name for modulation in self.modulations}
        if not names or len(names) != len(self.modulations):
            raise ValueError("At least one modulation with a unique name is required")
        for modulation in self.modulations:
            if (
                not modulation.name
                or modulation.line_rate_gbps <= 0
                or modulation.reach_km <= 0
                or modulation.payload_slots <= 0
            ):
                raise ValueError(f"Invalid modulation {modulation.name!r}")


def demands_from_matrix(
    nodes: Sequence[int], matrix: Sequence[Sequence[int]]
) -> tuple[Demand, ...]:
    """Convert a directed bit-rate matrix to demands with row-major IDs."""
    if len(matrix) != len(nodes) or any(len(row) != len(nodes) for row in matrix):
        raise ValueError("The traffic matrix must have one row and column per node")

    demands = []
    for row_index, row in enumerate(matrix):
        for column_index, bitrate in enumerate(row):
            if bitrate < 0 or (row_index == column_index and bitrate != 0):
                raise ValueError("Traffic must be nonnegative with a zero diagonal")
            if bitrate:
                demands.append(
                    Demand(len(demands), nodes[row_index], nodes[column_index], bitrate)
                )
    return tuple(demands)
