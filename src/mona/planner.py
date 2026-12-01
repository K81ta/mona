"""Compare declarations and reuse the file sets of unchanged packages."""

from .models import CATEGORIES, SpecError, normalize_manifest, validate_lock


def _declarations(manifest):
    for category in CATEGORIES:
        for name, spec in manifest[category].items():
            yield (category, name), spec


def _index(lock):
    return {(package["category"], package["name"]): package for package in lock["packages"]}


def locked_matches(manifest, lock):
    manifest = normalize_manifest(manifest)
    lock = validate_lock(lock)
    if manifest["directory"] != lock["directory"]:
        return False
    locked = {key: package["spec"] for key, package in _index(lock).items()}
    return dict(_declarations(manifest)) == locked


def plan(manifest, old_lock_or_None, resolve, refresh=()):
    manifest = normalize_manifest(manifest)
    previous = {} if old_lock_or_None is None else _index(old_lock_or_None)
    declarations = dict(_declarations(manifest))
    refresh = set(refresh)
    unknown = refresh - {name for _, name in declarations}
    if unknown:
        raise SpecError(f"unknown package(s) to refresh: {', '.join(sorted(unknown))}")
    packages = []
    for (category, name), spec in declarations.items():
        package = previous.get((category, name))
        if category == "local" and package and package["spec"] != spec and name not in refresh:
            raise SpecError(f"{name}: local path changed; run mona lock --refresh {name}")
        if package is None or package["spec"] != spec or name in refresh:
            package = resolve(category, name, spec)
            if (package.get("category"), package.get("name"), package.get("spec")) != (category, name, spec):
                raise SpecError(f"resolved package disagrees with its declaration: {name}")
        packages.append(package)
    return validate_lock({"lock_version": 2, "directory": manifest["directory"], "packages": packages}, pending=True)
