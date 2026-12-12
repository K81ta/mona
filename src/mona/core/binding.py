"""Validation and explicit projection of typed forest relationships."""

from __future__ import annotations

from collections import Counter, deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from types import MappingProxyType

from .canonical import ValidationError, fields, text
from .models import LogicalInput, identifier, portable_text

_LEAF = "leaf"
_ANY = "any"
_REFERENCE_ROLES = ("genome", "annotation", "auxiliary", "index", "transcriptome", "dictionary")

_RULES = {
    "Sample": {"run": ("Run",)},
    "Run": {"pair": ("Pair", "PartialPair"), "unpaired": ("Unpaired",),
            "technical": ("TechnicalRead",), "file": (_LEAF,)},
    "Pair": {"R1": (_LEAF,), "R2": (_LEAF,)},
    "PartialPair": {"R1": (_LEAF,), "R2": (_LEAF,)},
    "Unpaired": {"read": (_LEAF,)},
    "ReferenceSet": {role: (_LEAF,) for role in _REFERENCE_ROLES},
    "PartialReferenceSet": {role: (_LEAF,) for role in _REFERENCE_ROLES},
    "TechnicalRead": {"technical": (_LEAF,), "index": (_LEAF,)},
    "GenericGroup": {"member": (_ANY,)},
    "OrderedGroup": {"member": (_ANY,)},
}
ORDERED_KINDS = frozenset({"OrderedGroup"})
BINDING_KINDS = frozenset(_RULES)


@dataclass(frozen=True, slots=True)
class Child:
    role: str
    ref: str

    def __post_init__(self) -> None:
        text(self.role)
        identifier(self.ref)

    def to_dict(self) -> dict:
        return {"role": self.role, "ref": self.ref}

    @classmethod
    def from_dict(cls, value: object) -> Child:
        record = fields(value, {"role", "ref"})
        return cls(record["role"], record["ref"])


@dataclass(frozen=True, slots=True)
class Binding:
    id: str
    kind: str
    children: tuple[Child, ...]
    sample_key: str | None = None
    label: str | None = None

    def __post_init__(self) -> None:
        identifier(self.id)
        if text(self.kind) not in BINDING_KINDS:
            raise ValidationError("Unknown binding kind")
        if self.sample_key is not None:
            if self.kind != "Sample":
                raise ValidationError("Only a Sample binding can declare a sample key")
            portable_text(self.sample_key)
        if self.label is not None:
            portable_text(self.label)
        rules = _RULES[self.kind]
        if not isinstance(self.children, (tuple, list)) or not self.children:
            raise ValidationError("A binding requires at least one child")
        if any(not isinstance(child, Child) or child.role not in rules for child in self.children):
            raise ValidationError("A child has an invalid role for its binding kind")
        counts = Counter(child.role for child in self.children)
        if self.kind == "Pair" and (counts["R1"] != 1 or counts["R2"] != 1):
            raise ValidationError("Pair requires one R1 and one R2")
        if self.kind in {"PartialPair", "Unpaired"} and len(self.children) != 1:
            raise ValidationError(f"{self.kind} requires exactly one child")
        if (self.kind == "ReferenceSet" and counts["genome"] != 1) or (
            self.kind == "PartialReferenceSet" and counts["genome"] > 1
        ):
            raise ValidationError(f"Invalid number of genomes for {self.kind}")
        if self.ordered:
            children = tuple(self.children)
        else:
            children = tuple(sorted(self.children, key=lambda child: (child.role, child.ref)))
        object.__setattr__(self, "children", children)

    @property
    def ordered(self) -> bool:
        return self.kind in ORDERED_KINDS

    def to_dict(self) -> dict:
        result = {"id": self.id, "kind": self.kind, "children": [child.to_dict() for child in self.children]}
        if self.sample_key is not None:
            result["sample_key"] = self.sample_key
        if self.label is not None:
            result["label"] = self.label
        return result

    @classmethod
    def from_dict(cls, value: object) -> Binding:
        record = fields(value, {"id", "kind", "children"}, {"sample_key", "label"})
        if not isinstance(record["children"], list):
            raise ValidationError("Binding children must be a JSON array")
        return cls(
            record["id"], record["kind"],
            tuple(Child.from_dict(item) for item in record["children"]),
            text(record["sample_key"]) if "sample_key" in record else None,
            text(record["label"]) if "label" in record else None,
        )


def effective_input_role(input_role: str, edge_role: str | None) -> str:
    """Resolve a semantic leaf edge and reject conflicting double declarations."""
    if edge_role in {None, "member", "file"}:
        return input_role
    if input_role == "file" or input_role == edge_role:
        return edge_role
    if edge_role == "read" and input_role in {"unpaired", "single"}:
        return input_role
    raise ValidationError("Logical input role conflicts with its binding role")


@dataclass(frozen=True, slots=True)
class BindingForest:
    inputs: Mapping[str, LogicalInput]
    parents: Mapping[str, tuple[str, str]]
    postorder: tuple[Binding, ...]
    roots: tuple[str, ...]


def compile_forest(bindings: Iterable[Binding], inputs: Iterable[LogicalInput]) -> BindingForest:
    """Index the validated forest and order each Binding after its descendants."""
    input_by_id: dict[str, LogicalInput] = {}
    for item in inputs:
        if not isinstance(item, LogicalInput):
            raise ValidationError("Forest inputs must be logical input records")
        if item.id in input_by_id:
            raise ValidationError("Duplicate logical input identifier")
        input_by_id[item.id] = item
    by_id: dict[str, Binding] = {}
    for binding in bindings:
        if not isinstance(binding, Binding):
            raise ValidationError("Forest bindings must be binding records")
        if binding.id in by_id or binding.id in input_by_id:
            raise ValidationError("Duplicate binding or logical input identifier")
        by_id[binding.id] = binding
    parents: dict[str, tuple[str, str]] = {}
    remaining = dict.fromkeys(by_id, 0)
    for binding in by_id.values():
        for child in binding.children:
            if child.ref == binding.id:
                raise ValidationError("Binding cannot refer to itself")
            if child.ref in parents:
                raise ValidationError("A binding or logical input has more than one incoming edge")
            item = input_by_id.get(child.ref)
            node = by_id.get(child.ref)
            if node is None and item is None:
                raise ValidationError("Binding refers to an unknown node or logical input")
            accepted = _RULES[binding.kind][child.role]
            kind = node.kind if node is not None else _LEAF
            if _ANY not in accepted and kind not in accepted:
                raise ValidationError("Child kind does not match its binding role")
            if item is not None:
                effective_input_role(item.role, child.role)
            if node is not None:
                remaining[binding.id] += 1
            parents[child.ref] = (binding.id, child.role)
    ready = deque(binding_id for binding_id, count in remaining.items() if count == 0)
    postorder: list[Binding] = []
    while ready:
        binding_id = ready.popleft()
        postorder.append(by_id[binding_id])
        if binding_id in parents:
            parent_id, _ = parents[binding_id]
            remaining[parent_id] -= 1
            if remaining[parent_id] == 0:
                ready.append(parent_id)
    if len(postorder) != len(by_id):
        raise ValidationError("Cycle in binding forest")
    roots = tuple(item for item in (*input_by_id, *by_id) if item not in parents)
    return BindingForest(MappingProxyType(input_by_id), MappingProxyType(parents), tuple(postorder), roots)


def validate_forest(bindings: Iterable[Binding], inputs: Iterable[LogicalInput]) -> None:
    compile_forest(bindings, inputs)


def project_bindings(
    bindings: Iterable[Binding],
    inputs: Iterable[LogicalInput],
    selected: set[str],
) -> tuple[Binding, ...]:
    """Project an explicit selection to a complete forest over the selected inputs."""
    forest = compile_forest(bindings, inputs)
    if not forest.inputs.keys() >= selected:
        raise ValidationError("Binding projection refers to an unknown logical input")
    kept: dict[str, Binding] = {}
    for binding in forest.postorder:
        children = tuple(child for child in binding.children if child.ref in selected or child.ref in kept)
        if not children:
            continue
        kind = binding.kind
        if len(children) != len(binding.children):
            if kind == "Pair":
                kind = "PartialPair"
            elif kind == "ReferenceSet":
                kind = "PartialReferenceSet"
        kept[binding.id] = replace(binding, kind=kind, children=children)
    return tuple(kept[binding_id] for binding_id in sorted(kept))
