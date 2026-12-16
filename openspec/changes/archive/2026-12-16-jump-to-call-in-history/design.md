# Design

## Context

See proposal.md for the motivation and `specs/history-browsing/spec.md` for the behaviour.

- The list has two modes: the live page (`state.page` 0) and history page n, counted from the newest. Older pages are fetched with `before_time`/`before_id` from the last row, and their cursors are kept in `state.cursors` so **← Newer** can return. There is no way to start in the middle or to fetch what is newer than a row.
- Sorting is by `(start_time, id)`. 1174 times in the current database are shared by several transmissions with text, so paging needs both values.
- `GET /api/calls/{id}` returns a call's transmissions with their exact `ts` and `id`.
- `setFilters()` writes the address with `history.replaceState()` and reloads the live page. Nothing adds browser history entries or handles `popstate`.
- The CSP forbids inline scripts and styles, and the DOM is built with `createElement`/`textContent` only.

## Goals / Non-Goals

**Goals:**
- Reuse the list, feed and paging code, with the live page and ordinary history pages behaving as before.

**Non-Goals:**
- Replacing numbered history pages with cursors in both directions.
- Faster text search, infinite scrolling, or a jump to a date.
- Opening the history from rows when no search is active.

## Decisions

### 1. `after_time`/`after_id` in `Filters`
They mirror `before_*`, only with `order=asc`, and 422 otherwise or with `before_*`. `Filters` is shared, so `/api/calls` gets them too. The condition is written as `start_time >= t AND (start_time > t OR id > i)`: with bound parameters SQLite only searches the `start_time` index for the first part, and walks the index from one end for the plain `OR`. `before_*` has that form and stays as it is, since it takes at most about 0.1 s on the real database.

*Alternatives:* `since` with `order=asc` goes through a datetime and repeats the rows sharing its time, which the client would have to remove. A combined "around this call" endpoint would do more than is needed, because the page starts at the call.

### 2. A separate view state, `state.jump`
`state.jump` is null or `{call, tx, top}`: the call and the clicked transmission, for the marks and the address, and `top`, the `(ts, id)` the page starts at. `top` is set when a call is opened (decision 3) and by **Older →** and **← Newer** (the first row of the page they fetched). Filter changes don't move it. A helper, true for `state.page > 0` or a jump, replaces the `state.page` checks that mean "not live": counting in `onTransmission`, `onGap`, the banner, the status and hiding Pause.

In this view the pager ignores `state.page` and `state.cursors`. **Older →** fetches before the last row and **← Newer** after `top`, which also works when a filter has left the page empty. A **Latest** button next to **← Newer**, above and below the list, calls `load()`: the button that counts new transmissions is hidden while there are none, and filter changes don't lead to the live page here. The label shows the page's time range, since a page number would mean nothing.

*Alternative:* one cursor mechanism for all history. Ordinary **← Newer** from page 2 could then show a history page instead of the live one whenever transmissions had arrived meanwhile, which changes behaviour nobody asked to change.

### 3. Opening a call
`openCall()` fetches the call, takes the newest `(ts, id)` among its transmissions with text as `top` (else its last transmission), then fetches the page with `before_time=ts` and `before_id=id + 1`. That makes the exclusive cursor include the row itself. The call has to be fetched even after a click, because the search may be hiding its later transmissions.

Both fetches finish before anything on the page changes, guarded by `loadSeq`. After a click, a failure therefore leaves the search as it was. When the view comes from the address or `popstate`, there is nothing to keep, so it retries every 5 s like `load()`. A 404 shows a notice and calls `load()`.

Every list fetch that changes the filters (opening a call, decision 5, decision 7) treats the feed as `load()` does: `listFeed.invalidate()` before the rows change, then a subscription with the new filters after the page's `last_id`, and `away` at 0. Paging keeps the subscription.

Opening a call ends Pause (`state.paused` false, `pending` dropped). The button is hidden in this view, so the live page would otherwise come back paused.

Messages go into a notice of their own above the list. "Not found" stays until the user's next paging, filter change or opened call. "Couldn't load" goes away at the next attempt.

### 4. Reaching the live page
**← Newer** asks for `PAGE` rows. If fewer come back, the live page (the newest 100) still contains the row that was first. It then calls `load()` and scrolls to that row, or to the bottom if arrivals between the two fetches have pushed it off. If `PAGE` rows come back, it shows them and scrolls to the bottom, where they join. When those were exactly the newest, the next **← Newer** gets none and goes live.

Rows that are scrolled to get a `scroll-margin-top` of `--sticky-h`, or the sticky header would cover them.

### 5. Filter changes
In the jump view, `setFilters()` keeps the place if no search is active afterwards (decision 6): it refetches from `top` with the new filters. That covers Reset too. Otherwise it drops the jump and calls `load()`. Because filter changes don't move `top`, removing a filter that hid the call brings it back, while a change after paging starts from the page the user had reached.

Search inputs are debounced by 400 ms, so a keystroke just before a click would fire while the call is being fetched, run `load()` and cancel the click through `loadSeq`, or fire after it. `debounce()` therefore gets a `cancel()`, and clicking a result and `popstate` cancel both inputs of the list's filter bar. The automatic retries of a call from the address don't: a search typed meanwhile applies. The fields are then set from `state.filters` even if one has the focus, which `sync()` otherwise leaves alone; after a failed click that puts the search on screen back into the field.

### 6. Row clicks and the link
Rows are always rendered anew when filters change, so `renderRow()` decides from `state.filters` whether a row opens its call. If so, the time is wrapped in a link whose `href` is the view's address. One click listener on the list ignores clicks inside a `button` or a link and clicks that end with a non-empty selection. The link handles a plain click itself, and leaves clicks with a modifier key to the browser; the row ignores those. Once the call is open, the focus moves to the clicked transmission, because the link that had it is gone. A class on the row gives it a pointer and a hover background.

A search is active when `q.trim()` isn't empty or `ridOf()` isn't null. That is what `params()` sends: `12a` as a radio ID or a text of spaces filters nothing.

### 7. Address and Back
The address is the kept filters plus `call` and `tx` (the transmission's id; optional, without it all the call's rows are marked alike). `call` takes precedence: `q` and `rid` in the same address are ignored. Values that aren't positive safe integers are ignored.

A click first saves `{page, cursors, tx}` in the search's history entry with `replaceState()`, then adds the new entry with `pushState()` once the page has loaded. `popstate` reads the address and opens the call or the search. For a search it fetches the saved page with its cursor, and scrolls the clicked row into view. `init()` and `popstate` share this function, so a tab restored on the search's entry also gets its page back. A saved page other than 0 can't go through `load()`, nor through `goPage()`, which doesn't resubscribe: it gets the feed handling of decision 3. If the fetch fails, the rows are cleared and it retries every 5 s, since the address is already the search's.

`history.scrollRestoration` is `manual`, because the browser would scroll before the rows are there.

Paging within the view doesn't change the address, as with ordinary history. Paging by hand through search results whose entry has a saved page updates it, so a reload, or Forward and Back, shows the page that was on screen. Going live removes `call` and `tx` with `replaceState()` once the live page has loaded, so Back still leads to the search, and a reload while the server is unreachable leads to the call.

## Risks / Trade-offs

- [A double-click on a word opens the call instead of selecting the word] → Selecting by dragging works. Waiting to see whether a second click follows would delay every click.
- [Without filters, 100 rows cover about 10 minutes] → Clicking the talkgroup name narrows the list and keeps the place.
- [A bookmark points at another call after the database is replaced] → Accepted. Ids are otherwise never reused.
- [Paging doesn't change the address, so a reload after paging or after filter changes starts at the call again, with the current filters] → Accepted, as with ordinary history.
- [Going live clears the rows before the live page has loaded, so the place is lost from the screen if the server is unreachable] → `load()` retries, and the address still names the call until then.
- [In this view a talkgroup click keeps the place but a radio ID click starts from the latest] → Follows from clearing the radio ID as part of the search. One radio's transmissions are a search result, not the traffic around a call.
- [In a long call with much traffic in between, the clicked row can be below the visible part] → It is on the page (at most 60 rows with text lie within one call in the real database), and the call's last transmission is at the top as intended.
- [New results arrive while the call is open, so a search restored with Back differs] → The clicked row is looked for by id. If it has moved off the page, the list starts at its top.
- [The new view touches the live page's state] → The integration check covers the live page, Pause, ordinary paging and the feed's `gap` as well.

## Migration Plan

Rebuild the `api` service; the transcriber and the database aren't touched. To roll back, rebuild from the previous commit. Addresses with `call` then just show the live page.
