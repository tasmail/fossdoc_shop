"""Readers of the vector files (the format of tenant-hosting.md 4.1 and 24.7) for the tests of the hosting rules.

The host's files are `prod/domain-vectors.txt` and `prod/init-vectors.txt` of tasmail/fossdoc-infra, copied unchanged
under a first line `# source: tasmail/fossdoc-infra@<sha> ...` with a pinned `.sha256` of the whole copy. The reader
expands the escapes of the host reader (scripts/tenant_vectors.py): `\\n \\r \\t \\\\ \\xHH \\uHHHH \\UHHHHHHHH`; a
`\\xHH` is one raw byte, so a value that is not UTF-8 comes out with lone surrogates (what a host-side `bytes` is to
Python text) and is refused by rule 2 of an organisation name, as the host does.
"""

import re
from pathlib import Path

VECTORS = Path(__file__).parent.parent / "hosting" / "vectors"
SHOP = VECTORS / "shop-domain-vectors.txt"  # the shop's own supplement, not the source of truth
HOST = VECTORS / "host-domain-vectors.txt"  # a copy of prod/domain-vectors.txt of tasmail/fossdoc-infra
HOST_PIN = VECTORS / "host-domain-vectors.txt.sha256"
HOST_INIT = VECTORS / "host-init-vectors.txt"  # a copy of prod/init-vectors.txt
HOST_INIT_PIN = VECTORS / "host-init-vectors.txt.sha256"
SOURCE_HEADER = "# source: tasmail/fossdoc-infra@"

_ESCAPE = re.compile(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U([0-9a-fA-F]{8})|([nrt\\]))")
_SIMPLE = {"n": b"\n", "r": b"\r", "t": b"\t", "\\": b"\\"}


def expand(field: str) -> str:
	"""The field with the escapes of the host reader expanded (a bad escape is an error, as for the host)."""
	out, position = b"", 0
	while True:
		start = field.find("\\", position)
		if start < 0:
			return (out + field[position:].encode("utf-8")).decode("utf-8", "surrogateescape")
		out += field[position:start].encode("utf-8")
		match = _ESCAPE.match(field, start)
		if match is None:
			raise ValueError(f"a bad escape near {field[start : start + 8]!r}")
		hex2, hex4, hex8, simple = match.groups()
		if hex2:
			out += bytes([int(hex2, 16)])
		elif simple:
			out += _SIMPLE[simple]
		else:
			code = int(hex4 or hex8, 16)
			if code > 0x10FFFF or 0xD800 <= code <= 0xDFFF:
				raise ValueError("a surrogate or an out of range code point")
			out += chr(code).encode("utf-8")
		position = match.end()


def read_section(path: Path, name: str):
	"""The records of one section `[name]` of a vector file: (line number, value, rule or None when valid, governing
	comment). `valid TAB value [TAB note]` or `invalid TAB value TAB rule [TAB note]`; the rule is kept as text."""
	rows, section, comment = [], None, ""
	for number, line in enumerate(path.read_text(encoding="utf-8").split("\n"), 1):
		if line.startswith("["):
			section = line.strip()[1:-1]
		elif line.startswith("#"):
			comment = line
		elif line.strip() and section == name:
			fields = line.split("\t")
			verdict = fields[0]
			assert verdict in ("valid", "invalid"), (number, line)
			assert len(fields) in ((2, 3) if verdict == "valid" else (3, 4)), (number, line)
			rows.append((number, expand(fields[1]), fields[2] if verdict == "invalid" else None, comment))
	return rows


def read_names(path: Path):
	"""The lines of the [names] section: (line number, domain, rule or None when valid, governing comment)."""
	return [
		(number, domain, int(rule) if rule is not None else None, comment)
		for number, domain, rule, comment in read_section(path, "names")
	]


def check_file(test, path: Path, cited: bool = False):
	"""The checks of a domain vector file, for the shop supplement and for the copy of the host file alike: the
	verdict and the first failing rule of every line, a line for every rule 1 to 8 and a valid line; with `cited` also
	that the comment above every line names the rule that the line expects (the lines of the supplement cite them)."""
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
