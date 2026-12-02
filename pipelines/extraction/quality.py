"""Reverse coverage and table checks against the selected RAW DOM."""

from collections import Counter, defaultdict

from bs4 import Comment, NavigableString, Tag

from .html_extractor import HEADINGS, article_scope, dom_selector, plain_text


def significant(node):
    return isinstance(node, NavigableString) and not isinstance(node, Comment) and bool(node.strip())


def check_coverage(soup, records, config):
    """Compare the DOM's text and links with the nodes claimed by the output."""
    title, regions, excluded, hidden = article_scope(soup, config)
    title_nodes = {id(node) for node in title.descendants}
    title_hidden = {id(node) for tag in excluded if id(tag) in title_nodes
                    for node in (tag, *tag.descendants)}
    scope = {id(node) for region in regions for node in (region, *region.descendants)} | title_nodes | {id(title)}
    visible = (scope - hidden) | (title_nodes - title_hidden) | {id(title)}
    raw_nodes = {id(node): node for node in soup.descendants}
    expected = [key for key, node in raw_nodes.items() if key in visible and significant(node)]
    links_expected = {dom_selector(tag) for tag in soup.find_all("a", href=True) if id(tag) in visible}
    observed, links_observed, invalid_text, articles = [], [], [], {}
    locations = set()
    for record in records:
        location = record["location"]
        element = soup.select_one(location["selector"])
        nodes = list(element.children)
        if child_range := location.get("childNodeRange"):
            first, last = child_range
            nodes = nodes[first - 1:last]
        else:
            locations.add(id(element))
        suppressed = title_hidden if element is title else hidden
        observed.extend(id(child) for node in nodes
                        for child in ((node, *node.descendants) if isinstance(node, Tag) else (node,))
                        if id(child) not in suppressed and significant(child))
        links_observed.extend(link["selector"] for link in record.get("links", []))
        if record["text"] != plain_text(nodes, suppressed):
            invalid_text.append(record["order"])
        articles[record["order"]] = element

    def node_location(key):
        node = raw_nodes[key]
        return {"selector": dom_selector(node.parent),
                "childNode": next(index for index, child in enumerate(node.parent.children, 1) if node is child)}

    observed_counts = Counter(observed)
    links_counts = Counter(links_observed)
    expected_set = set(expected)
    missing = [node_location(key) for key in expected if not observed_counts[key]]
    duplicates = [node_location(key) for key, count in observed_counts.items() if count > 1]
    unexpected = [node_location(key) for key in observed_counts if key not in expected_set]
    missing_links = sorted(links_expected - links_counts.keys())
    unexpected_links = sorted(links_counts.keys() - links_expected)
    duplicate_links = sorted(key for key, count in links_counts.items() if count > 1)

    structural_tags = HEADINGS | {"figcaption", "table", "ul", "ol", "blockquote"}
    caption_ids = {id(tag) for selector in config.get("captionSelectors", []) for tag in soup.select(selector)}
    missing_blocks = []
    for key, tag in raw_nodes.items():
        if key not in visible or key in locations or not isinstance(tag, Tag):
            continue
        if tag.name not in structural_tags and key not in caption_ids:
            continue
        if tag.name in {"ul", "ol"} and tag.find_parent(["ul", "ol"]):
            continue
        if any(id(child) in expected_set for child in tag.descendants):
            missing_blocks.append(dom_selector(tag))

    excluded_in_regions = Counter(tag.name for tag in excluded if id(tag) in scope)
    repeated_text = defaultdict(list)
    for record in records:
        if record["text"]:
            repeated_text[record["text"]].append(record["order"])
    repeated = [orders for orders in repeated_text.values() if len(orders) > 1]
    table_report = check_tables(records, articles, hidden, soup, config)
    list_errors = [record["order"] for record in records if record["type"] == "list"
                   and not list_matches(articles[record["order"]], record["list"], hidden)]
    in_order = observed == expected
    passed = in_order and not any((missing, unexpected, duplicates, missing_links, unexpected_links,
                                   duplicate_links, invalid_text, missing_blocks, table_report["errors"], list_errors))
    return {
        "status": "passed" if passed else "failed",
        "rawTextNodes": len(expected),
        "coveredTextNodes": len(expected_set & observed_counts.keys()),
        "rawLinks": len(links_expected),
        "inDomOrder": in_order,
        "uncoveredTextNodes": missing,
        "duplicateTextNodes": duplicates,
        "unexpectedTextNodes": unexpected,
        "uncoveredStructuralElements": missing_blocks,
        "uncoveredLinks": missing_links,
        "unexpectedLinks": unexpected_links,
        "duplicateLinks": duplicate_links,
        "recordTextMismatches": invalid_text,
        "listStructureMismatches": list_errors,
        "repeatedTextAtDistinctLocations": repeated,
        "excludedInterface": {
            "configuredSelectorMatchesAcrossPage": {
                selector: len(soup.select(selector)) for selector in config.get("excludeSelectors", [])
            },
            "matchedTagsInArticleRegions": dict(sorted(excluded_in_regions.items())),
            "omittedTextNodesInArticleRegions": sum(
                significant(node) for key, node in raw_nodes.items() if key in scope and key not in visible
            ),
        },
        "tables": table_report,
    }


def list_matches(element, data, hidden):
    """Check nested list structure as stored, independently of the flattened record text."""
    items = [tag for tag in element.children if isinstance(tag, Tag) and tag.name == "li" and id(tag) not in hidden]
    if len(items) != len(data["items"]) or data["ordered"] != (element.name == "ol") or data["start"] != element.get("start"):
        return False
    for tag, item in zip(items, data["items"]):
        nested = [child for child in tag.select("ul, ol")
                  if id(child) not in hidden and child.find_parent(["ul", "ol"]) is element]
        if item["text"] != plain_text(tag.children, hidden, {"ul", "ol"}) or len(nested) != len(item["lists"]):
            return False
        if not all(list_matches(child, part, hidden) for child, part in zip(nested, item["lists"])):
            return False
    return True


def check_tables(records, elements, hidden, soup, config):
    """Compare rows, columns, spans and captions in JSONL against RAW table cells."""
    configured_headers = {id(tag) for selector in config.get("tableHeaderSelectors", [])
                          for tag in soup.select(selector)}
    details, errors = [], []
    for record in records:
        if record["type"] != "table":
            continue
        table = elements[record["order"]]
        expected_rows = [row for row in table.select("tr") if row.find_parent("table") is table and id(row) not in hidden]
        actual_rows = record["table"]["rows"]
        order = record["order"]
        if len(expected_rows) != len(actual_rows):
            errors.append({"order": order, "reason": "row_count"})
        caption = table.find("caption", recursive=False)
        raw_caption = plain_text(caption.children, hidden) if caption and id(caption) not in hidden else None
        if raw_caption != record["table"]["caption"]:
            errors.append({"order": order, "reason": "caption"})
        for index, (raw_row, row) in enumerate(zip(expected_rows, actual_rows), 1):
            cells = [cell for cell in raw_row.children
                     if isinstance(cell, Tag) and cell.name in {"td", "th"} and id(cell) not in hidden]
            expected = [(plain_text(cell.children, hidden), cell.get("rowspan", "1"), cell.get("colspan", "1"),
                         "header" if cell.name == "th" else "data") for cell in cells]
            actual = [(cell["text"], cell["rowSpan"], cell["colSpan"], cell["type"]) for cell in row["cells"]]
            section = raw_row.parent.name if raw_row.parent.name in {"thead", "tbody", "tfoot"} else None
            header = id(raw_row) in configured_headers or section == "thead" or (
                bool(cells) and not any(cell.name == "td" for cell in cells)
            )
            if expected != actual or section != row["section"] or header != row["isHeader"]:
                errors.append({"order": order, "row": index, "reason": "cell_content_span_or_row_structure"})
        details.append({
            "order": order,
            "selector": record["location"]["selector"],
            "rowCount": len(actual_rows),
            "headerRows": sum(row["isHeader"] for row in actual_rows),
            "dataRows": sum(not row["isHeader"] for row in actual_rows),
            "cells": sum(len(row["cells"]) for row in actual_rows),
            "mergedCells": sum(cell["rowSpan"] != "1" or cell["colSpan"] != "1"
                               for row in actual_rows for cell in row["cells"]),
        })
    return {"status": "failed" if errors else "passed", "details": details, "errors": errors}


def check_article_tables(source_id, records):
    """Check the known tables and guidance selected during RAW inspection."""
    tables = [record["table"]["rows"] for record in records if record["type"] == "table"]

    def matrix(rows):
        return [[cell["text"] for cell in row["cells"]] for row in rows]

    if source_id == "TV01":
        comparison = matrix(tables[0]) if len(tables) == 1 else []
        checks = {
            "fourColumnsAndThreeStyles": len(comparison) == 4 and all(len(row) == 4 for row in comparison),
            "columnTitles": bool(comparison) and comparison[0] == [
                "Phong Cách", "Chất Liệu & Màu Men", "Kiểu Dáng Ưu Tiên", "Vị Trí Đặt Gợi Ý",
            ],
            "styleRowLabels": [row[0] for row in comparison[1:] if row] == ["Hiện đại", "Cổ điển", "Indochine"],
        }
    elif source_id == "PT02":
        comparison = matrix(tables[0]) if len(tables) == 1 else []
        checks = {
            "fiveColumnsAndFiveElements": len(comparison) == 6 and all(len(row) == 5 for row in comparison),
            "columnTitles": bool(comparison) and comparison[0] == [
                "Ngũ Hành", "Màu sắc", "Vật liệu", "Hình tượng", "Hình khối",
            ],
            "elementRowLabels": [row[0] for row in comparison[1:] if row] == ["Kim", "Thủy", "Mộc", "Hỏa", "Thổ"],
        }
    elif source_id == "PT03":
        cycle, groups, colours = [matrix(table) for table in tables] if len(tables) == 3 else ([], [], [])
        cycle_rows = cycle[1:]
        complete_cycle = (
            len(cycle_rows) == 60 and all(len(row) == 6 and all(row) for row in cycle_rows)
            and [row[0] for row in cycle_rows] == [str(index) for index in range(1, 61)]
            and len({row[1] for row in cycle_rows}) == 60
        )
        years = [year.strip() for row in cycle_rows if len(row) == 6 for year in row[3].split(",")]
        groups_count = [len(row[1].splitlines()) for row in groups[1:] if len(row) == 3]
        elements = ["Kim", "Mộc", "Thủy", "Hỏa", "Thổ"]
        article = "\n".join(record["text"] for record in records if record["type"] != "table")
        checks = {
            "threeTables": len(tables) == 3,
            "cycleColumns": bool(cycle) and cycle[0] == ["STT", "Can chi", "Con giáp", "Năm sinh", "Nạp âm", "Hành"],
            "sixtyCanChiRows": complete_cycle,
            "birthYears1924To2043": sorted(years) == [str(year) for year in range(1924, 2044)],
            "thirtyAdjacentNapAmPairs": complete_cycle and len({row[4] for row in cycle_rows}) == 30
            and all(cycle_rows[i][4:] == cycle_rows[i + 1][4:] for i in range(0, 60, 2)),
            "fiveGroupsOfSixNapAm": groups_count == [6] * 5
            and [row[0] for row in groups[1:] if row] == elements,
            "colourTableFiveElements": len(colours) == 6 and all(len(row) == 5 for row in colours)
            and [row[0] for row in colours[1:] if row] == elements,
            "calculationAndLunarYearText": all(
                phrase in article for phrase in (
                    "Lấy năm âm lịch trừ 4, chia cho 60",
                    "Chia đôi số dư, bỏ phần lẻ",
                    "Người sinh trước mùng 1 Tết thì lấy năm âm lịch trước đó",
                    "Bước 3 — suy ra mệnh",
                )
            ),
        }
    else:
        return {}
    return checks
