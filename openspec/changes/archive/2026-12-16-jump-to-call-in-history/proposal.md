# Proposal

## Why

A search in the web UI finds single transmissions, but shows nothing of what was said around them. To see that, the user has to clear the search and page back by hand through up to 100 rows at a time until they reach the same moment.

## What Changes

- While a text or radio ID search is active, clicking a row opens the history at that call: the call is at the top of the list, with older traffic below it. The row's time is a link to the same place.
- The text and radio ID search are cleared; the category, agency and talkgroup filters stay.
- The clicked transmission is highlighted, and the rest of its call is marked.
- **← Newer**, now also above the list in this view, shows what followed the call, and ends at the live page. A **Latest** button goes there directly.
- The address identifies the call (`?call=…`), so the view can be bookmarked or opened in a new tab. The browser's Back returns to the search results.
- Changing category, agency or talkgroups in this view keeps the place in time. A new text or radio ID search starts from the latest, as today; that includes clicking a row's radio ID.
- `/api/transmissions` and `/api/calls` accept `after_time` with `after_id`, the oldest-first counterpart of `before_time` with `before_id`.

Ordinary paging from the live page is unchanged.

## Capabilities

### New Capabilities
- `history-browsing`: moving through past transmissions in the web UI, starting with opening the history at a call found by a search, and the API paging it needs

### Modified Capabilities

None.

## Impact

- `src/tacn_scanner/api/filters.py`: the new pair of query parameters. No database change.
- `src/tacn_scanner/api/static/` (`app.js`, `index.html`, `style.css`): row clicks, the new view, the address and Back.
- `tests/test_api.py`, `README.md`, `AGENTS.md`.
- Only the `api` image changes, so the transcriber isn't restarted. No new dependencies.
