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


def check_file(test, path: Path, cited: bool = False):
	"""The checks of a vector file, for the temporary file and for the copy of the host file alike: the verdict
	and the first failing rule of every line, a line for every rule 1 to 8 and a valid line; with `cited` also that
	the comment above every line names the rule that the line expects (the lines of the temporary file cite them)."""
	from fossdoc_shop.hosting import validate as v

	rows = read_names(path)
	test.assertGreater(len(rows), 0)
	for number, domain, rule, comment in rows:
		test.assertEqual(v.domain_rule(domain), rule, f"{path.name} line {number}: {domain!r}")
		if cited:
			named = {int(n) for n in re.findall(r"rule (\d)", comment)}
			test.assertTrue(named, f"line {number} has no rule comment")
			if rule:
				test.assertIn(
					rule,
					named,
					f"line {number}: {domain!r} expects rule {rule}, the comment says {comment!r}",
				)
	test.assertEqual({r for _n, _d, r, _c in rows if r}, {1, 2, 3, 4, 5, 6, 7, 8})
	test.assertTrue(any(r is None for _n, _d, r, _c in rows))
	return rows
