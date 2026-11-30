"""Shared review normalization and explicit enrichment coverage checks."""

from datetime import datetime


def _timestamp(value):
    result = value if isinstance(value, datetime) else datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None:
        raise ValueError("Review timestamps and cutoff must include a timezone")
    return result


def normalize_reviews(reviews, cutoff):
    """Keep unique submitted reviews at/before cutoff, including dismissed reviews.

    Accept REST records or this function's normalized records. State and body are
    observed API values, not reconstructed historical values.
    """
    if not isinstance(reviews, list):
        raise ValueError("GitHub returned an unexpected reviews response")
    limit = _timestamp(cutoff)
    unique = {}
    for review in reviews:
        state = review.get("state", "").upper()
        submitted = review.get("submitted_at")
        if state == "PENDING" or not submitted:
            continue
        if _timestamp(submitted) > limit:
            continue
        review_id = review.get("review_id", review.get("id"))
        if not isinstance(review_id, int) or isinstance(review_id, bool):
            raise ValueError("Submitted review is missing its numeric review ID")
        if state not in {"APPROVED", "CHANGES_REQUESTED", "COMMENTED", "DISMISSED"}:
            raise ValueError(f"Unexpected submitted review state: {state}")
        user = review.get("user") or {}
        if not isinstance(user.get("id"), int) or isinstance(user.get("id"), bool):
            raise ValueError(f"Review {review_id} has no identifiable GitHub reviewer. "
                             "Review collection cannot be marked complete; check the deleted or unavailable account.")
        unique[review_id] = {
            "review_id": review_id, "state": state, "body": review.get("body") or "",
            "submitted_at": submitted, "commit_id": review.get("commit_id"),
            "author_association": review.get("author_association"),
            "html_url": review.get("html_url"),
            "user": {"id": user.get("id"), "username": user.get("username") or user.get("login"),
                     "type": user.get("type")},
        }
    return sorted(unique.values(), key=lambda review: (_timestamp(review["submitted_at"]), review["review_id"]))


def require_review_coverage(enrichment):
    """Reject legacy/partial sidecars rather than treating missing reviews as zero."""
    metadata = enrichment.get("metadata") or {}
    version = enrichment.get("schema_version", metadata.get("schema_version", 0))
    collected = enrichment.get("reviews_collected", metadata.get("reviews_collected"))
    prs = enrichment.get("prs")
    if (not isinstance(version, int) or isinstance(version, bool) or version < 3
            or collected is not True or not isinstance(prs, list)
            or any(not isinstance(pr, dict) or not isinstance(pr.get("reviews"), list) for pr in prs)):
        raise ValueError("Review coverage is missing or incomplete. Re-run PR enrichment (schema version 3), "
                         "then rebuild the graph and regenerate contribution scores.")
