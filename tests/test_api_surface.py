"""The shape of everything public, pinned: it changes on purpose or not at all.

`tests/api_surface.txt` lists every public name and the shape of its signature:
the names of its parameters, their kinds, and which have defaults. Annotations
are left out, since they print differently from one Python to the next and are
held by `tests/typing/` and by `pyright --verifytypes`.

When a change to the public API is meant, write the listing again with
`just api-surface`, and look at what changed in it before committing.
"""

import ast
import importlib
import inspect
import re
import sys
import textwrap
from pathlib import Path
from types import ModuleType
from typing import cast

import paceapi

ROOT = Path(__file__).resolve().parents[1]
LISTING = Path(__file__).with_name("api_surface.txt")
DOCUMENTED = re.compile(r"^::: (paceapi[\w.]*)$", re.MULTILINE)
"""A module the API reference documents, and so a public one."""


def documented() -> list[str]:
    """The modules the API reference documents, in its order."""
    page = (ROOT / "docs/reference.md").read_text(encoding="utf-8")
    return [str(name) for name in DOCUMENTED.findall(page)]


def defined_in(module: ModuleType) -> list[str]:
    """The public names a module defines itself, as its source has them."""
    source = Path(cast("str", module.__file__)).read_text(encoding="utf-8")
    names: list[str] = []
    for node in ast.parse(source).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            names.append(node.name)
        elif isinstance(node, ast.TypeAlias):
            names.append(node.name.id)
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            names.append(node.target.id)
        elif isinstance(node, ast.Assign):
            names.extend(target.id for target in node.targets if isinstance(target, ast.Name))
    declared = cast("list[str] | None", getattr(module, "__all__", None))
    public = [name for name in names if not name.startswith("_")]
    return sorted(set(public if declared is None else declared))


def shape(function: object) -> str:
    """A signature without its annotations: names, kinds, and which have a default."""
    parts: list[str] = []
    kinds = inspect.Parameter
    star = False
    parameters = list(inspect.signature(cast("type", function)).parameters.values())
    for at, parameter in enumerate(parameters):
        text = parameter.name + ("" if parameter.default is kinds.empty else "=…")
        if parameter.kind is kinds.VAR_POSITIONAL:
            text, star = "*" + text, True
        elif parameter.kind is kinds.VAR_KEYWORD:
            text = "**" + text
        elif parameter.kind is kinds.KEYWORD_ONLY and not star:
            parts.append("*")
            star = True
        parts.append(text)
        following = parameters[at + 1].kind if at + 1 < len(parameters) else None
        if parameter.kind is kinds.POSITIONAL_ONLY and following is not kinds.POSITIONAL_ONLY:
            parts.append("/")
    return "(" + ", ".join(parts) + ")"


def members(cls: type) -> list[str]:
    """A class's public members, its own and those it has from a class of this package."""
    found: dict[str, str] = {}
    protocol = bool(getattr(cls, "_is_protocol", False))
    for owner in cls.__mro__:
        if not owner.__module__.startswith("paceapi"):
            continue
        for name in getattr(owner, "__dataclass_fields__", {}):
            found.setdefault(name, f"{name}: a field")
        for name, value in vars(owner).items():
            special = name in {"__init__", "__call__"} and not (protocol and name == "__init__")
            if name in found or (name.startswith("_") and not special):
                continue
            if isinstance(value, property):
                found[name] = f"{name}: a property" + (", settable" if value.fset else "")
            elif isinstance(value, (staticmethod, classmethod)):
                # As it is called on the class: a class method without the class.
                found[name] = name + shape(cast("object", getattr(owner, name)))
            elif inspect.isfunction(value):
                found[name] = name + shape(value)
            else:
                found.setdefault(name, f"{name}: an attribute")
        for name in set_when_made(owner):
            found.setdefault(name, f"{name}: an attribute")
    return [found[name] for name in sorted(found)]


def set_when_made(owner: type) -> list[str]:
    """The public attributes a class's own `__init__` sets on the object it makes."""
    made = vars(owner).get("__init__")
    if not inspect.isfunction(made):
        return []
    try:
        source = textwrap.dedent(inspect.getsource(made))
    except OSError:  # written by `dataclass`, whose fields are listed already
        return []
    names: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        else:
            continue
        names.extend(
            target.attr
            for target in targets
            if isinstance(target, ast.Attribute)
            and isinstance(target.value, ast.Name)
            and target.value.id == "self"
            and not target.attr.startswith("_")
        )
    return names


def described(name: str, value: object) -> list[str]:
    """One public name, and what it is, as lines of the listing."""
    if inspect.isclass(value):
        return [f"  class {name}", *(f"    {member}" for member in members(value))]
    if inspect.isroutine(value):
        return [f"  {name}{shape(value)}"]
    if type(value).__name__ == "TypeAliasType":
        return [f"  {name}: a type"]
    return [f"  {name}: {type(value).__name__}"]


def listing() -> str:
    """Everything public, as text."""
    lines = ["paceapi", *(f"  {name}" for name in sorted(paceapi.__all__)), ""]
    for path in documented():
        module = importlib.import_module(path)
        lines.append(path)
        for name in defined_in(module):
            lines.extend(described(name, getattr(module, name)))
        lines.append("")
    return "\n".join(lines)


def test_the_public_surface_is_what_the_listing_says() -> None:
    assert listing() == LISTING.read_text(encoding="utf-8"), (
        "The public API is not what tests/api_surface.txt says it is. If the change is "
        "meant, run `just api-surface` and read what changed before committing it."
    )


def test_everything_the_package_exports_is_in_the_reference() -> None:
    public = {name for path in documented() for name in defined_in(importlib.import_module(path))}
    # The version is the package's own, and says which release this is.
    assert sorted(set(paceapi.__all__) - public) == ["__version__"]


def test_what_the_package_exports_is_the_very_thing_the_reference_documents() -> None:
    # A name is not enough: `paceapi.Cache` bound to something else by mistake would
    # still be a name the reference has.
    modules = [importlib.import_module(path) for path in documented()]
    for name in sorted(set(paceapi.__all__) - {"__version__"}):
        homes = [module for module in modules if name in defined_in(module)]
        assert homes, name
        assert all(getattr(paceapi, name) is getattr(home, name) for home in homes), name


def test_attributes_set_when_an_object_is_made_are_in_the_listing() -> None:
    # `deadline.seconds` and `limiter.header_style` are public, and no class body names them.
    assert "    seconds: an attribute" in described("Deadline", paceapi.Deadline)
    assert "    header_style: an attribute" in described("Limiter", paceapi.Limiter)
    assert not [line for line in described("Limiter", paceapi.Limiter) if "_report" in line]


def test_a_shape_says_what_kind_each_parameter_is() -> None:
    def every_kind(
        a: int, /, b: int, c: int = 0, *rest: int, d: int, e: int = 0, **more: int
    ) -> None:
        del a, b, c, rest, d, e, more

    def keyword_only(a: int, *, b: int = 0) -> None:
        del a, b

    assert shape(every_kind) == "(a, /, b, c=…, *rest, d, e=…, **more)"
    assert shape(keyword_only) == "(a, *, b=…)"


if __name__ == "__main__":
    LISTING.write_text(listing(), encoding="utf-8")
    sys.stdout.write(f"Wrote {LISTING.relative_to(ROOT)}.\n")
