"""Import or verify the live PostgreSQL catalog projection."""

import argparse
import json
import os
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

from neo4j.exceptions import Neo4jError, DriverError
import psycopg

from pipelines.database_config import load_database_env
from .catalog import postgres, read_catalog
from .neo4j_io import ensure_constraint, import_catalog, neo4j_session, verify_domain, verify_projection
from .projection import load_domain, project, require
from .queries import candidates, evidence, search_customer


PROJECT = Path(__file__).resolve().parents[2]
DOMAIN_VERSION = "kg-v1-3316b40e76112304ccd0"

EXAMPLES = {
    "ceramic_type": ((), (("CERAMIC_TYPE", "STONEWARE"),)),
    "glaze": ((), (("GLAZE", "MEN_NGOC"),)),
    "color_style_space": ((("STYLE", "CLASSIC"), ("SPACE", "LIVING_ROOM")), (("COLOR", "GREEN"),)),
    "same_variant": ((("USAGE", "FLOWER_ARRANGEMENT"),),
                     (("GLAZE", "MEN_NGOC"), ("COLOR", "GREEN"), ("MATERIAL", "STONEWARE_CLAY"))),
    "must_not_mix_variants": ((("USAGE", "FLOWER_ARRANGEMENT"),), (("GLAZE", "MEN_NGOC"), ("COLOR", "WHITE"))),
    "unmapped_value": ((), (("GLAZE", "MEN_LAM"),)),
}


def query_checks(session, conn, catalog, graph, version):
    types = {row["id"]: row["code"] for row in catalog["types"]}
    values = {row["id"]: (types[row["attributeTypeId"]], row["code"]) for row in catalog["values"]}
    indexed = {}
    for assignments in (catalog["product_assignments"], catalog["variant_assignments"]):
        for record in assignments:
            indexed.setdefault(record["ownerId"], set()).add(values[record["attributeValueId"]])
    rows = {}
    for key, (p_filters, v_filters) in EXAMPLES.items():
        matches = session.execute_read(candidates, product_filters=p_filters, variant_filters=v_filters)
        expected = {(v["productId"], v["id"]) for v in catalog["variants"]
                    if set(p_filters).issubset(indexed.get(v["productId"], ()))
                    and set(v_filters).issubset(indexed.get(v["id"], ()))}
        require({(m["productId"], m["variantId"]) for m in matches} == expected and len(matches) == len(expected),
                "Cypher results differ from catalog: " + key)
        rows[key] = {"variants": len(matches), "examples": matches[:3]}
    matches = session.execute_read(candidates, variant_filters=(("CERAMIC_TYPE", "STONEWARE"),))
    proof = session.execute_read(evidence, matches[0], "CERAMIC_TYPE", "STONEWARE", version, limit=3) if matches else []
    legacy = {p["id"] for p in catalog["products"]} - {a["ownerId"] for a in catalog["product_assignments"]}
    customer = search_customer(session, conn, limit=max(1, len(catalog["variants"])))
    hidden = {p["id"] for p in catalog["products"] if not p["isActive"]}
    require(all(r["stockQuantity"] > 0 and r["productId"] not in hidden for r in customer),
            "Customer results include hidden or out-of-stock rows")
    pairs = session.execute_read(candidates)
    require({(r["productId"], r["variantId"]) for r in pairs} ==
            {(v["productId"], v["id"]) for v in catalog["variants"]}, "Missing Product/Variant pairs")
    attributed_variants = {a["ownerId"] for a in catalog["variant_assignments"]}
    attributed_products = {a["ownerId"] for a in catalog["product_assignments"]}
    outbox = conn.execute("""
        SELECT status, count(*) AS count FROM public."OutboxEvent" GROUP BY status ORDER BY status
    """).fetchall()
    return {
        "counts": graph.counts(),
        "assignments": {"PRODUCT": len(catalog["product_assignments"]), "VARIANT": len(catalog["variant_assignments"])},
        "mappings": sum(r["domainEntityId"] is not None for r in catalog["values"]),
        "unmappedValues": sum(r["domainEntityId"] is None for r in catalog["values"]),
        "productsWithoutProductAssignments": len(legacy),
        "productsWithoutAnyAssignments": len(legacy - {
            v["productId"] for v in catalog["variants"]
            if v["id"] in attributed_variants
        }),
        "inactiveProducts": len(hidden),
        "activeProductsWithProductAssignments": len(attributed_products - hidden),
        "outboxStatusReadOnly": {row["status"]: row["count"] for row in outbox},
        "internal": rows,
        "evidence": [{k: v for k, v in row.items() if k != "statement"} for row in proof],
        "customer": {
            "internalCandidatePairs": len(pairs), "availablePairs": len(customer),
            "availableProducts": len({r["productId"] for r in customer}),
            "glazeMenNgocAvailablePairs": len(search_customer(
                session, conn, variant_filters=(("GLAZE", "MEN_NGOC"),))),
        },
    }


def write_report(output, report):
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=output.parent, delete=False) as file:
        temporary = Path(file.name)
    try:
        temporary.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temporary.replace(output)
    finally:
        temporary.unlink(missing_ok=True)


def main():
    load_database_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("import", "verify"))
    parser.add_argument("--domain-version", default=os.environ.get("CPKG_DOMAIN_VERSION", DOMAIN_VERSION))
    parser.add_argument("--no-auth", action="store_true")
    parser.add_argument("--verify-repeat", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    if args.command == "verify" and args.verify_repeat:
        parser.error("--verify-repeat requires import")
    domain = load_domain(PROJECT / "data/releases", args.domain_version)
    with postgres() as conn, neo4j_session(args.no_auth) as session:
        catalog = read_catalog(conn)
        graph = project(catalog, domain)
        report = {
            "status": "passed", "domainVersion": domain.version, "namespace": graph.namespace,
            "domainBefore": session.execute_read(verify_domain, domain),
        }
        if args.command == "import":
            ensure_constraint(session)
            report["import"] = session.execute_write(import_catalog, graph, domain)
            if args.verify_repeat:
                repeat = session.execute_write(import_catalog, graph, domain)
                require(not any(repeat["changes"].values()) and
                        repeat["productSha256"] == report["import"]["productSha256"], "Repeat import changed graph")
                report["repeat"] = repeat
        report["productSha256"] = session.execute_read(verify_projection, graph)
        report["domainAfter"] = session.execute_read(verify_domain, domain)
        require(report["domainBefore"] == report["domainAfter"], "Domain KG changed")
        report.update(query_checks(session, conn, catalog, graph, domain.version))
    if args.output:
        write_report(args.output, report)
    print(json.dumps(report, ensure_ascii=True))


if __name__ == "__main__":
    try:
        main()
    except (psycopg.Error, Neo4jError, DriverError) as exc:
        raise SystemExit(f"Database operation failed ({type(exc).__name__}). Check configuration and connectivity.") from None
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        raise SystemExit(1) from None
