"""Case equivalences used in .NET ordinal path comparisons."""
import json
from pathlib import Path

# One-code-point equivalences generated with .NET 10 StringComparer.OrdinalIgnoreCase.
with Path(__file__).with_name("ordinal_case.json").open() as stream:
    ORDINAL_CASE = {int(key): value for key, value in json.load(stream).items()}
