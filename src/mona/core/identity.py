"""Versioned, bottom-up Merkle identity of the analysis input forest."""

from __future__ import annotations

from collections.abc import Iterable

from .binding import Binding, compile_forest, effective_input_role
from .canonical import ValidationError, digest
from .models import LogicalInput

DATASET_DOMAIN = "mona.dataset/1"
LEAF_DOMAIN = "mona.dataset.leaf/1"
BINDING_DOMAIN = "mona.dataset.binding/1"


def dataset_id(inputs: Iterable[LogicalInput], bindings: Iterable[Binding] = ()) -> str:
    """Hash the complete typed forest while preserving every logical occurrence."""
    forest = compile_forest(bindings, inputs)
    hashes: dict[str, str] = {}
    content_sizes: dict[str, int] = {}
    for item in forest.inputs.values():
        if item.content is None:
            raise ValidationError("Dataset ID requires fixed content for every logical input")
        content_id = item.content.id
        if content_sizes.setdefault(content_id, item.content.size) != item.content.size:
            raise ValidationError("Conflicting sizes for one content identifier")
        _, edge_role = forest.parents.get(item.id, (None, None))
        role = effective_input_role(item.role, edge_role)
        hashes[item.id] = digest(LEAF_DOMAIN, [content_id, role])
    for binding in forest.postorder:
        children = [(child.role, hashes[child.ref]) for child in binding.children]
        if not binding.ordered:
            children.sort()
        hashes[binding.id] = digest(
            BINDING_DOMAIN, [binding.kind, binding.sample_key, [[role, value] for role, value in children]],
        )
    return digest(DATASET_DOMAIN, sorted(hashes[root] for root in forest.roots))
