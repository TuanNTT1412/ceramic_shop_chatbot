"""Read business data from its owning services without exposing credentials in errors."""

import json
import os
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

SERVICE_URLS = ("CATALOG_SERVICE_URL", "ORDER_SERVICE_URL", "POLICY_SERVICE_URL")
CATALOG_KEYS = ("categories", "products", "variants", "types", "values",
                "product_assignments", "variant_assignments")


class BusinessDataError(RuntimeError):
    """A service could not confirm its data."""


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def service_url(name):
    raw = os.environ.get(name, "").strip()
    try:
        parsed = urlsplit(raw)
        if (parsed.scheme not in {"http", "https"} or not parsed.hostname or
                parsed.username is not None or parsed.password is not None or
                parsed.path not in {"", "/"} or parsed.query or parsed.fragment):
            raise ValueError
        _ = parsed.port
    except ValueError:
        raise BusinessDataError(f"Check {name}") from None
    return raw.rstrip("/")


def internal_key():
    key = os.environ.get("INTERNAL_SERVICE_KEY", "").strip()
    if not key or "\r" in key or "\n" in key:
        raise BusinessDataError("Check INTERNAL_SERVICE_KEY")
    return key


def request(service, path, body=None):
    headers = {"Accept": "application/json", "X-Internal-Service-Key": internal_key()}
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body).encode()
    req = Request(service_url(service) + path, data=data, headers=headers)
    try:
        with build_opener(NoRedirect()).open(req, timeout=8) as response:
            payload = json.load(response)
    except HTTPError as exc:
        exc.close()
        raise BusinessDataError(f"{service} read failed (HTTP {exc.code})") from None
    except (URLError, OSError, ValueError, HTTPException):
        raise BusinessDataError(f"{service} read failed") from None
    if not isinstance(payload, dict) or payload.get("success") is not True or "data" not in payload:
        raise BusinessDataError(f"{service} returned an invalid envelope")
    return payload["data"]


def catalog_snapshot():
    data = request("CATALOG_SERVICE_URL", "/internal/chat/catalog-snapshot")
    if not isinstance(data, dict) or any(not isinstance(data.get(key), list) for key in CATALOG_KEYS):
        raise BusinessDataError("Catalog returned an invalid snapshot")
    return data


def projection_version(value):
    if (not isinstance(value, str) or not 1 <= len(value) <= 19 or
            not value.isascii() or not value.isdecimal() or int(value) > 2**63 - 1):
        raise BusinessDataError("Service returned an invalid projection version")
    return int(value)


def catalog_projection_snapshot(kind, ident):
    path = "/internal/chat/catalog-snapshot/" + quote(kind, safe="") + "/" + quote(ident, safe="")
    data = request("CATALOG_SERVICE_URL", path)
    root = {"product": "products", "category": "categories", "attribute-value": "values"}[kind]
    if (not isinstance(data, dict) or data.get("kind") != kind or data.get("id") != ident or
            type(data.get("deleted")) is not bool):
        raise BusinessDataError("Catalog returned a different or invalid projection aggregate")
    catalog = data.get("catalog")
    if not isinstance(catalog, dict) or any(not isinstance(catalog.get(key), list) for key in CATALOG_KEYS):
        raise BusinessDataError("Catalog returned an invalid projection snapshot")
    version = projection_version(data.get("version"))
    roots = catalog[root]
    if data["deleted"]:
        if version < 1 or any(catalog[key] for key in CATALOG_KEYS):
            raise BusinessDataError("Catalog returned an invalid deletion snapshot")
    elif len(roots) != 1 or not isinstance(roots[0], dict) or roots[0].get("id") != ident:
        raise BusinessDataError("Catalog did not confirm the projection aggregate or its deletion")
    return catalog, version


def lookup_variants(variant_ids):
    ids = list(dict.fromkeys(variant_ids))
    result = {}
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        rows = request("CATALOG_SERVICE_URL", "/internal/variants/lookup", {"variantIds": batch})
        if not isinstance(rows, list):
            raise BusinessDataError("Catalog returned an invalid variant list")
        for row in rows:
            if (not isinstance(row, dict) or row.get("id") not in batch or row["id"] in result or
                    not isinstance(row.get("productId"), str) or type(row.get("price")) is not int or
                    not isinstance(row.get("product"), dict) or type(row["product"].get("isActive")) is not bool):
                raise BusinessDataError("Catalog returned an invalid variant")
            result[row["id"]] = row
    return result


def inventory(variant_ids):
    ids = list(dict.fromkeys(variant_ids))
    result = {}
    for offset in range(0, len(ids), 100):
        batch = ids[offset:offset + 100]
        rows = request("ORDER_SERVICE_URL", "/internal/inventory/lookup", {"variantIds": batch})
        if not isinstance(rows, list):
            raise BusinessDataError("Order returned an invalid inventory list")
        for row in rows:
            if (not isinstance(row, dict) or row.get("variantId") not in batch or row["variantId"] in result or
                    type(row.get("quantity")) is not int or row["quantity"] < 0):
                raise BusinessDataError("Order returned an invalid inventory row")
            result[row["variantId"]] = row["quantity"]
    return result


def confirmed_inventory(variant_ids):
    variant_ids = tuple(variant_ids)
    quantities = inventory(variant_ids)
    if set(variant_ids) != quantities.keys():
        raise BusinessDataError("Order could not verify stock for all requested variants")
    return quantities


def catalog_offers(catalog, min_price, max_price):
    categories = {row["id"]: row["name"] for row in catalog["categories"]}
    products = {row["id"]: row for row in catalog["products"] if row["isActive"]}
    for variant in catalog["variants"]:
        product = products.get(variant["productId"])
        if not product or not min_price <= variant["price"] <= max_price:
            continue
        yield {
            "productId": product["id"], "variantId": variant["id"],
            "productName": product["name"], "variantName": variant["variantName"],
            "description": product["description"], "categoryId": product["categoryId"],
            "category": categories[product["categoryId"]], "price": variant["price"],
            "imageUrl": variant["imageUrl"], "widthCm": product["widthCm"],
            "heightCm": product["heightCm"], "depthCm": product["depthCm"],
        }


def validate_publication(row):
    if not isinstance(row, dict) or any(
            not isinstance(row.get(key), str) or not row[key].strip()
            for key in ("policyId", "code", "title", "content", "publishedAt")):
        raise BusinessDataError("Policy returned an invalid publication")
    return row


def published_policies():
    rows = request("POLICY_SERVICE_URL", "/internal/chat/policies")
    if not isinstance(rows, list):
        raise BusinessDataError("Policy returned an invalid publication list")
    return [validate_publication(row) for row in rows]


def policy_snapshot(policy_id):
    data = request("POLICY_SERVICE_URL", "/internal/chat/policies/" + quote(policy_id, safe=""))
    if not isinstance(data, dict) or "publication" not in data:
        raise BusinessDataError("Policy returned an invalid projection snapshot")
    row = data["publication"]
    if row is not None and validate_publication(row)["policyId"] != policy_id:
        raise BusinessDataError("Policy returned a different aggregate")
    return ([] if row is None else [row], projection_version(data.get("version")))
