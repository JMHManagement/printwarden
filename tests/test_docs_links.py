"""Every relative link in the README and the docs points at a file that exists and, when it has a #anchor, at a
heading that exists. Nothing links into the folders that are not published (design/, LOCAL-DEPLOY.md)."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PAGES = sorted([*ROOT.glob("*.md"), *(ROOT / "docs").glob("*.md")])
LINK = re.compile(r"(?<!\!)\[[^\]]*\]\(([^)\s]+)(?:\s+\"[^\"]*\")?\)")
FENCE = re.compile(r"^(```|~~~)")


def prose(path: Path) -> list[str]:
    """The page's lines outside fenced code blocks, with inline code spans blanked."""
    out, fenced = [], False
    for line in path.read_text(encoding="utf-8").splitlines():
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            out.append(re.sub(r"`[^`]*`", "", line))
    return out


def slug(heading: str) -> str:
    """GitHub's anchor for a heading: lower case, punctuation dropped, spaces to hyphens."""
    text = re.sub(r"`", "", heading).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", "-")


def anchors(path: Path) -> set[str]:
    seen, found = {}, set()
    for line in prose(path):
        m = re.match(r"^#{1,6}\s+(.*?)\s*#*$", line)
        if m:
            base = slug(m.group(1))
            n = seen.get(base, 0)
            seen[base] = n + 1
            found.add(base if n == 0 else f"{base}-{n}")
    return found


def links():
    for page in PAGES:
        for line in prose(page):
            for target in LINK.findall(line):
                if not re.match(r"^(https?:|mailto:)", target):
                    yield page, target


def test_there_are_pages_and_links_to_check():
    assert any(p.name == "README.md" for p in PAGES) and len(list(links())) > 30


def test_every_relative_link_and_anchor_resolves():
    broken = []
    for page, target in links():
        path_part, _, anchor = target.partition("#")
        dest = page if not path_part else (page.parent / path_part).resolve()
        if not dest.exists():
            broken.append(f"{page.relative_to(ROOT)}: {target} (no such file)")
        elif anchor and (dest.suffix != ".md" or anchor not in anchors(dest)):
            broken.append(f"{page.relative_to(ROOT)}: {target} (no such heading)")
    assert not broken, "\n".join(broken)


def test_nothing_links_to_what_is_not_published():
    bad = [f"{page.relative_to(ROOT)}: {target}" for page, target in links()
           if re.search(r"(^|/)design/|LOCAL-DEPLOY", target)]
    assert not bad, "\n".join(bad)


def test_the_changelog_and_the_package_agree_on_the_version():
    from printer_control import __version__
    top = re.search(r"^## (\d+\.\d+\.\d+)", (ROOT / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    assert top and top.group(1) == __version__
