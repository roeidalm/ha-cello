"""Build the manual-install ZIP for extraction into Home Assistant's config directory."""

import json
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
COMPONENT = Path("custom_components/cello")
ASSETS = {
    "manifest.json",
    "services.yaml",
    "strings.json",
    "icons.json",
    "translations/en.json",
    "translations/he.json",
    "brand/icon.png",
    "brand/icon@2x.png",
}


def build(root: Path = ROOT) -> Path:
    """Package only the integration modules and named runtime assets."""
    component = root / COMPONENT
    if component.parent.is_symlink() or component.is_symlink():
        raise ValueError("Refusing to package a linked component directory")
    files = {path.name for path in component.glob("*.py") if path.stem.isidentifier()}
    files.update(name for name in ASSETS if (component / name).is_file())
    for name in files:
        path = component / name
        if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
            raise ValueError(f"Expected a regular component file at {name}")
    if not {"__init__.py", "manifest.json"} <= files:
        raise ValueError("Missing required integration files")
    manifest = json.loads((component / "manifest.json").read_bytes())
    version = manifest["version"]
    if manifest["domain"] != COMPONENT.name or not version or Path(version).name != version:
        raise ValueError("Invalid Cello domain or version")

    output = root / "dist" / f"cello-{version}.zip"
    output.parent.mkdir(exist_ok=True)
    with ZipFile(output, "w") as archive:
        for name in sorted(files):
            # Use fixed timestamps and permissions instead of the developer's local metadata.
            info = ZipInfo((COMPONENT / name).as_posix(), date_time=(1980, 1, 1, 0, 0, 0))
            info.create_system = 3
            info.external_attr = 0o100644 << 16
            archive.writestr(info, (component / name).read_bytes(), compress_type=ZIP_DEFLATED)
    return output


if __name__ == "__main__":
    print(build())
