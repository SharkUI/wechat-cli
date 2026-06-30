---
kind: sharkbay_task
taskId: OR3V9X-u3960864-mce10d7
taskTag: OR3V9X
mode: task
title: Add SNS feed browsing to Web UI
status: completed
completedAt: 2026-06-30T15:54:45Z
commits:
  - f1125cf
actor: SharkUI
githubUserId: 3960864
machine: ce10d7
agent: Kiro Claude
sessionId: 72247325-9163-4466-b68d-37980ede5f37
branch: main
createdAt: 2026-06-06T07:27:08Z
updatedAt: 2026-06-30T15:54:45Z
---

## Summary
Add 朋友圈 (SNS feed) browsing to the Web UI. New API endpoint + frontend tab. No changes to existing APIs.

## Files
- wechat_cli/web.py
- wechat_cli/web/app.js
- wechat_cli/web/index.html
- wechat_cli/web/styles.css

## Work
- Added `import xml.etree.ElementTree as ET` to web.py
- Implemented `_sns_feed(app, params)` — queries SnsTimeLine table from decrypted sns/sns.db, supports limit/user/since/until params
- Implemented `_parse_sns_post()` — full DOM-based XML parser for TimelineObject
- Implemented `_parse_sns_post_fallback()` — regex fallback for malformed XML
- Implemented `_parse_sns_media()` — extracts media list (url, thumb, keys, dimensions)
- Registered `/api/sns-feed` in routes dict with direct_response pattern
- Added 朋友圈 button to toolbar in index.html
- Added `loadSnsFeed()` and `renderSnsFeed()` functions in app.js
- Added CSS for `.sns-location` and `.sns-media-grid` with responsive image grid

## Verification
- Python AST parse: OK
- Module import (`wechat_cli.web`): OK
- XML parse test with full TimelineObject: correct fields extracted
- Fallback parse test with malformed XML: graceful degradation, all text fields recovered
- Node.js syntax check on app.js: OK
- No existing tests in repo to run

## Notes
- Referenced wx-cli (../wx-cli) `parse_post_xml` and `parse_media_from_timeline` for SnsTimeLine schema
- SnsTimeLine.user_name column can be empty for forwarded posts; parser falls back to XML `<username>` element
- Media URLs from CDN (szmmsns.qpic.cn) may have time-limited validity; thumb URLs tend to be more persistent
- Images loaded with referrerPolicy="no-referrer" to avoid hotlinking blocks
- No existing APIs or response shapes were modified
