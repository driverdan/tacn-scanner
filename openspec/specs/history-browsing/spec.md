# history-browsing Specification

## Purpose

Lets a user move through past transmissions in the web UI, in particular from a search result to the radio traffic around it.

## Requirements

### Requirement: Search results open the history at their call
While a text or radio ID search is active, the web UI SHALL open the history at a row's call when the user clicks the row. Rows SHALL NOT do this when neither search is active.

#### Scenario: Clicking a text search result
- **WHEN** the user has searched for a text and clicks the text of a result
- **THEN** the list shows the history at that result's call

#### Scenario: Clicking a radio ID search result
- **WHEN** the list is filtered to a radio ID and the user clicks a row
- **THEN** the list shows the history at that row's call

#### Scenario: No search active
- **WHEN** neither a text nor a radio ID search is active and the user clicks a row's text
- **THEN** the list stays as it is

#### Scenario: Radio ID that filters nothing
- **WHEN** the radio ID field holds something that isn't a number, the text search is empty or only spaces, and the user clicks a row's text
- **THEN** the list stays as it is

#### Scenario: Clicking right after typing
- **WHEN** the user types in the search field and clicks a result before the list has followed the typing
- **THEN** the history opens at that result's call, also when the server takes seconds to answer

#### Scenario: Loading fails
- **WHEN** the user clicks a result and the server can't be reached
- **THEN** the search results stay on the page, the page says that the call couldn't be loaded, and clicking again tries again

### Requirement: Other row actions are kept
Clicking a row's play button, talkgroup name or radio ID, or selecting text in a row, SHALL NOT open the history at the call.

#### Scenario: Playing a search result
- **WHEN** a search is active and the user presses a result's play button
- **THEN** the transmission plays and the search results stay

#### Scenario: Selecting text
- **WHEN** a search is active and the user drags over part of a result's text to select it
- **THEN** the text is selected and the search results stay

### Requirement: Search results link to their call
While a text or radio ID search is active, each row's time SHALL be a link to the history at its call, usable from the keyboard and in a new tab.

#### Scenario: Keyboard
- **WHEN** the user moves the focus to a result's time and presses Enter
- **THEN** the list shows the history at that result's call

#### Scenario: New tab
- **WHEN** the user opens a result's time in a new tab
- **THEN** the new tab shows the history at that call, and the search results stay in the first tab

### Requirement: The call is at the top of the list
The history at a call SHALL start with the call's last transmission that has text, followed by what came before it, newest first. The list SHALL be scrolled to its top.

#### Scenario: Call with several transmissions
- **WHEN** the user clicks a result that is the first of a call's three transmissions with text
- **THEN** the first row is the call's third transmission, and the other two are below it in time order with any traffic in between

#### Scenario: Older traffic
- **WHEN** the history is open at a call and the user presses **Older →**
- **THEN** the next 100 older transmissions are shown, none skipped or repeated

### Requirement: The clicked transmission stands out
In the history at a call, the web UI SHALL highlight the transmission that was clicked and mark the call's other transmissions.

#### Scenario: Highlight
- **WHEN** the user opens the history from a call's second transmission
- **THEN** that row is highlighted, the call's other rows are marked less strongly, and rows of other calls are neither

### Requirement: Filters are kept and the search is cleared
Opening the history at a call SHALL clear the text and radio ID search and keep the category, agency and talkgroup filters.

#### Scenario: Search within a category
- **WHEN** the list is filtered to fire, the user has searched for a text, and clicks a result
- **THEN** the search field is empty, fire is still selected, and the list shows all fire traffic from that call back

### Requirement: Newer traffic leads from the call to the live page
In the history at a call, the web UI SHALL offer **← Newer** above and below the list. It SHALL show the 100 transmissions right after the ones on the page, scrolled to where they join, or the live page when fewer than 100 are newer.

#### Scenario: What followed the call
- **WHEN** the history is open at a call with 500 newer matching transmissions and the user presses **← Newer**
- **THEN** the 100 transmissions right after the call are shown, none skipped or repeated, scrolled to the oldest of them

#### Scenario: Reaching the present
- **WHEN** 60 matching transmissions are newer than the page and the user presses **← Newer**
- **THEN** the live page is shown, scrolled to where the previous page began, and new transmissions are added to it again, even if the list was paused before the call was opened

#### Scenario: Transmissions with the same time
- **WHEN** several transmissions have the same time as the first row on the page
- **THEN** **← Newer** shows each of those not yet shown exactly once

### Requirement: The latest is always one click away
In the history at a call, the web UI SHALL always offer a button that leads to the live page with the current filters.

#### Scenario: Quiet talkgroup
- **WHEN** the history is open at an old call, no matching transmission has arrived since, and the user presses **Latest**
- **THEN** the live page is shown from its top

### Requirement: Filter changes keep the place in time
In the history at a call, changing the category, agency or talkgroup filter, or resetting the filters, SHALL keep the list at the point in time where the page last opened or paged to began. Starting a text or radio ID search SHALL show the latest results instead.

#### Scenario: Narrowing to a talkgroup
- **WHEN** the history is open at a call and the user clicks its talkgroup name
- **THEN** the call stays at the top, followed by older transmissions of that talkgroup only

#### Scenario: Filter hides the call
- **WHEN** the history is open at a law call and the user selects only fire
- **THEN** the list shows fire transmissions from that moment back, and **← Newer** shows the fire transmissions after it

#### Scenario: Removing the filter again
- **WHEN** the user has selected a filter that hides the call, and then removes it without paging in between
- **THEN** the call is at the top again

#### Scenario: Filter change after paging
- **WHEN** the user has narrowed the list to a talkgroup, pressed **Older →** twice, and then removes the talkgroup filter
- **THEN** the list starts at the first transmission of the page the user had reached, not at the call

#### Scenario: Clicking a radio ID
- **WHEN** the history is open at a call and the user clicks a row's radio ID
- **THEN** the newest transmissions of that radio are shown

#### Scenario: New search
- **WHEN** the history is open at a call and the user searches for a text
- **THEN** the newest results for that text are shown

### Requirement: New transmissions are only counted
While the history is open at a call, the web UI SHALL count new matching transmissions without adding them to the list, and SHALL offer to go back to the latest.

#### Scenario: New transmission arrives
- **WHEN** the history is open at a call and a matching transmission arrives
- **THEN** the rows don't change, and a button shows one new transmission and leads to the live page

#### Scenario: Counting after a filter change
- **WHEN** the user changes the filters in the history at a call, and one transmission that matches only the old filters and one that matches the new ones arrive
- **THEN** the button shows one new transmission

### Requirement: The address identifies the call
The address of the history at a call SHALL identify the call, the clicked transmission and the filters, so that opening it shows the same view. Returning to the live page SHALL remove the call from the address.

#### Scenario: Reloading
- **WHEN** the user reloads the page while the history is open at a call
- **THEN** the same call is at the top, with the same row highlighted and the same filters

#### Scenario: Call not in the database
- **WHEN** the address names a call that doesn't exist
- **THEN** the page says that the call wasn't found and shows the live page with the address's filters

### Requirement: Back returns to the search
Opening the history at a call SHALL add an entry to the browser's history. Going back SHALL restore the search, its filters, the page of results and the position of the clicked row.

#### Scenario: Back to the results
- **WHEN** the user clicks a result on the second page of a search and then goes back
- **THEN** the second page of the results is shown with the clicked row in view

#### Scenario: Back from the live page
- **WHEN** the user clicks a result, goes on to the live page from there, and then goes back
- **THEN** the search results are shown with the clicked row in view

#### Scenario: New results after going back
- **WHEN** the user has gone back to the second page of a search, and a transmission that doesn't match the search arrives
- **THEN** it isn't counted as new

#### Scenario: Server unreachable when going back
- **WHEN** the user goes back while the server can't be reached
- **THEN** the call's rows are removed, the page shows that it is offline, and the search results appear once the server answers

#### Scenario: Forward again
- **WHEN** the user goes back to the search and then forward
- **THEN** the history is shown at the call again

### Requirement: The API pages forward in time
The transmission and call lists SHALL accept a time and an id that together select only items sorting after that position, oldest first. The two parameters SHALL be refused with status 422 when one is missing, the order isn't ascending, or they are combined with the parameters for paging backwards.

#### Scenario: Next page
- **WHEN** a client asks for ascending order after the last item of the page it has
- **THEN** it gets the items that follow, none skipped or repeated, including items with the same time

#### Scenario: Invalid combination
- **WHEN** a client passes the time without the id, or both with descending order
- **THEN** the API answers 422
