"""Check the Markdown conventions used by the installation and development guides."""

import ast
from collections import Counter
import json
from pathlib import Path
import re
import subprocess
from textwrap import dedent
from urllib.parse import unquote, urlsplit

ROOT = Path(__file__).resolve().parents[1]
FENCE = re.compile(r"^ *```(\w*) *\n(.*?)^ *``` *$", re.MULTILINE | re.DOTALL)
LINK = re.compile(r"\]\(([^)\s]+)\)")
NAS_COMPOSE = ROOT / "docs/compose.nas.yaml"


def anchors(prose):
    names = set(re.findall(r'<a id="([^"]+)">', prose))
    for title in re.findall(r"^#{1,6} +(.+)$", prose, re.MULTILINE):
        slug = re.sub(r"[^\w -]", "", title.lower()).replace(" ", "-")
        name, suffix = slug, 0
        while name in names:
            suffix += 1
            name = f"{slug}-{suffix}"
        names.add(name)
    return names


def check_example(language, code):
    if language == "sh":
        result = subprocess.run(["sh", "-n"], input=code, text=True, capture_output=True)
        if result.returncode:
            raise ValueError(result.stderr.strip())
        for snippet in re.findall(r"<<'PYTHON'\n(.*?)^PYTHON$", code, re.MULTILINE | re.DOTALL):
            ast.parse(snippet)
    elif language == "python":
        ast.parse(code)
    elif language == "json":
        json.loads(code)


def yaml_lines(text):
    return [line.rstrip() for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]


def main():
    files = [*ROOT.glob("*.md"), *(ROOT / ".github").rglob("*.md"), *(ROOT / "docs").rglob("*.md")]
    sections, links, errors = {}, [], []
    counts = Counter()
    expected = yaml_lines(NAS_COMPOSE.read_text())
    if yaml_lines((ROOT / "docs/synology/docker-compose.yml").read_text()) != expected:
        errors.append("docs/synology/docker-compose.yml differs from docs/compose.nas.yaml")
    for path in sorted(files):
        text = path.read_text()
        relative = path.relative_to(ROOT)
        blocks = list(FENCE.finditer(text))
        if len(re.findall(r"^ *```", text, re.MULTILINE)) != 2 * len(blocks):
            errors.append(f"{relative}: check for an unclosed code fence")
        for block in blocks:
            language, code = block.groups()
            counts[language] += 1
            try:
                check_example(language, dedent(code))
            except (ValueError, SyntaxError) as error:
                line = text.count("\n", 0, block.start()) + 1
                errors.append(f"{relative}:{line}: {language} example: {error}")
        if path.name in {"install-synology.md", "install-ugreen.md"}:
            examples = [yaml_lines(b[2]) for b in blocks if b[1] == "yaml" and "services:" in b[2]]
            if examples != [expected]:
                errors.append(f"{relative}: expected one full example matching docs/compose.nas.yaml")
        prose = FENCE.sub(lambda m: "\n" * m[0].count("\n"), text)
        sections[path] = anchors(prose)
        for link in LINK.finditer(prose):
            url = urlsplit(link[1])
            if not url.scheme and not url.netloc:
                target = (path.parent / unquote(url.path)).resolve() if url.path else path
                line = prose.count("\n", 0, link.start()) + 1
                links.append((f"{relative}:{line}", link[1], target, unquote(url.fragment)))

    for location, href, target, fragment in links:
        if not target.is_relative_to(ROOT) or not target.exists():
            errors.append(f"{location}: missing local target {href}")
        elif fragment and target.suffix == ".md" and fragment not in sections.get(target, set()):
            errors.append(f"{location}: missing heading {href}")
    if errors:
        raise SystemExit("\n".join(errors))
    print(f"Checked {len(files)} documents, {len(links)} local links, NAS Compose files and examples: {dict(counts)}")


if __name__ == "__main__":
    main()
