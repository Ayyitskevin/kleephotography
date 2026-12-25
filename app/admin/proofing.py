"""Studio progress follows one reviewer per gallery, not the union of favorites."""

from .. import db


def _progress_cte(*, single_gallery: bool) -> str:
    scope = "AND gallery_id=?" if single_gallery else ""
    return f"""
        WITH targets AS (
            SELECT gallery_id, id AS section_id, proof_target
            FROM sections WHERE proof_target > 0 {scope}
        ), picks AS (
            SELECT t.gallery_id, t.section_id, f.visitor_id,
                   MIN(COUNT(*), t.proof_target) AS picked
            FROM targets t
            JOIN assets a ON a.section_id=t.section_id AND a.gallery_id=t.gallery_id
            JOIN favorites f ON f.asset_id=a.id
            JOIN visitors v ON v.id=f.visitor_id AND v.gallery_id=t.gallery_id
            GROUP BY t.gallery_id, t.section_id, f.visitor_id
        ), reviewers AS (
            SELECT gallery_id, visitor_id,
                   ROW_NUMBER() OVER (
                       PARTITION BY gallery_id ORDER BY SUM(picked) DESC, visitor_id
                   ) AS place
            FROM picks GROUP BY gallery_id, visitor_id
        ), progress AS (
            SELECT t.gallery_id, t.section_id, t.proof_target, COALESCE(p.picked, 0) AS picked
            FROM targets t
            LEFT JOIN reviewers r ON r.gallery_id=t.gallery_id AND r.place=1
            LEFT JOIN picks p ON p.section_id=t.section_id AND p.visitor_id=r.visitor_id
        )
    """


GALLERY_PROGRESS = (
    _progress_cte(single_gallery=False)
    + """
    , proofing AS (
        SELECT gallery_id, COUNT(*) AS chapters, SUM(picked < proof_target) AS pending,
               SUM(proof_target - picked) AS remaining
        FROM progress GROUP BY gallery_id
    )
"""
)


def section_picks(gallery_id: int) -> dict[int, int]:
    rows = db.all_(
        _progress_cte(single_gallery=True) + "SELECT section_id, picked FROM progress",
        (gallery_id,),
    )
    return {row["section_id"]: row["picked"] for row in rows}
