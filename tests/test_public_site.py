"""Public marketing image metadata contracts."""

import pytest
from PIL import Image

from app.public import site

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    ("thumb_size", "web_size", "warns"),
    [
        ((80, 120), (320, 200), True),
        ((80, 120), (80, 120), False),
    ],
)
def test_public_photo_spec_omits_invalid_srcsets(
    tmp_path, monkeypatch, caplog, thumb_size, web_size, warns
):
    monkeypatch.setattr(site.config, "MEDIA_DIR", tmp_path)
    asset = {"id": 17, "gallery_id": 9, "stored": "frame.jpg"}

    for variant, size in (("thumb", thumb_size), ("web", web_size)):
        directory = tmp_path / "9" / variant
        directory.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", size, (20, 40, 60)).save(directory / "frame.jpg", "JPEG")

    spec = site._public_photo_spec(asset)

    assert spec["available"] is True
    assert spec["srcset"] is None
    assert (spec["thumb"]["width"], spec["thumb"]["height"]) == thumb_size
    assert (spec["web"]["width"], spec["web"]["height"]) == web_size
    assert ("mismatched derivative ratios" in caplog.text) is warns


def test_public_video_poster_spec_prefers_poster_then_thumb(tmp_path, monkeypatch):
    monkeypatch.setattr(site.config, "MEDIA_DIR", tmp_path)
    asset = {"id": 23, "gallery_id": 9, "stored": "reel.mp4"}
    web = tmp_path / "9" / "web"
    thumb = tmp_path / "9" / "thumb"
    web.mkdir(parents=True)
    thumb.mkdir(parents=True)
    Image.new("RGB", (320, 180), (20, 40, 60)).save(web / "reel_poster.jpg", "JPEG")
    Image.new("RGB", (80, 45), (20, 40, 60)).save(thumb / "reel.jpg", "JPEG")

    poster = site._public_video_poster_spec(asset)
    assert poster == {
        "available": True,
        "url": "/site/poster/23",
        "width": 320,
        "height": 180,
    }

    (web / "reel_poster.jpg").unlink()
    fallback = site._public_video_poster_spec(asset)
    assert fallback == {
        "available": True,
        "url": "/site/img/23?variant=thumb",
        "width": 80,
        "height": 45,
    }

    (thumb / "reel.jpg").unlink()
    assert site._public_video_poster_spec(asset) == {
        "available": False,
        "url": None,
        "width": None,
        "height": None,
    }


def test_public_specs_reject_corrupt_derivatives(tmp_path, monkeypatch):
    monkeypatch.setattr(site.config, "MEDIA_DIR", tmp_path)
    gallery = tmp_path / "9"
    web = gallery / "web"
    thumb = gallery / "thumb"
    web.mkdir(parents=True)
    thumb.mkdir(parents=True)

    photo = {"id": 31, "gallery_id": 9, "stored": "frame.jpg"}
    Image.new("RGB", (320, 180), (20, 40, 60)).save(web / "frame.jpg", "JPEG")
    Image.new("RGB", (80, 45), (20, 40, 60)).save(thumb / "frame.jpg", "JPEG")
    (web / "frame.jpg").write_bytes(b"not an image")

    photo_fallback = site._public_photo_spec(photo)
    assert photo_fallback["available"] is True
    assert photo_fallback["srcset"] is None
    assert photo_fallback["web"] == {
        "url": "/site/img/31?variant=thumb",
        "width": 80,
        "height": 45,
    }

    (thumb / "frame.jpg").write_bytes(b"also not an image")
    assert site._public_photo_spec(photo)["available"] is False

    video = {"id": 32, "gallery_id": 9, "stored": "reel.mp4"}
    Image.new("RGB", (320, 180), (20, 40, 60)).save(web / "reel_poster.jpg", "JPEG")
    Image.new("RGB", (80, 45), (20, 40, 60)).save(thumb / "reel.jpg", "JPEG")
    (web / "reel_poster.jpg").write_bytes(b"not an image")

    assert site._public_video_poster_spec(video) == {
        "available": True,
        "url": "/site/img/32?variant=thumb",
        "width": 80,
        "height": 45,
    }

    (thumb / "reel.jpg").write_bytes(b"also not an image")
    assert site._public_video_poster_spec(video) == {
        "available": False,
        "url": None,
        "width": None,
        "height": None,
    }


def test_portfolio_screening_room_sizes_match_multicol_contract():
    """Keep responsive selection aligned with the default SR masonry geometry."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    template = (root / "templates/site/portfolio.html").read_text()
    legacy_css = (root / "static/mise.css").read_text()
    screening_css = (root / "static/screening.css").read_text()
    exact_sizes = (
        "(max-width: 641px) calc(100vw - 32px), "
        "(max-width: 700px) calc(50vw - 21px), "
        "(max-width: 705px) calc(100vw - 96px), "
        "(max-width: 1015px) calc(50vw - 53px), "
        "(max-width: 1325px) calc(33.333333vw - 38.666667px), "
        "(max-width: 1415px) calc(25vw - 31.5px), 322.5px"
    )

    def css_block(source, marker):
        start = source.index(marker)
        brace = source.index("{", start)
        depth = 0
        for index in range(brace, len(source)):
            if source[index] == "{":
                depth += 1
            elif source[index] == "}":
                depth -= 1
                if depth == 0:
                    return source[start : index + 1]
        raise AssertionError(f"Unclosed CSS block: {marker}")

    assert '{% set tile_sizes = "' + exact_sizes + '" %}' in template
    assert "{% if sr_enabled() %}" in template
    assert '{% else %}\n{% set tile_sizes = "(max-width: 700px) 100vw, 300px" %}' in template
    assert "box-sizing: border-box" in css_block(legacy_css, "* {")

    masonry = css_block(legacy_css, ".portfolio-masonry {")
    for rule in ("column-width: 300px", "column-gap: 16px", "max-width: 1320px"):
        assert rule in masonry
    assert "column-gap: 10px" in css_block(screening_css, ".sr .portfolio-masonry {")

    wrap = css_block(screening_css, ".sr .sr-wrap {")
    for rule in ("width: 100%", "max-width: 1440px", "padding: 0 48px"):
        assert rule in wrap
    mobile_rule = ".sr .sr-wrap { padding-inline: 16px; }"
    mobile_rule_at = screening_css.index(mobile_rule)
    mobile_at = screening_css.rfind("@media (max-width: 700px)", 0, mobile_rule_at)
    assert mobile_rule in css_block(screening_css[mobile_at:], "@media (max-width: 700px)")

    def declared_slot(viewport):
        if viewport <= 641:
            return viewport - 32
        if viewport <= 700:
            return viewport / 2 - 21
        if viewport <= 705:
            return viewport - 96
        if viewport <= 1015:
            return viewport / 2 - 53
        if viewport <= 1325:
            return (viewport - 116) / 3
        if viewport <= 1415:
            return viewport / 4 - 31.5
        return 322.5

    for viewport in (390, 641, 642, 700, 701, 705, 706, 1015, 1016, 1325, 1326, 1415, 1416, 1920):
        outer = min(viewport, 1440)
        padding = 32 if viewport <= 700 else 96
        available = min(outer - padding, 1320)
        columns = max(1, int((available + 10) / 310))
        css_slot = (available + 10) / columns - 10
        assert declared_slot(viewport) == pytest.approx(css_slot, abs=0.01)


def test_lightbox_mixed_media_semantics_contract():
    """Keep the shared viewer's source semantics honest for photo and video."""
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    marketing = (root / "templates/site/_lightbox.html").read_text()
    gallery = (root / "templates/public/gallery.html").read_text()
    javascript = (root / "static/lightbox.js").read_text()

    for template in (marketing, gallery):
        assert 'aria-label="Media viewer"' in template
        assert 'aria-label="Photo viewer"' not in template
        assert 'class="lb-play" aria-label="Slideshow" aria-pressed="false"' in template

    def block(start, end):
        return javascript.split(start, 1)[1].split(end, 1)[0]

    stop_show = block("function stopShow()", "function startShow()")
    start_show = block("function startShow()", "// the marketing-site lightbox")
    media_name = block("function mediaName(t, fallback)", "function render(i)")
    render = block("function render(i)", "// Return focus")
    tile_init = block("tiles.forEach((t, i) =>", "// Shared fav trigger")

    assert 'playBtn.setAttribute("aria-pressed", "false")' in stop_show
    assert 'playBtn.setAttribute("aria-pressed", "true")' not in stop_show
    assert 'playBtn.setAttribute("aria-pressed", "true")' in start_show
    assert 'playBtn.setAttribute("aria-pressed", "false")' not in start_show
    assert "return (source && source.alt) || fallback;" in media_name
    assert 'v.setAttribute("aria-label", mediaName(t, "Video"));' in render
    assert "if (t.dataset.poster) v.poster = t.dataset.poster;" in render
    assert 'img.alt = mediaName(t, "");' in render
    assert 't.dataset.kind === "video" ? "open video" : "view larger"' in tile_init
    assert 'img.setAttribute("aria-label", mediaName(t, fallback) + " — " + action);' in tile_init
    assert '(img.alt || "Photo") + " — view larger"' not in javascript
    assert 'v.poster = t.dataset.poster || "";' not in javascript


def test_lightbox_arrow_navigation_respects_interactive_owners():
    """Keep global lightbox arrows away from native/editable controls."""
    from pathlib import Path

    javascript = (Path(__file__).resolve().parents[1] / "static/lightbox.js").read_text()
    keydown = javascript.split('document.addEventListener("keydown", (e) => {', 1)[1].split(
        "// Touch gestures", 1
    )[0]

    hidden_guard = "if (lb.hidden || e.defaultPrevented || e.isComposing) return;"
    escape = 'if (e.key === "Escape") {'
    arrow_owner = "const arrowOwner = target && ("
    arrow_branch = 'if (e.key === "ArrowLeft" || e.key === "ArrowRight") {'
    modifier_guard = "if (e.metaKey || e.ctrlKey || e.altKey || e.shiftKey || arrowOwner) return;"
    tab_branch = 'if (e.key === "Tab") {'
    escape_block = keydown.split(escape, 1)[1].split("const target", 1)[0]
    ownership_setup = keydown.split("const target", 1)[1].split(arrow_branch, 1)[0]
    arrow_block = keydown.split(arrow_branch, 1)[1].split("// Keep Tab", 1)[0]
    tab_block = keydown.split(tab_branch, 1)[1]

    assert hidden_guard in keydown
    assert escape in keydown
    assert "close();" in escape_block
    assert "return;" in escape_block
    assert escape_block.index("close();") < escape_block.index("return;")
    assert arrow_owner in keydown
    assert "target.isContentEditable" in keydown
    assert 'target.closest("input, textarea, select, video")' in keydown
    assert arrow_branch in keydown
    assert "return;" not in ownership_setup
    assert modifier_guard in arrow_block
    assert "e.preventDefault();" in arrow_block
    assert "stopShow();" in arrow_block
    assert 'step(e.key === "ArrowLeft" ? -1 : 1);' in arrow_block
    assert (
        arrow_block.index(modifier_guard)
        < arrow_block.index("e.preventDefault();")
        < arrow_block.index("stopShow();")
        < arrow_block.index('step(e.key === "ArrowLeft" ? -1 : 1);')
        < arrow_block.rindex("return;")
    )
    assert tab_branch in keydown
    assert "lb.querySelectorAll" in tab_block
    assert 'button, a[href], input, textarea, [tabindex]:not([tabindex="-1"])' in tab_block
    assert "e.shiftKey && document.activeElement === first" in tab_block
    assert "!e.shiftKey && document.activeElement === last" in tab_block
    assert tab_block.count("e.preventDefault();") == 2
    assert "last.focus();" in tab_block
    assert "first.focus();" in tab_block
    assert "if (arrowOwner) return;" not in keydown
    assert keydown.index(hidden_guard) < keydown.index(escape) < keydown.index(arrow_owner)
    assert keydown.index(arrow_owner) < keydown.index(arrow_branch)
    assert keydown.index(arrow_branch) < keydown.index(tab_branch)


def test_lightbox_comment_get_outcomes_are_latest_load_owned_source_contract():
    """Keep GET freshness separate from durable comment-write outcomes."""
    from pathlib import Path

    javascript = (Path(__file__).resolve().parents[1] / "static/lightbox.js").read_text()

    def block(start, end):
        return javascript.split(start, 1)[1].split(end, 1)[0]

    state = block("let activeVideo = null;", "function fmtTC(s)")
    owner = block(
        "function ownsCommentLoad(assetId, loadVersion) {",
        "\n  }\n\n  function advanceCommentServerActivity(assetId)",
    )
    load = block("async function loadComments(assetId)", "function stopShow()")
    comments_render = block("function renderComments(list)", "function renderServerComments")
    server_render = block("function renderServerComments", "async function loadComments")
    close = block("function close()", "// Each tile image")
    submit = block(
        'if (cForm) cForm.addEventListener("submit", async (e) => {',
        "function vcError(msg)",
    )

    load_guard = "if (!ownsCommentLoad(assetId, loadVersion)) return;"
    status_load_error = "showCommentLoadError(commentLoadErrorMessage(res.status));"
    generic_load_error = "showCommentLoadError(commentLoadErrorMessage());"

    assert "let commentLoadVersion = 0;" in state
    assert "commentRequestVersion" not in state
    assert "function ownsCommentLoad(assetId, loadVersion)" in state
    assert owner.strip() == "return activeAsset === assetId && commentLoadVersion === loadVersion;"
    assert 'if (status === 410) return "This gallery has expired' in state
    assert 'if (status === 429) return "Comments are temporarily rate-limited' in state
    assert "if (status === 403) return \"We couldn't confirm gallery access" in state
    # Kind-neutral wording: the composer opens on stills as well as films.
    assert 'return "Comments couldn\'t load — reopen it or refresh."' in state

    assert load.count("const loadVersion = ++commentLoadVersion;") == 1
    assert 'await fetch("/g/" + slug + "/comments/" + assetId)' in load
    assert load.count(load_guard) == 3
    assert "if (!res.ok)" in load
    assert "const comments = await res.json().catch(() => null);" in load
    assert "if (!Array.isArray(comments))" in load
    assert load.count(status_load_error) == 1
    assert load.count(generic_load_error) == 2
    assert "renderComments(await res.json())" not in load
    assert "advanceCommentServerActivity" not in comments_render
    assert "advanceCommentServerActivity(assetId);" in server_render
    assert load.count("advanceCommentServerActivity(assetId);") == 1
    assert "renderComments(list);" in server_render
    first_load_guard = load.index(load_guard)
    second_load_guard = load.index(load_guard, first_load_guard + 1)
    assert (
        load.index("advanceCommentServerActivity(assetId);")
        < load.index("const loadVersion")
        < load.index("await fetch(")
        < first_load_guard
        < load.index("if (!res.ok)")
        < load.index("await res.json()")
        < second_load_guard
        < load.index("if (!Array.isArray(comments))")
        < load.index("clearRecoveredCommentFeedback(assetId);")
        < load.index("renderServerComments(assetId, comments);")
    )

    # Opening any asset invalidates an in-flight load before starting its own,
    # so a slow response for the previous frame can never render into this one.
    panel = block("function openCommentPanel()", "function render(i)")
    assert panel.index("commentLoadVersion += 1;") < panel.index("loadComments(activeAsset);")
    assert close.index("activeAsset = null;") < close.index("commentLoadVersion += 1;")
    assert "const loadVersion" not in submit
    assert "ownsCommentLoad" not in submit


def test_lightbox_comment_post_outcomes_survive_asset_round_trip_source_contract():
    """A POST outcome belongs to its asset, not an intervening GET generation."""
    from pathlib import Path

    javascript = (Path(__file__).resolve().parents[1] / "static/lightbox.js").read_text()

    def block(start, end):
        return javascript.split(start, 1)[1].split(end, 1)[0]

    state = block("let activeVideo = null;", "function fmtTC(s)")
    feedback = block("function setCommentFeedback(assetId, message,", "function fmtTC(s)")
    panel = block("function openCommentPanel()", "function render(i)")
    close = block("function close()", "// Each tile image")
    submit = block(
        'if (cForm) cForm.addEventListener("submit", async (e) => {',
        "function vcError(msg)",
    )
    accepted = submit.split("if (res && res.ok) {", 1)[1].split(
        "\n      if (res && res.status === 403)", 1
    )[0]
    failure = submit.split("if (res && res.status === 403)", 1)[1].split("\n    } finally {", 1)[0]
    finally_block = submit.split("} finally {", 1)[1]

    refresh_error = "Your note was posted, but comments couldn't refresh — reopen it or refresh."
    definite_error = "Your note wasn't posted — check the gallery before trying again."
    ambiguous_error = (
        "We couldn't confirm whether your note posted — refresh and check the thread before "
        "resubmitting."
    )
    access_error = (
        "We couldn't confirm your gallery access — copy your note, then refresh before "
        "trying again."
    )
    expired_error = "This gallery has expired — copy your note before leaving this page."
    rate_error = "Too many requests — wait a moment before trying again."

    assert "const commentFeedback = new Map();" in state
    assert "const commentServerActivityVersions = new Map();" in state
    assert "if (message) commentFeedback.set(assetId, { message, clearOnLoad });" in feedback
    assert "else commentFeedback.delete(assetId);" in feedback
    assert "if (activeAsset === assetId) vcError(message);" in feedback
    assert "const feedback = assetId && commentFeedback.get(assetId);" in feedback
    assert 'vcError(feedback ? feedback.message : "");' in feedback
    assert 'if (feedback && feedback.clearOnLoad) setCommentFeedback(assetId, "");' in feedback
    # Both stage kinds reach this through the shared opener; only close() —
    # which owns no asset — restores the null slate.
    assert "restoreCommentFeedback(activeAsset);" in panel
    assert "restoreCommentFeedback(null);" in close

    assert "const assetId = activeAsset;" in submit
    assert (
        "const submittedActivityVersion = commentServerActivityVersions.get(assetId) || 0;"
        in submit
    )
    assert 'await fetch("/g/" + slug + "/comments/" + assetId' in submit
    assert "ownsCommentLoad" not in submit
    assert "const comments = await res.json().catch(() => null);" in accepted
    assert "const commentsValid = Array.isArray(comments);" in accepted
    assert "clearSubmittedDraft(assetId, submittedRevision)" in accepted
    assert "if (draftCleared && activeAsset === assetId) restoreCommentDraft(assetId);" in accepted
    assert f'commentsValid ? "" : "{refresh_error}", !commentsValid' in accepted
    assert "if (activeAsset !== assetId) return;" in accepted
    assert accepted.count("commentLoadVersion += 1;") == 1
    assert "if (!commentsValid) return;" in accepted
    assert (
        "if ((commentServerActivityVersions.get(assetId) || 0) !== submittedActivityVersion)"
        in accepted
    )
    assert "loadComments(assetId);" in accepted
    assert "renderServerComments(assetId, comments);" in accepted
    assert (
        accepted.index("await res.json()")
        < accepted.index("const commentsValid")
        < accepted.index("clearSubmittedDraft(assetId, submittedRevision)")
        < accepted.index("setCommentFeedback(")
        < accepted.index("if (activeAsset !== assetId) return;")
        < accepted.index("commentLoadVersion += 1;")
        < accepted.index("if ((commentServerActivityVersions.get(assetId)")
        < accepted.index("loadComments(assetId);")
        < accepted.index("if (!commentsValid) return;")
        < accepted.index("renderServerComments(assetId, comments);")
        < accepted.rindex("return;")
    )

    assert "clearSubmittedDraft" not in failure
    assert "commentLoadVersion" not in failure
    assert f'setCommentFeedback(assetId, "{access_error}");' in failure
    assert f'setCommentFeedback(assetId, "{expired_error}");' in failure
    assert f'setCommentFeedback(assetId, "{rate_error}");' in failure
    assert f'setCommentFeedback(assetId, "{ambiguous_error}");' in failure
    assert f'setCommentFeedback(assetId, "{definite_error}");' in failure
    assert "!res || res.status >= 500" in failure
    assert "window.location.reload()" not in failure
    assert finally_block.strip() == "pendingCommentAssets.delete(assetId);\n    }\n  });"


def test_lightbox_comment_drafts_are_asset_owned_source_contract():
    """Bind the complete comment composer state to one video asset."""
    from pathlib import Path

    javascript = (Path(__file__).resolve().parents[1] / "static/lightbox.js").read_text()

    def block(start, end):
        return javascript.split(start, 1)[1].split(end, 1)[0]

    state = block("let activeVideo = null;", "function ownsCommentLoad")
    save = block(
        "function saveCommentDraft(assetId, changed = false)", "function restoreCommentDraft"
    )
    restore = block("function restoreCommentDraft(assetId)", "function clearSubmittedDraft")
    clear = block("function clearSubmittedDraft(assetId, revision)", "function clearReply()")

    assert "const commentDrafts = new Map();" in state
    assert "let commentDraftRevision = 0;" in state
    assert "const pendingCommentAssets = new Set();" in state

    assert "activeAsset" not in save
    assert "const previous = commentDrafts.get(assetId);" in save
    assert "body: cBody.value" in save
    assert "parent: cParent.value" in save
    assert 'timecode: cTc.value || "0"' in save
    assert "revision: changed ? ++commentDraftRevision" in save
    assert "previous ? previous.revision : 0" in save
    assert "commentDrafts.set(assetId, draft);" in save
    assert "return draft;" in save

    assert "activeAsset" not in restore
    assert "assetId && commentDrafts.get(assetId)" in restore
    assert 'body: ""' in restore
    assert 'parent: ""' in restore
    assert 'timecode: "0"' in restore
    assert "revision: 0" in restore
    assert "cBody.value = draft.body;" in restore
    assert "cParent.value = draft.parent;" in restore
    assert "cCancel.hidden = !draft.parent;" in restore
    assert "cTc.value = draft.timecode;" in restore
    assert 'cAt.textContent = "Comment at " + fmtTC(draft.timecode);' in restore

    assert "activeAsset" not in clear
    assert "const draft = commentDrafts.get(assetId);" in clear
    assert "draft.revision !== revision" in clear
    assert clear.index("draft.revision !== revision") < clear.index(
        "commentDrafts.delete(assetId);"
    )
    assert "return true;" in clear


def test_lightbox_comment_draft_lifecycle_source_contract():
    """Preserve owned drafts and never clear edits made during a pending post."""
    from pathlib import Path

    javascript = (Path(__file__).resolve().parents[1] / "static/lightbox.js").read_text()

    def block(start, end):
        return javascript.split(start, 1)[1].split(end, 1)[0]

    render = block("function render(i)", "// Return focus")
    video = render.split('if (t.dataset.kind === "video") {', 1)[1].split("\n    } else {", 1)[0]
    photo = render.split("\n    } else {", 1)[1]
    # Both stage kinds open the composer through one function now that stills
    # carry notes too — the ordering invariant moved here with it.
    panel = block("function openCommentPanel()", "function render(i)")
    close = block("function close()", "// Each tile image")
    reply = block('reply.addEventListener("click", () => {', "\n        });")
    handlers = block("// Freeze the note", "// Client-side filter")
    submit = block(
        'if (cForm) cForm.addEventListener("submit", async (e) => {',
        "function vcError(msg)",
    )

    assert render.index("saveCommentDraft(activeAsset);") < render.index("idx =")
    # Each branch claims the asset and its kind BEFORE handing off to the
    # shared opener, which is what makes the restore asset-owned.
    for branch in (video, photo):
        assert branch.index("activeAsset = t.dataset.id;") < branch.index("openCommentPanel();")
        assert branch.index("activeIsStill =") < branch.index("openCommentPanel();")
    assert "activeIsStill = false;" in video and "activeIsStill = true;" in photo
    assert "clearReply();" not in video
    assert panel.index("restoreCommentDraft(activeAsset);") < panel.index(
        "loadComments(activeAsset);"
    )
    # The still-only timecode reset lands AFTER the restore, so the draft
    # helpers stay free of ambient state.
    assert panel.index("restoreCommentDraft(activeAsset);") < panel.index('cTc.value = "0";')
    assert panel.index('cTc.value = "0";') < panel.index("loadComments(activeAsset);")

    assert close.index("saveCommentDraft(activeAsset);") < close.index("activeAsset = null;")
    assert close.index("activeAsset = null;") < close.index("restoreCommentDraft(null);")

    assert "stopShow();" in reply
    assert "saveCommentDraft(activeAsset, true);" in reply
    assert reply.index("cParent.value = c.id;") < reply.index(
        "saveCommentDraft(activeAsset, true);"
    )
    assert 'cForm.addEventListener("focusin", stopShow);' in handlers
    assert 'cBody.addEventListener("input"' in handlers
    assert handlers.count("saveCommentDraft(activeAsset, true);") >= 3

    assert "const assetId = activeAsset;" in submit
    assert "if (!assetId || pendingCommentAssets.has(assetId)) return;" in submit
    assert "const draft = saveCommentDraft(assetId);" in submit
    assert "const submittedRevision = draft.revision;" in submit
    assert "const body = draft.body.trim();" in submit
    assert "pendingCommentAssets.add(assetId);" in submit
    assert submit.count("pendingCommentAssets.has(assetId)") == 1
    assert submit.count("pendingCommentAssets.add(assetId)") == 1
    assert submit.count("pendingCommentAssets.delete(assetId)") == 1
    assert "pendingCommentAssets.clear()" not in submit
    assert "draft.parent" in submit
    assert "draft.timecode" in submit
    assert "cParent.value" not in submit
    assert "cTc.value" not in submit
    assert "clearSubmittedDraft(assetId, submittedRevision)" in submit
    assert "if (draftCleared && activeAsset === assetId) restoreCommentDraft(assetId);" in submit
    assert submit.count("restoreCommentDraft(") == 1
    assert "restoreCommentDraft(null)" not in submit
    assert "pendingCommentAssets.delete(assetId);" in submit
    assert "finally" in submit
    assert "cBody.value" not in submit
    assert "clearReply();" not in submit
    assert (
        submit.index("pendingCommentAssets.add(assetId);")
        < submit.index("await fetch(")
        < submit.index("await res.json()")
        < submit.index("clearSubmittedDraft(assetId, submittedRevision)")
        < submit.index("if (activeAsset !== assetId) return;")
        < submit.index("pendingCommentAssets.delete(assetId);")
    )
