"""``<data_dir>/features.yaml``: the team's own module and feature names, which override guessed ones.

```yaml
modules:
  apply.html: Loans            # guessed module name -> your name
features:
  - name: Apply for loan
    module: Loans
    description: Customer applies for a loan
    pages: ["/apply*"]         # URL paths; * is a wildcard
    tests: ["tests/test_loan.py::*"]
```
"""

from __future__ import annotations

from fnmatch import fnmatch
from pathlib import Path
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from coded_autonomous_qa.safety.guards import SafetyError

FILE_NAME = "features.yaml"
MAX_BYTES = 256 * 1024


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class DeclaredFeature(_Strict):
    name: str = Field(min_length=1, max_length=120)
    module: str | None = None
    description: str = ""
    pages: list[str] = Field(default_factory=list)
    tests: list[str] = Field(default_factory=list)


class FeatureFile(_Strict):
    modules: dict[str, str] = Field(default_factory=dict)
    features: list[DeclaredFeature] = Field(default_factory=list)


def load_feature_file(data_dir: Path) -> FeatureFile:
    """The parsed file, or an empty one when there is none. A file that cannot be understood is refused."""
    path = data_dir / FILE_NAME
    if not path.is_file():
        return FeatureFile()
    try:
        if path.stat().st_size > MAX_BYTES:
            raise ValueError("file is larger than 256 KB")
        return FeatureFile.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")) or {})
    except (OSError, ValueError, yaml.YAMLError, ValidationError) as exc:
        raise SafetyError(f"{path} could not be read: {exc}", code="invalid_features_file") from exc


def page_matches(url: str, patterns: list[str]) -> bool:
    parts = urlsplit(url)
    path = parts.path or "/"
    routed = f"{path}#{parts.fragment}" if parts.fragment else path
    return any(fnmatch(path, p) or fnmatch(routed, p) for p in patterns)
