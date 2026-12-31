"""Use the actual rendered, one-use submission on every deliberate send."""

import re


def gallery_form(web, gid, **values):
    page = web.get(f"/admin/galleries/{gid}")
    submission = re.search('name="submission_id" value="([^"]+)"', page.text)
    assert submission, page.status_code
    return {**values, "submission_id": submission[1], "reviewed": "yes"}
