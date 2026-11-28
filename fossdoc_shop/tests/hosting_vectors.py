"""Reader of the domain vector files (the format of tenant-hosting.md 4.1) for the tests of the hosting rules."""

import re
from pathlib import Path

VECTORS = Path(__file__).parent.parent / "hosting" / "vectors"
TEMPORARY = VECTORS / "domain-vectors.txt"
HOST = VECTORS / "host-domain-vectors.txt"  # a copy of prod/domain-vectors.txt of tasmail/fossdoc-infra
HOST_PIN = VECTORS / "host-domain-vectors.txt.sha256"

_ESCAPES = re.compile(r"\\([nrt]|x00)")
_CHARS = {"n": "\n", "r": "\r", "t": "\t", "x00": "\x00"}


def expand(field: str) -> str:
	return _ESCAPES.sub(lambda m: _CHARS[m.group(1)], field)


def read_names(path: Path):
	"""The lines of the [names] section: (line number, domain, rule or None when valid, governing comment)."""
	rows, section, comment = [], None, ""
	for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
		if line.startswith("["):
			section = line.strip()
		elif line.startswith("#"):
			comment = line
		elif line.strip() and section == "[names]":
			fields = line.split("\t")
			verdict, domain = fields[0], expand(fields[1])
			assert verdict in ("valid", "invalid"), (number, line)
			rule = int(fields[2]) if verdict == "invalid" else None
			assert (verdict == "valid") == (len(fields) == 2), (number, line)
			rows.append((number, domain, rule, comment))
	return rows
