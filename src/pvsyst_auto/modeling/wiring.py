"""Create proposed circuits without reinterpreting installed evidence."""

from pvsyst_auto.domain import InstalledWiring, ProposedWiring, Topology, require


def propose_wiring(
    topology: Topology, *, authorization_ids: tuple[str, ...],
    parent: InstalledWiring | ProposedWiring | None,
) -> ProposedWiring:
    """Bind a new topology to its immediate parent. ProjectSpec resolves the citations."""
    require(type(topology) is Topology, "provide a physical string topology")
    require(type(authorization_ids) is tuple and authorization_ids, "cite proposal authorization")
    require(all(type(item) is str and item.strip() == item and item for item in authorization_ids),
            "supply nonblank authorization IDs without surrounding whitespace")
    parent_id = None
    if parent is not None:
        require(type(parent) in (InstalledWiring, ProposedWiring), "identify the wiring parent")
        parent_id = parent.topology.topology_id
        require(topology.topology_id != parent_id, "identify a distinct child topology")
        if type(parent) is InstalledWiring:
            require(set(authorization_ids).isdisjoint(parent.supporting_fact_ids),
                    "installed wiring evidence is not change authorization")
        else:
            require(set(authorization_ids).difference(parent.authorization_ids),
                    "cite separate child revision authorization")
    return ProposedWiring(topology, authorization_ids, parent_id)
