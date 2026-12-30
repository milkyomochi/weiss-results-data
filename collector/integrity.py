"""Result identity, reviewed migrations, and evidence checks before deployment."""
import json
import re
import unicodedata
from pathlib import Path

from discover import post_url

APPROVED = json.loads(Path(__file__).with_name("result_aliases.json").read_text(encoding="utf-8"))
STRENGTH = {"search": 0, "repost": 1, "primary": 2}


def norm(value):
    return " ".join(unicodedata.normalize("NFKC", value or "").split())


def entrant(row):
    # Only strip actual team roles. [1st] and [2nd] are distinct decks.
    player = norm(row.get("player"))
    prefix = re.match(r"^\[(先鋒|中堅|大将)\]\s*", player)
    if prefix:
        return player[prefix.end():], prefix[1]
    return player, row.get("role")


def origin(row):
    url = row.get("originalUrl") or row.get("sourceUrl", "")
    post = post_url(url)
    return post.lower() if post else url.rstrip("/")


def same_entry(a, b):
    if not origin(a) or origin(a) != origin(b) or a["placement"] != b["placement"]:
        return False
    if origin(a).startswith("https://ws-tcg.com/"):
        return norm(a["event"]) == norm(b["event"]) and entrant(a) == entrant(b)
    left, right = entrant(a), entrant(b)
    return (left[1] == right[1] and (not left[0] or not right[0] or left[0] == right[0])
            and all(not a.get(k) or not b.get(k) or a[k] == b[k] for k in ("team", "entryKey")))


def combine_evidence(primary, secondary):
    """Retain both sources and their distinct publication dates. Never mutate inputs."""
    images = {i["url"]: i for i in primary.get("images", [])}
    links = {s["url"]: s for s in primary.get("relatedSources", [])}
    for image in secondary.get("images", []):
        images.setdefault(image["url"], image)
    for link in secondary.get("relatedSources", []):
        links.setdefault(link["url"], link)
    links.setdefault(secondary["sourceUrl"], dict(url=secondary["sourceUrl"],
                     name=secondary["sourceName"], publishedAt=secondary.get("publishedAt")))
    links.pop(primary["sourceUrl"], None)
    return {**primary, "images": list(images.values()), "relatedSources": list(links.values())}


def consolidate(rows, approved=APPROVED):
    """Apply only reviewed one-hop pairs. A conflicting player or source stops the run."""
    out = {r["id"]: r for r in rows}
    if len(out) != len(rows) or set(approved).intersection(approved.values()):
        raise ValueError("Duplicate ID or chained alias")
    for old, target in approved.items():
        if old not in out:
            continue
        other = out.pop(old)
        keep = out.get(target)
        if not keep or keep["evidence"] != "primary" or not same_entry(other, keep):
            raise ValueError(f"Conflicting reviewed pair: {old} -> {target}")
        merged = combine_evidence(keep, other)
        for k in ("eventDate", "player", "title", "deck", "role", "area", "format", "organizer"):
            if not merged.get(k) and other.get(k):
                merged[k] = other[k]
        merged["collectedAt"] = min(keep["collectedAt"], other["collectedAt"])
        out[target] = merged
    return list(out.values())


def check_ids(data):
    ids = {r["id"] for r in data["results"]}
    if not ids or len(ids) != len(data["results"]):
        raise ValueError("Empty dataset or duplicate ID")
    aliases = data.get("idAliases", {})
    for key, target in aliases.items():
        if key in ids or target not in ids or APPROVED.get(key) != target:
            raise ValueError(f"Invalid result alias: {key}")


def source_links(row):
    links = {s["url"] for s in row.get("relatedSources", [])}
    links.update(row[k] for k in ("sourceUrl", "originalUrl", "contextSourceUrl", "deckUrl") if row.get(k))
    links.update(i["sourceUrl"] for i in row.get("images", []))
    return links


def ensure_existing_ids(before, after, rejected):
    check_ids(before)
    check_ids(after)
    aliases = after.get("idAliases", {})
    if not before.get("idAliases", {}).items() <= aliases.items():
        raise RuntimeError("Lost a published alias")
    current = {r["id"]: r for r in after["results"]}
    for old in before["results"]:
        key = old["id"]
        if key in rejected:
            continue
        new = current.get(aliases.get(key, key))
        if not new:
            raise RuntimeError(f"Unexpected removal of result {key}")
        if key in aliases and not same_entry(old, new):
            raise RuntimeError(f"Alias changes identity of {key}")
        if not source_links(old) <= source_links(new):
            raise RuntimeError(f"Lost source for {key}")
        if not {i["url"] for i in old.get("images", [])} <= {i["url"] for i in new.get("images", [])}:
            raise RuntimeError(f"Lost image for {key}")
        if STRENGTH.get(new.get("evidence"), -1) < STRENGTH.get(old.get("evidence"), -1):
            raise RuntimeError(f"Weaker evidence for {key}")
