"""Translate v1 selections without rediscovering previously locked datasets."""

from pathlib import PurePosixPath
import sys

from . import models
from .models import SpecError


def _extract(table, where):
    flag = table.pop("extract", False)
    if type(flag) is not bool:
        raise SpecError(f"{where}: extract must be a boolean")
    return flag


def upgrade_manifest(doc):
    version = doc.unwrap().get("version")
    if type(version) is not int or version != 1:
        raise SpecError("mona migrate expects a v1 manifest")
    models._keys(doc, {"version", "directory", "reference", "reads"}, "v1 manifest")
    for category in ("reference", "reads"):
        for name, spec in models._table(doc.get(category, {}), category).items():
            models._table(spec, name)
            if _extract(spec, name):
                print(f"{name}: v2 installs the compressed archive; update downstream paths", file=sys.stderr)
    doc["version"] = 2
    return models.normalize_manifest(doc.unwrap())


def upgrade_lock(old):
    if type(old.get("lock_version")) is not int or old["lock_version"] != 1:
        raise SpecError("mona migrate expects a v1 lock")
    if not isinstance(old.get("packages"), list):
        raise SpecError("v1 packages must be an array")
    for pkg in old["packages"]:
        models._table(pkg, "v1 package")
        name = models._name(pkg.get("name"))
        models._choice(pkg.get("category"), ("reference", "reads"), "v1 category")
        extract = _extract(models._table(pkg.get("spec"), name), name)
        if not isinstance(pkg.get("files"), list):
            raise SpecError(f"{name}: invalid v1 files")
        for file in pkg["files"]:
            models._table(file, "v1 file")
            path = models._path(file.get("path"), "v1 file path")
            filename = models._path(file.get("filename"), "v1 filename", component=True)
            if _extract(file, path) != extract:
                raise SpecError(f"{path}: conflicting v1 extraction setting")
            if "checksum" not in file and "size_bytes" not in file:
                raise SpecError(f"{path}: missing v1 verification information")
            if extract:
                parent = PurePosixPath(path).parent
                if not filename.lower().endswith((".gz", ".bgz")) or PurePosixPath(path).name != filename.rsplit(".", 1)[0]:
                    raise SpecError(f"{path}: invalid extracted v1 path")
                file["path"] = str(parent / filename)
                print(f"{name}: {path} -> {file['path']} (old file retained)", file=sys.stderr)
    old["lock_version"] = 2
    return models.validate_lock(old, pending=True)
