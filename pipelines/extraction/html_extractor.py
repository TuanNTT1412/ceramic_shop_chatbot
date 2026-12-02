"""Extract ordered text blocks and structural metadata from local HTML."""

from collections import Counter
from hashlib import sha256
from html import escape
import json
import re

from bs4 import BeautifulSoup, Comment, NavigableString, Tag


PARSER = "html.parser"
HEADINGS = {f"h{level}" for level in range(1, 7)}
BLOCK_TYPES = {
    **dict.fromkeys(HEADINGS, "heading"),
    "p": "paragraph",
    "ul": "list",
    "ol": "list",
    "table": "table",
    "figcaption": "caption",
    "blockquote": "quote",
}
WRAPPERS = {"main", "article", "section", "div", "figure", "details", "address", "dl", "dt", "dd", "pre"}
EXCLUDE = (
    "nav, header, footer, aside, script, style, noscript, template, svg, "
    "form, button, [role=navigation], [role=banner], [role=contentinfo], "
    "[hidden], [aria-hidden=true], .cart, .widget_shopping_cart, .woocommerce-mini-cart"
)
HTML_SPACE = re.compile(r"[ \t\r\n\f]+")


class ExtractionError(ValueError):
    """The source, configuration, or output failed an extraction check."""


def unique_match(soup, selector, label):
    matches = soup.select(selector)
    if len(matches) != 1:
        raise ExtractionError(f"{label} must match exactly one element ({len(matches)}): {selector}")
    return matches[0]


def dom_selector(element):
    """Build a selector against the original parsed document, including sibling positions."""
    parts = []
    while isinstance(element, Tag) and element.name != "[document]":
        position = len(element.find_previous_siblings(element.name)) + 1
        parts.append(f"{element.name}:nth-of-type({position})")
        element = element.parent
    return " > ".join(reversed(parts))


def plain_text(nodes, hidden, omit=()):
    # HTML collapses whitespace within a text node. Preserve only explicit line breaks.
    def fragments(node):
        if id(node) in hidden or isinstance(node, Comment):
            return
        if isinstance(node, NavigableString):
            yield HTML_SPACE.sub(" ", str(node))
        elif isinstance(node, Tag) and node.name not in omit:
            if node.name == "br" or node.name == "hr":
                yield "\n"
            else:
                block = node.name in BLOCK_TYPES or node.name in WRAPPERS or node.name in {"li", "tr", "td", "th"}
                if block:
                    yield "\n"
                for child in node.children:
                    yield from fragments(child)
                if block:
                    yield "\n"

    text = "".join(part for node in nodes for part in fragments(node))
    return "\n".join(HTML_SPACE.sub(" ", line).strip(" ") for line in text.split("\n") if line.strip())


def article_blocks(container, hidden, captions):
    """Yield (type, element, optional child range, nodes) in source order."""
    pending = []

    def flush():
        if pending:
            first, last = pending[0][0], pending[-1][0]
            yield "paragraph", container, (first, last), [node for _, node in pending]
            pending.clear()

    for index, node in enumerate(container.children, 1):
        if id(node) in hidden:
            continue
        if id(node) in captions:
            yield from flush()
            yield "caption", node, None, list(node.children)
        elif isinstance(node, Tag) and node.name in BLOCK_TYPES:
            yield from flush()
            yield BLOCK_TYPES[node.name], node, None, list(node.children)
        elif isinstance(node, Tag) and (
            node.name in WRAPPERS or node.find(lambda tag: tag.name in BLOCK_TYPES or id(tag) in captions)
        ):
            yield from flush()
            yield from article_blocks(node, hidden, captions)
        else:
            pending.append((index, node))
    yield from flush()


def list_structure(element, hidden):
    items = []
    for child in element.find_all("li", recursive=False):
        if id(child) in hidden:
            continue
        nested = [
            list_structure(item, hidden)
            for item in child.find_all(["ul", "ol"])
            if id(item) not in hidden and item.find_parent(["ul", "ol"]) is element
        ]
        items.append({"text": plain_text(child.children, hidden, {"ul", "ol"}), "lists": nested})
    return {
        "ordered": element.name == "ol",
        "start": element.get("start"),
        "items": items,
    }


def table_structure(element, hidden, header_rows):
    caption = element.find("caption", recursive=False)
    rows = []
    for row in element.find_all("tr"):
        if id(row) in hidden or row.find_parent("table") is not element:
            continue
        section = row.parent.name
        cells = [
            {
                "type": "header" if cell.name == "th" else "data",
                "text": plain_text(cell.children, hidden),
                "rowSpan": cell.get("rowspan", "1"),
                "colSpan": cell.get("colspan", "1"),
            }
            for cell in row.find_all(["th", "td"], recursive=False)
            if id(cell) not in hidden
        ]
        rows.append({
            "section": section if section in {"thead", "tbody", "tfoot"} else None,
            "isHeader": id(row) in header_rows or section == "thead" or bool(cells) and all(
                cell["type"] == "header" for cell in cells
            ),
            "cells": cells,
        })
    return {
        "caption": plain_text(caption.children, hidden) if caption and id(caption) not in hidden else None,
        "rows": rows,
    }


def visible_links(nodes, hidden):
    for node in nodes:
        if not isinstance(node, Tag) or id(node) in hidden:
            continue
        if node.name == "a" and node.has_attr("href"):
            yield {
                "text": plain_text(node.children, hidden),
                "href": node["href"],
                "selector": dom_selector(node),
            }
        yield from visible_links(node.children, hidden)


def article_scope(soup, config):
    """Resolve the editorial title, disjoint body regions and interface exclusions."""
    title = unique_match(soup, config["titleSelector"], "Title")
    regions = [unique_match(soup, config["contentSelector"], "Article body")]
    regions.extend(unique_match(soup, selector, "Additional article region")
                   for selector in config.get("additionalContentSelectors", []))
    if title.name not in HEADINGS:
        raise ExtractionError("Title selector must identify a heading")
    region_ids = {id(region) for region in regions}
    if len(region_ids) != len(regions) or any(id(parent) in region_ids for region in regions for parent in region.parents):
        raise ExtractionError("Article body regions overlap")

    excluded = soup.select(", ".join([EXCLUDE, *config.get("excludeSelectors", [])]))
    hidden = {id(node) for tag in excluded for node in (tag, *tag.descendants)}
    if region_ids & hidden:
        raise ExtractionError("Article body region matches an exclusion")
    return title, regions, excluded, hidden


def extract_html(raw, source_id, source_hash, config):
    """Return the parsed DOM and the records used to produce both output formats."""
    soup = BeautifulSoup(raw, PARSER)
    if soup.contains_replacement_characters:
        raise ExtractionError("Decoding inserted replacement characters")
    title, regions, excluded, hidden = article_scope(soup, config)
    # An explicit title inside an article header is admitted without admitting its siblings.
    title_hidden = {id(node) for tag in excluded if any(parent is title for parent in tag.parents)
                    for node in (tag, *tag.descendants)}
    captions = {id(tag) for selector in config.get("captionSelectors", []) for tag in soup.select(selector)}
    header_rows = {id(tag) for selector in config.get("tableHeaderSelectors", []) for tag in soup.select(selector)}
    element_indexes = {id(tag): index for index, tag in enumerate(soup.find_all(True), 1)}
    positions = {id(node): index for index, node in enumerate(soup.descendants)}

    blocks = []
    for region in regions:
        if region is title:
            continue
        if region.name in BLOCK_TYPES:
            blocks.append((BLOCK_TYPES[region.name], region, None, list(region.children)))
        else:
            blocks.extend(article_blocks(region, hidden | {id(title)}, captions))
    blocks.append(("heading", title, None, list(title.children)))
    blocks.sort(key=lambda block: positions[id(block[3][0] if block[2] else block[1])])
    records, headings = [], []
    for kind, node, child_range, nodes in blocks:
        suppressed = title_hidden if node is title else hidden
        text = plain_text(nodes, suppressed)
        extra = {}
        if kind == "list":
            extra["list"] = list_structure(node, suppressed)
        if kind == "table":
            extra["table"] = table_structure(node, suppressed, header_rows)
        links = list(visible_links(nodes, suppressed))
        if not text and not links and kind not in {"list", "table"}:
            continue

        if kind == "heading":
            level = int(node.name[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, text))
            extra["headingLevel"] = level

        location = {
            "selector": dom_selector(node),
            "elementIndex": element_indexes[id(node)],
            "tag": node.name,
        }
        if child_range:
            location["childNodeRange"] = list(child_range)
        identity = json.dumps([source_id, source_hash, kind, location], sort_keys=True)
        record = {
            "recordId": f"{source_id}-{sha256(identity.encode()).hexdigest()[:24]}",
            "sourceId": source_id,
            "type": kind,
            "headingPath": [heading for _, heading in headings],
            "text": text,
            "order": len(records) + 1,
            "location": location,
            "extractionMethod": "html_css_dom",
            "flags": [],
            "reviewStatus": "unreviewed",
            **extra,
        }
        if links:
            record["links"] = links
        records.append(record)

    title_path = dom_selector(title)
    if not any(record["type"] == "heading" and record["location"]["selector"] == title_path for record in records):
        raise ExtractionError("The selected title contains no text")
    if not any(record["text"] and record["location"]["selector"] != title_path for record in records):
        raise ExtractionError("Article body contains no text blocks")
    return soup, records


def validate_records(soup, records, source):
    """Check traceability, ordering and serialization prior to publishing."""
    elements = soup.find_all(True)
    ids = set()
    locations = set()
    last_position = -1
    positions = {id(node): index for index, node in enumerate(soup.descendants)}
    counts = Counter()
    for order, record in enumerate(records, 1):
        location = record["location"]
        tag = unique_match(soup, location["selector"], "Record location")
        children = location.get("childNodeRange")
        position = positions[id(tag)]
        if children:
            position = positions[id(list(tag.children)[children[0] - 1])]
        marker = (location["selector"], tuple(children or []))
        if (
            not 1 <= location["elementIndex"] <= len(elements)
            or tag is not elements[location["elementIndex"] - 1]
            or tag.name != location["tag"]
            or marker in locations
            or position <= last_position
            or record["sourceId"] != source["sourceId"]
            or record["order"] != order
            or record["recordId"] in ids
            or "\ufffd" in record["text"]
        ):
            raise ExtractionError(f"Invalid or duplicated record at order {order}")
        for link in record.get("links", []):
            anchor = unique_match(soup, link["selector"], "Link location")
            if anchor.name != "a" or anchor.get("href") != link["href"]:
                raise ExtractionError(f"Invalid link provenance at order {order}")
        counts[record["type"]] += 1
        ids.add(record["recordId"])
        locations.add(marker)
        last_position = position
    title = next((r["text"] for r in records if r["type"] == "heading"), None)
    if title != source["title"]:
        raise ExtractionError("First heading differs from the registered article title")
    return {kind: counts[kind] for kind in dict.fromkeys(BLOCK_TYPES.values())}


def readable_markdown(records):
    """Render a local reading copy, with JSONL as the structured representation."""
    def render_list(data, depth=0):
        start = int(data["start"]) if (data["start"] or "").lstrip("-").isdigit() else 1
        for number, item in enumerate(data["items"], start):
            prefix = f"{number}." if data["ordered"] else "-"
            indent = "    " * depth
            yield f"{indent}{prefix} {item['text'].replace(chr(10), chr(10) + indent + '    ')}"
            for child in item["lists"]:
                yield from render_list(child, depth + 1)

    def render_table(data):
        lines = ["<table>"]
        if data["caption"]:
            lines.append(f"<caption>{escape(data['caption'])}</caption>")
        for row in data["rows"]:
            cells = []
            for cell in row["cells"]:
                tag = "th" if row["isHeader"] or cell["type"] == "header" else "td"
                spans = f' rowspan="{escape(cell["rowSpan"])}" colspan="{escape(cell["colSpan"])}"'
                cells.append(f"<{tag}{spans}>{escape(cell['text']).replace(chr(10), '<br>')}</{tag}>")
            lines.append(f"<tr>{''.join(cells)}</tr>")
        return "\n".join([*lines, "</table>"])

    blocks = []
    for record in records:
        text = record["text"]
        if record["type"] == "heading":
            text = "#" * record["headingLevel"] + " " + text
        elif record["type"] == "caption":
            text = f"*{text}*"
        elif record["type"] == "quote":
            text = "\n".join(f"> {line}" for line in text.splitlines())
        elif record["type"] == "list":
            text = "\n".join(render_list(record["list"]))
        elif record["type"] == "table":
            text = render_table(record["table"])
        blocks.append(text)
    return "\n\n".join(blocks) + "\n"
