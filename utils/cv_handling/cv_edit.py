"""
Tree mechanics for the Document agent: carry out edits on a CV tree, list what
changed, render the tree as Markdown. Pure code, no model.

What this module does NOT do is decide which edits are allowed - that is the
agent's guard step. It is strict on purpose: handed an edit it cannot carry out
(unknown id, a section or entry header, empty text, two edits on one line, an
action other than 'replace') it raises, so a hole in the guards shows up as an
error instead of a silently wrong CV.

    from utils.cv_handling.cv_edit import apply_edits, changed_lines, render_markdown
    new_tree = apply_edits(state.cv_tree, patches.edits)   # state.cv_tree is untouched
    changes = changed_lines(state.cv_tree, new_tree)
    markdown = render_markdown(new_tree)
"""

from __future__ import annotations

import re

from pydantic import BaseModel

from state.state import CVNode, CVTree, Edit, EditAction, NodeKind, SectionType
from utils.cv_handling.cv_extract import LABEL_RE, is_bullet, walk

# Only a sentence-like leaf takes new text. Sections and entry headers carry
# structure (names, employers, dates), so an edit that targets one is a bug upstream.
EDITABLE_KINDS = {NodeKind.BULLET, NodeKind.ITEM}


# What render_without_contact masks (#147). One line only: a match never joins two bullets.
_EMAIL = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)*\.[A-Za-z]{2,}")      # not "mAP@0.5", "react@18.2.0"
# Not after "." or "/" (a DOI's tail), except "Ph.98..." and a second number after a slash.
_PHONE = re.compile(r"(?:(?<![\w/.])|(?<=[Pp][Hh]\.)|(?<=[Mm]ob\.)|(?<=[Tt]el\.)|(?<=\d{10}/))"
                    r"\+?\(?\d[\d \t().\u2010-\u2013-]{7,}\d")
_PROFILE_LINK = re.compile(r"(?:https?://)?(?:www\.)?(?:linkedin|github)\.com/\S+", re.IGNORECASE)
_SITE = re.compile(r"://|www\.|\b[\w-]+\.(?:com|net|org|io|dev|me|app|ai|co|in|uk)\b", re.IGNORECASE)
_POSTCODE = r"(?:\b\d{5,6}\b|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\b)"
_MAYBE_ADDRESS = re.compile(rf"^\W*\d|{_POSTCODE}")        # loose: used only outside a known heading
# Strict twins of the two above, for a line under a known heading, where most lines are content.
_ADDRESS = re.compile(rf"^\W*\d+\w?\s[^,]*,.*{_POSTCODE}")          # "12 Rose Street, Springfield 62704"
_ADDRESS_ROW = re.compile(
    rf",.*{_POSTCODE}\W*$"                                          # "Raleigh, NC 27601"
    r"|^\W*\d+\w?\s.*\b(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|Court|Close|Boulevard|Blvd)\b")
_SITE_ROW = re.compile(
    r"://|www\.|\b(?!(?:asp|ado|vb|socket)\.)[a-z0-9-]+\.(?:com|net|org|io|dev|me|app|ai|co|uk)\b")
_LABEL_ROW = re.compile(
    r"^\W*(?:(?:home |postal )?(?:address|e-?mail|linkedin|github|website|portfolio"
    r"|date of birth|dob|nationality)\b\s*:"
    r"|(?:phone|tel|telephone|mobile|cell)\b\s*:\W*\d)", re.IGNORECASE)      # not "Mobile: Swift"
_YEAR = re.compile(r"(?<!\d)(?:19|20)\d\d(?!\d)")
# Headings that open real content above the first section the parser knows, letters only.
_OPENING_TITLE = re.compile(
    r"(professional|career|executive|personal|work|my)*"
    r"(summary|profile|objective|statement|history|overview|background)|about(me)?"
    r"|(educational|academic)(qualifications?|background|details|profile|records?)"
    r"|(core|key|technical)?(competenc(y|ies)|proficienc(y|ies)|expertise)|areasofexpertise")
_CONTACT_TITLE = re.compile(
    r"contacts?(me|us|info|information|details)?|personal(info|information|details|data)"
    r"|getintouch|address")
_NOT_A_NAME = {"cv", "resume", "curriculumvitae"}
_DATE = re.compile(r"\d{1,2}[./]\d{1,2}[./]\d{2,4}")
# The next three find contact lines the parser filed under a real section (#149), where nearly
# every line is content. Stricter than the ones above: "Global Rank, 12345" must stay.
_PRIVATE_LABEL = re.compile(
    r"^\W*(?:(?:home |postal |permanent |current )?address|date of birth|dob|nationality)\s*:"
    r"|^\W*(?:website|portfolio|blog)\s*:\s*\S+\.\S+\s*$", re.IGNORECASE)
_HOME_ADDRESS = re.compile(
    rf"^\W*(?!(?:19|20)\d\d\s)\d+\w?\s[^,]*,.*{_POSTCODE}"          # "12 Rose Street, Springfield 62704"
    r"|^\W*(?!(?:19|20)\d\d\s)\d+\w?\s.*\b(?:Street|St|Road|Rd|Avenue|Ave|Lane|Ln|Drive|Court|Close|Boulevard|Blvd)\b"
    r"|,\s*[A-Z]{2}\s+\d{5}\W*$"                                    # "Raleigh, NC 27601"
    r"|\b[A-Z]{1,2}\d[A-Z\d]? ?\d[A-Z]{2}\W*$")                      # "London SW1A 1AA"
_CONTACT_LABEL = re.compile(
    r"^\W*(?:location|city|state|country|whatsapp|skype|twitter|(?:phone|tel|telephone|mobile|cell|contact)"
    r"\s*(?:no|number)|e-?mail\s*(?:id|address))\b\.?\s*:", re.IGNORECASE)
CONTACT_TOKEN = re.compile(r"\[(?:name|email|link|phone|contact)\]")
MIN_PROSE_WORDS = 6    # a header line this long, mostly lowercase, is a sentence and not an address
MIN_NAME_CHARS = 5     # a shorter string is too common to mask everywhere


class LineChange(BaseModel):
    node_id: str
    before: str   # "" when the line is not in the old tree
    after: str    # "" when the line is not in the new tree


def index_nodes(tree: CVTree) -> dict[str, CVNode]:
    # in : tree = a CV tree
    # out: {node_id: node} for every node, the root included
    return {n.node_id: n for n in walk(tree.root)}


def apply_edits(tree: CVTree, edits: list[Edit]) -> CVTree:
    # Applies replace edits to a copy of the tree. The input tree is never touched,
    # so any draft can be rebuilt from the original CV plus a patch set.
    # in : tree = the original CV, edits = already-validated edits (action 'replace' only)
    # out: a new tree; only the targeted nodes' `text` differs (`raw_text` keeps the PDF's own text)
    # raises: NotImplementedError (action not 'replace'), KeyError (unknown target),
    #         ValueError (target is not a bullet/item, empty new_text, target edited twice)
    out = tree.model_copy(deep=True)
    nodes = index_nodes(out)
    done: set[str] = set()
    for edit in edits:
        if edit.action != EditAction.REPLACE:
            raise NotImplementedError(
                f"edit on {edit.target_id!r}: action {edit.action.value!r} is not supported, only 'replace'"
            )
        node = nodes.get(edit.target_id)
        if node is None:
            raise KeyError(f"edit targets unknown node {edit.target_id!r}")
        if node.kind not in EDITABLE_KINDS:
            raise ValueError(
                f"edit targets {edit.target_id!r}, a {node.kind.value}: only a bullet or an item can take new text"
            )
        if edit.target_id in done:
            raise ValueError(f"two edits target {edit.target_id!r}")
        text = " ".join((edit.new_text or "").split())
        if not text:
            raise ValueError(f"edit on {edit.target_id!r} has no new_text")
        node.text = text
        done.add(edit.target_id)
    return out


def changed_lines(old: CVTree, new: CVTree) -> list[LineChange]:
    # Which lines differ between two trees (the gate-4 diff, and what Critic/Verifier check first).
    # in : old, new = two CV trees
    # out: one LineChange per node whose text differs, in the new tree's order
    #      (a node present in only one tree counts as a change from/to "")
    before = {n.node_id: n.text for n in walk(old.root)}
    after = {n.node_id: n.text for n in walk(new.root)}
    ids = list(after) + [nid for nid in before if nid not in after]
    return [
        LineChange(node_id=nid, before=before.get(nid, ""), after=after.get(nid, ""))
        for nid in ids
        if before.get(nid, "") != after.get(nid, "")
    ]


def render_markdown(tree: CVTree) -> str:
    # Renders the CV as Markdown, sections in the CV's own order.
    # in : tree = a CV tree (original or patched)
    # out: Markdown text. Not the PDF's layout: the tree keeps text, not styling.
    blocks = [b for b in (_section_block(s) for s in tree.root.children) if b]
    return "\n\n".join(blocks) + "\n"


def render_without_contact(tree: CVTree, original: CVTree | None = None) -> str:
    # render_markdown for text that goes to a model provider (#147): no contact block, and
    # an email, phone, profile link or the candidate's name found further down is masked.
    # The `header` section is everything above the first heading the parser knows, so a
    # "Professional Summary" can sit in it: that part stays (_header_content).
    # in : tree = a CV tree (original or patched), original = the tree before its edits. Give it
    #      for a patched tree: contact lines are found by the PDF's own wording, so a rewritten
    #      skill beside one could not be placed and was left out (#154)
    # out: Markdown text, equal to render_markdown(tree) when there is nothing to withhold
    blocks = []
    safe = contact_free_text(original or tree)
    masked = tree.model_copy(deep=True)
    for node in walk(masked.root):
        if node.node_id in safe:
            node.text = safe[node.node_id] or ("[contact]" if node.kind == NodeKind.ENTRY else "")
    for section, masked_section in zip(tree.root.children, masked.root.children):
        if section.section_type == SectionType.HEADER:
            block = "  \n".join(_header_content([c.text for c in section.children if c.text]))
        elif _CONTACT_TITLE.fullmatch(_letters(section.title or "")):
            # Contact details further down (a sidebar, a closing block): the header's rule.
            block = "  \n".join(_header_content(
                [n.text for n in walk(section) if n is not section and n.text]))
        else:
            block = _section_block(masked_section)
        if block:
            blocks.append(block)
    return _mask("\n\n".join(blocks) + "\n", _tree_name(tree))


def contact_free_text(tree: CVTree) -> dict[str, str]:
    # Contact details the parser filed under a real section: a page-2 "name | email | phone"
    # line under Projects, a "Contact" block after Skills (#149).
    # in : tree = a CV tree (original or patched)
    # out: {node_id: text without them}, only for nodes that hold some. "" = nothing else is on
    #      the node; [email], [phone], [link] or [name] stands where one sat inside real text.
    #      The header section is not in it: callers either skip it or use _header_content
    safe: dict[str, str] = {}
    name = _tree_name(tree)
    for section in tree.root.children:
        if section.section_type == SectionType.HEADER:
            continue
        in_contact = False               # below a "Contact" line, until something clearly else
        for node in walk(section):
            if node is section or node.attrs.get("fragment") == "1":     # items go with their group
                continue
            # The PDF's own lines: the parser may have joined a contact line onto a real one.
            lines = [" ".join(l.split()) for l in (node.raw_text or node.text).split("\n") if l.strip()]
            marked: list[tuple[str, bool]] = []
            for line in lines:
                title = _is_contact_title(line)
                if title or (in_contact and _ends_contact(line)):
                    in_contact = title
                private = title or _is_private_line(line, name, section.section_type)
                marked.append((line, private or (in_contact and not _is_sentence(line))))

            items = [c for c in node.children if c.attrs.get("fragment") == "1"]
            if items:
                safe.update(_safe_items(node, items, marked, name))
                continue
            text = _mask(_cut_hidden([node.text], marked)[0], name)
            if text != node.text:
                safe[node.node_id] = text
    return safe


def drop_tokens(text: str) -> str:
    # "Churn Model | [link]" -> "Churn Model", for text a writer could copy into the CV.
    # in : text from contact_free_text
    # out: the text with no placeholder; unchanged when it holds none
    if not CONTACT_TOKEN.search(text):
        return text
    parts = (p.replace("()", "").strip(" ,;:-–—·•") for p in CONTACT_TOKEN.sub("", text).split("|"))
    return " | ".join(" ".join(p.split()) for p in parts if p)


def _safe_items(group: CVNode, items: list[CVNode], lines: list[tuple[str, bool]], name: str) -> dict[str, str]:
    # A skills group is one text cut at its separators, so a hidden PDF line can sit inside an
    # item ("SQL Contact 12 Rose Street") or span several.
    # in : group = the skills entry, items = its fragments, lines = its PDF lines with "hidden?"
    # out: contact_free_text's entries for the items and, when one changed, the group
    safe = {}
    for item, text in zip(items, _cut_hidden([i.text for i in items], lines, skip=group.title)):
        text = _mask(text, name)
        if text != item.text:
            safe[item.node_id] = text
    if safe:
        body = " | ".join(t for t in (safe.get(i.node_id, i.text) for i in items) if t)
        safe[group.node_id] = _mask(f"{group.title}: {body}" if group.title and body else body, name)
    return safe


def _cut_hidden(texts: list[str], lines: list[tuple[str, bool]], skip: str = "") -> list[str]:
    # Removes the hidden PDF lines from texts made of those lines. Matched by position, on
    # letters and digits only: the parser repairs spaces, and "Git" is also inside "github".
    # in : texts = node texts in reading order, lines = (PDF line, hidden?), skip = a label the
    #      first line opens with and no text repeats
    # out: one text per input; "" when all of it was hidden or it cannot be placed
    if not any(hidden for _, hidden in lines):
        return list(texts)
    stream = "".join(_squash(line) for line, _ in lines)
    flags = [hidden for line, hidden in lines for _ in _squash(line)]
    at = len(_squash(skip)) if stream.startswith(_squash(skip)) else 0
    out = []
    for text in texts:
        key = _squash(text)
        found = stream.find(key, at)
        if not key or found < 0:
            out.append("")               # unsure: leave it out rather than send it
            continue
        at = found + len(key)
        if not any(flags[found:at]):
            out.append(text)
            continue
        kept, pos, keep = [], found, True
        for ch in text:
            if _squash(ch):
                keep = not flags[pos]
                pos += 1
            if keep:
                kept.append(ch)
        rest = " ".join("".join(kept).split()).strip(" ,;:|-–—·•(")
        out.append(rest if _squash(rest) else "")
    return out


def _squash(text: str) -> str:
    return re.sub(r"[^a-z0-9]", "", text.lower())


def _is_contact_title(line: str) -> bool:
    # A heading, not a wrapped bullet's last word ("... for each IP" / "address.").
    return line[:1].isupper() and not line.endswith(".") and bool(_CONTACT_TITLE.fullmatch(_letters(line)))


def _ends_contact(line: str) -> bool:
    # A bullet, another heading, or a labelled row such as "Tools: Git" is content again.
    if is_bullet(line) or _OPENING_TITLE.fullmatch(_letters(line)):
        return True
    return (LABEL_RE.match(line) is not None and "://" not in line and mask_contact(line) == line
            and not _LABEL_ROW.search(line) and not _CONTACT_LABEL.search(line))


def _is_private_line(line: str, name: str, section_type: SectionType) -> bool:
    # in : line = one PDF line inside a real section
    # out: True when the whole line is contact details; one that only mentions an email is masked
    if _PRIVATE_LABEL.search(line):
        return True
    if len(set(CONTACT_TOKEN.findall(_mask(line, name)))) >= 2 and not _is_sentence(line):
        return True                      # a repeated page header: "Jane Doe | Raleigh | [email]"
    if section_type in (SectionType.EDUCATION, SectionType.EXPERIENCE):
        return False                     # a school's or an employer's address is content
    return bool(_HOME_ADDRESS.search(line)) and not re.search(r"\b[a-z][a-z]+", line)


def _tree_name(tree: CVTree) -> str:
    # out: the candidate's name as the header section's first lines give it, or ""
    for section in tree.root.children:
        if section.section_type == SectionType.HEADER:
            lines = [c.text for c in section.children if c.text]
            content = _header_content(lines)
            name = _candidate_name(lines[:lines.index(content[0])] if content else lines)   # never "Profile"
            if name:
                return name
    return ""


def _mask(text: str, name: str) -> str:
    # mask_contact plus the candidate's name, which a running page header repeats.
    text = mask_contact(text)
    if name:
        text = re.sub(rf"(?<!\w){re.escape(name)}(?!\w)", "[name]", text, flags=re.IGNORECASE)
    return text


def mask_contact(text: str) -> str:
    # in : any text
    # out: the same text with emails, profile links and phone numbers as [email], [link], [phone]
    text = _PROFILE_LINK.sub("[link]", _EMAIL.sub("[email]", text))
    return _PHONE.sub(lambda m: "[phone]" if _is_phone(m.group()) else m.group(), text)


def mask_private(text: str, tree: CVTree | None) -> str:
    # mask_contact plus the candidate's name and every full web address, for text beside the CV
    # (evidence, a fit report): there is no "Portfolio:" row to drop there, as the draft has.
    # in : any text, tree = the candidate's CV tree, or None when there is no name to read
    text = re.sub(r"(?:https?://|www\.)[^\s<>()\[\]\"',;]+", "[link]", text, flags=re.IGNORECASE)
    return _mask(text, _tree_name(tree) if tree is not None else "")


def _is_phone(run: str) -> bool:
    # Has a phone's digit count and is not a date or number range ("01.06.19 - 30.09.21",
    # "10 000 - 20 000") or an ISBN.
    digits = re.sub(r"\D", "", run)
    if len(digits) < 10 or len(_YEAR.findall(run)) >= 2:
        return False
    if len(digits) == 13 and digits.startswith(("978", "979")):
        return False
    sides = [side.strip() for side in re.split(r"[\u2010-\u2013-]", run)]
    if run.startswith("+") or len(sides) != 2:
        return True
    if all(_DATE.fullmatch(side) for side in sides):
        return False
    low, high = (re.sub(r"\D", "", side) for side in sides)
    is_range = (5 <= len(low) <= 9 and 5 <= len(high) <= 9 and "0" not in (low[0], high[0])
                and int(low) < int(high)
                and not (re.fullmatch(r"\d{5}[\u2010-\u2013-]\d{5}", run)      # "12345-67890", never spaced
                         and int(low) % 100 and int(high) % 100))
    return not is_range                              # "(919) 555 - 0123" splits 6 / 4: a phone


def _letters(line: str) -> str:
    return re.sub(r"[^a-z]", "", line.lower())


def _header_content(lines: list[str]) -> list[str]:
    # The header section's lines that are CV content, not contact details. Anything unclear
    # counts as contact: a short line hidden from the Critic costs little, a home address sent
    # cannot be taken back.
    # in : lines = the header section's lines, top first
    # out: every heading in _OPENING_TITLE with the lines under it, minus contact rows. Outside
    #      such a heading (above the first, or after a "Contact" one) only clean sentences
    kept, under_title = [], False
    for line in lines:
        if _OPENING_TITLE.fullmatch(_letters(line)):
            under_title, keep = True, True
        elif _CONTACT_TITLE.fullmatch(_letters(line)):
            under_title, keep = False, False
        elif under_title:
            keep = not _is_contact_row(line)
        else:
            keep = (_is_sentence(line) and mask_contact(line) == line
                    and not _SITE.search(line) and not _MAYBE_ADDRESS.search(line)
                    and not _LABEL_ROW.search(line))
        if keep:
            kept.append(line)
    return kept


def _is_sentence(line: str) -> bool:
    # Counts whole plain words only, so the pieces of a web address are not words.
    words = [w for w in (t.strip(".,;:()'\"") for t in line.split()) if w.replace("-", "").isalpha()]
    return len(words) >= MIN_PROSE_WORDS and sum(w[0].islower() for w in words) * 2 > len(words)


def _is_contact_row(line: str) -> bool:
    # A contact line under a known heading (a sidebar's rows run on after "Profile").
    # A sentence that mentions a link stays, masked; a skills row naming ASP.NET stays too.
    if _LABEL_ROW.search(line):
        return True
    return not _is_sentence(line) and bool(
        mask_contact(line) != line or _SITE_ROW.search(line)
        or _ADDRESS.search(line) or _ADDRESS_ROW.search(line))


def _candidate_name(lines: list[str]) -> str:
    # in : lines = the withheld lines at the very top
    # out: the name, or "" when unsure ("Jane Doe +1 919 555 0123" -> "Jane Doe")
    # Only the first line that starts with plain text is tried. Looking further would find a
    # job title or a city and mask that all over the CV.
    for line in lines:
        cuts = [m.start() for m in (_EMAIL.search(line), _SITE.search(line),
                                    re.search(r"[\d|•·,+(:]|\s[-–—]\s", line),
                                    re.search(r"\b(?:phone|mobile|tel|e-?mail|address|linkedin)\b",
                                              line, re.IGNORECASE)) if m]
        part = line[:min(cuts, default=len(line))].strip(" -–")
        if not part or _letters(part) in _NOT_A_NAME or _CONTACT_TITLE.fullmatch(_letters(part)):
            continue
        return part if len(part) >= MIN_NAME_CHARS and len(part.split()) <= 5 else ""
    return ""


def _section_block(section: CVNode) -> str:
    if section.section_type == SectionType.HEADER:
        lines = [c.text for c in section.children if c.text]
        if not lines:
            return ""
        head = f"# {lines[0]}"
        return head + ("\n\n" + "  \n".join(lines[1:]) if len(lines) > 1 else "")

    parts = [f"## {section.title}"]
    loose: list[str] = []            # list lines that sit directly under the section

    def flush() -> None:
        if loose:
            parts.append("\n".join(loose))
            loose.clear()

    for child in section.children:
        if child.kind == NodeKind.ENTRY and section.section_type == SectionType.SKILLS:
            loose.append(_skill_group(child))
        elif child.kind == NodeKind.ENTRY:
            flush()
            rows = [f"### {child.text}"] + [f"- {c.text}" for c in child.children if c.text]
            parts.append("\n".join(rows))
        elif child.text:
            loose.append(f"- {child.text}")
    flush()
    return "\n\n".join(parts)


def _skill_group(group: CVNode) -> str:
    # A skills group is rebuilt from its items, not from group.text, which is
    # the PDF's joined line and would go stale after an item is edited.
    items = [c.text for c in group.children if c.text]
    if not items:
        return f"- {group.text}"
    label = group.attrs.get("group") or group.title
    body = " | ".join(items)
    return f"- **{label}:** {body}" if label else f"- {body}"
