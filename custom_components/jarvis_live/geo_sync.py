"""Read-only Google People sync primitives. No OAuth scope escalation or scheduler."""
from datetime import datetime, timezone
import re
import unicodedata

PEOPLE_URL = "https://people.googleapis.com/v1/people/me/connections"
CONTACT_SCOPE = "https://www.googleapis.com/auth/contacts.readonly"
FIELDS = "metadata,names,addresses,phoneNumbers,emailAddresses,birthdays,organizations,photos"
PROFILE_SCHEMA = 2
MAX_PAGES = 100

class GeoSyncError(Exception):
    pass

def normalize_person(person):
    rid = person.get("resourceName")
    if not isinstance(rid, str) or not re.fullmatch(r"people/[A-Za-z0-9_-]+", rid):
        raise GeoSyncError("Invalid contact resource")
    if person.get("metadata", {}).get("deleted"):
        return rid, None
    names = person.get("names") or []
    name = next((x.get("displayName") for x in names if x.get("displayName")), "")
    addresses = []
    for address in person.get("addresses") or []:
        clean = {k: str(address[k])[:500] for k in ("formattedValue","streetAddress","city","region","postalCode","country","type") if address.get(k)}
        if clean:
            addresses.append(clean)
    def values(field, keys, limit=20):
        return [{k: str(item[k])[:500] for k in keys if item.get(k)}
                for item in (person.get(field) or [])[:limit] if isinstance(item, dict)]
    birthdays = []
    for item in (person.get("birthdays") or [])[:5]:
        date = item.get("date") or {}
        if isinstance(date, dict) and all(type(date.get(k)) is int for k in ("month","day")) and 1 <= date["month"] <= 12 and 1 <= date["day"] <= 31:
            birthdays.append({"month":date["month"],"day":date["day"],"year":date.get("year",0) if type(date.get("year")) is int and 1 <= date["year"] <= 9999 else 0})
    # Only actual contact photos, never generic Google avatars. No arbitrary image host.
    photo = ""
    for item in person.get("photos") or []:
        url = item.get("url", "")
        if not item.get("default") and isinstance(url,str) and re.fullmatch(r"https://(?:lh[0-9]+\\.googleusercontent\\.com|[a-z0-9-]+\\.googleusercontent\\.com)/[^\\s]+",url) and len(url) <= 2000:
            photo = url
            break
    return rid, {"name":str(name)[:250],"addresses":addresses,
                 "phones":values("phoneNumbers",("value","type","formattedType")),
                 "emails":values("emailAddresses",("value","type","formattedType")),
                 "birthdays":birthdays,"organizations":values("organizations",("name","title","department"),5),
                 "photo":photo}

def apply_snapshot(previous, people, full=False):
    """Apply only after every page was fetched successfully."""
    rows = {} if full else dict(previous)
    for person in people:
        rid, row = normalize_person(person)
        if row is None:
            rows.pop(rid, None)
        else:
            rows[rid] = row
    return rows

def fold(text):
    return "".join(c for c in unicodedata.normalize("NFKD", str(text).casefold()) if not unicodedata.combining(c))

def search_addresses(rows, query, mode="address"):
    """Match address text, contact names, or either; never infer a missing address."""
    words = fold(query).split()
    if not words or mode not in ("address", "name", "any"):
        return []
    matches = []
    for rid, row in rows.items():
        name = row["name"]
        name_matches = mode in ("name", "any") and all(w in fold(name) for w in words)
        address_matches = [a for a in row["addresses"] if all(w in fold(" ".join(a.values())) for w in words)] if mode in ("address", "any") else []
        if name_matches or address_matches:
            matches.append({"id": rid, **row, "addresses": row["addresses"] if name_matches else address_matches})
    return matches

async def fetch_pages(get, token=None):
    """get(params) must return (HTTP status, decoded JSON), never log tokens."""
    params = {"personFields": FIELDS, "pageSize": 1000, "requestSyncToken": "true", "sources": "READ_SOURCE_TYPE_CONTACT"}
    if token:
        params["syncToken"] = token
    pages, seen = [], set()
    for _ in range(MAX_PAGES):
        status, data = await get(dict(params))
        if status == 410 and token:
            return await fetch_pages(get)
        if status != 200 or not isinstance(data, dict):
            raise GeoSyncError("Contact sync failed")
        batch = data.get("connections", [])
        if not isinstance(batch, list):
            raise GeoSyncError("Invalid contact response")
        pages.extend(batch)
        page = data.get("nextPageToken")
        if not page:
            next_token = data.get("nextSyncToken")
            if not isinstance(next_token, str) or not next_token:
                raise GeoSyncError("Missing final sync token")
            return pages, next_token, not bool(token)
        if not isinstance(page, str) or page in seen:
            raise GeoSyncError("Invalid pagination")
        seen.add(page)
        params["pageToken"] = page
    raise GeoSyncError("Page limit reached; snapshot unchanged")

async def sync_contacts(get, old=None):
    old = old or {}
    pages, token, full = await fetch_pages(get, old.get("token") if old.get("profile_schema") == PROFILE_SCHEMA else None)
    before = old.get("rows", {})
    rows = apply_snapshot(before, pages, full)
    added = len(rows.keys() - before.keys())
    deleted = len(before.keys() - rows.keys())
    changed = sum(rows[k] != before[k] for k in rows.keys() & before.keys())
    return {"profile_schema": PROFILE_SCHEMA, "rows": rows, "token": token, "last_success": datetime.now(timezone.utc).isoformat(),
            "added": added, "changed": changed, "deleted": deleted}
