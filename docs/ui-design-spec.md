# RAD-SDB Database AI Application UI

## 1. Design Target

Recreate the UI shown in `d:\demo\motion-video.mp4` as a dark, compact, desktop-first database and analytics application.

- Canvas reference: `1306 x 720`
- Layout: fixed left sidebar plus fluid workspace
- Overall style: near-black navy, thin borders, restrained shadows, and small typography
- Primary color: muted slate blue
- Active color: light blue
- Success color: green
- Warning color: amber
- Danger color: muted red
- Typography: clean modern sans-serif, similar to Inter
- Interface density: compact; avoid oversized cards or marketing-style spacing

The browser frame, operating-system decorations, cursor, and colorful outside canvas are recording-environment elements. They are not part of the application.

## 2. Global Design System

### Colors

| Use | Hex |
|---|---|
| Page background | `#090f1b` |
| Sidebar background | `#111827` |
| Main panel background | `#0f1724` |
| Card/modal background | `#151e2d` |
| Hover/background elevation | `#1a2434` |
| Border | `#263244` |
| Primary text | `#f1f5f9` |
| Secondary text | `#a7b0bf` |
| Muted text | `#6f7b8d` |
| Active/selected text | `#dcecff` |
| Accent blue | `#8ec5ff` |
| Success | `#55c28a` |
| Warning | `#e6ad5a` |
| Danger | `#d96b75` |
| Code syntax cyan | `#65b9b3` |

### Typography

- Base size: `13px`
- Sidebar and controls: `12px` to `13px`
- Page titles: `20px`, semibold
- Section titles: `14px`, semibold
- Table text: `12px`
- Code text: monospaced, `12px`
- Use medium weight for labels and semibold weight for page titles

### Shape and Spacing

- Default corner radius: `8px`
- Compact corner radius: `6px`
- Modal corner radius: `10px`
- Sidebar items: `8px` left/right padding, `7px` top/bottom padding
- Card padding: `16px`
- Main workspace padding: `24px`
- Thin `1px` borders
- Use subtle blue-gray shadows only for dropdowns and modals

## 3. Application Shell

```text
+--------------------------------------------------------------+
| compact toolbar / breadcrumb                               actions |
+--------+-----------------------------------------------------+
|        |                                                     |
| Sidebar| Main workspace                                      |
|        |                                                     |
|        |                                                     |
+--------+-----------------------------------------------------+
```

### Fixed Sidebar

- Width: approximately `205px`
- Full-height, slightly lighter than the page background
- A database/application identity at the top
- Group labels in uppercase, small, muted typography
- Active item has a dark-blue/slate highlighted background
- Settings is pinned near the bottom
- Dividing space separates workspace, analytics, and monitoring sections

Sidebar structure:

1. Brand
   - Database icon
   - Name: `DERMACARE`
   - Below it: `All Databases`
2. **WORKSPACE**
   - Overview
   - Chat
   - DB Explorer
3. **ANALYTICS**
   - Dashboards
   - Saved Queries
   - Schedules
4. **MONITORING**
   - Overview
   - Traces
   - Sessions
   - Errors
   - Feedback
5. **Settings**

Use simple outline icons. Avoid filled icon containers.

### Top Toolbar

- Positioned at the top of the main workspace
- Thin bottom border
- Left: database icon and breadcrumb (`Database / Page`)
- Right controls:
  - Theme toggle
  - Search or command button
  - Refresh action
  - Optional dashboard/actions control
- Command trigger label: `Search`
- Keyboard hint: `Ctrl+K` or `⌘K`
- Compact, icon-first controls

## 4. Database Selection Page

The first visible page is a database workspace picker.

Page title:

```text
Databases
Select a database to open its workspace, or add a new connection.
```

Header actions:

- `Refresh`
- `+ Add Connection`

Database cards:

- Two-column grid at desktop width
- Card width is approximately `330px`
- Dark card background
- Thin border
- Database icon at the top left
- Name in semibold uppercase
- Product or database type
- Connection host text
- `Open` button
- Overflow/delete icon
- Cards use a compact, flat style rather than large illustrations

Example cards:

```text
DERMACARE
PostgreSQL
postgresql://dermacare@...
[-> Open] [trash]

CHINOOK
PostgreSQL
Connection owner: chinook
[-> Open] [trash]
```

## 5. Database Connection Screen

When opening a database, show a centered connection state for a short period:

- Circular loading spinner
- Title: `Connecting to DERMACARE...`
- Subtitle: `Setting up the database session.`
- No oversized page heading
- Center the state in the remaining workspace

## 6. Chat/AI Query Page

This is the primary working screen.

### Main Chat Layout

- Conversation occupies the center-right workspace
- Conversation width is fluid, generally constrained to approximately `780px`
- Top tab controls:
  - `Response`
  - `Visualize`
  - `Data Table`
  - `Pin`
- SQL and text are presented inside a dark code panel
- SQL syntax uses cyan/teal text
- Result tabs and generated content appear below the SQL

### Response State

- A compact reasoning label: `Reasoning Process`
- Answer text uses normal, readable line-height
- AI answers may include:
  - Short explanatory paragraphs
  - Bulleted lists
  - Table or SQL output
  - Suggested follow-up prompts
- Follow-up prompts appear as rounded, clickable text buttons
- Suggested prompt examples:
  - `List all tables in the database`
  - `Show the row counts for each table`
  - `What columns exist in the primary table?`
  - `Show me the most recent records`

### Prompt Composer

The composer is fixed to the bottom of the chat workspace.

- Full-width rounded input
- Height approximately `54px`
- Placeholder: `Can u provide the [contextual request]`
- Left utility icons:
  - Attachment
  - Microphone
- Right green send/submit button
- Up arrow icon inside the send control
- Horizontal rule below the chat when scrolling

### Generated SQL Panel

- Heading: `SQL Query Generated`
- SQL in a monospaced code block
- The code block has subtle horizontal and vertical padding
- Tabs below it:
  - `Response`
  - `Visualize`
  - `Data Table`
  - `Pin`
- SQL is copyable
- `Save` appears near the generated action area

## 7. Save Query Modal

Open a centered modal from `Save`.

Modal title: `Save Query`

Fields:

1. Query Name
   - Text input
2. Open Query
   - Open by URL or identifier
   - Compact label and input
3. Frequency Method
   - Dropdown or segmented control

Footer:

- Cancel
- `Save Query`

The modal has a dark elevated surface, `1px` border, and a subtle shadow.

## 8. DB Explorer

Title: `DB Explorer`

Subtitle:

```text
Browsing DERMACARE
```

Three-column layout:

```text
+----------------+-----------------------------+----------------+
| Tables         | Table name / schema         | Schema         |
| 6              |                             | Data Preview   |
| Filter tables  |                             |                |
+----------------+-----------------------------+----------------+
```

Left table list:

- Heading: `Tables`
- Badge showing table count
- Search field
- Selected table gets a white/light border and light-gray surface
- Table names are monospaced or semibold small text

Example tables:

- `symptoms`
- `users`
- `chats`
- `reports`
- `settings`
- `identifications`

Center:

- Selected table name
- Section switcher: `Schema` / `Data Preview`
- Loading state while data resolves
- Show a spinner and `Loading data...`

Right:

- Header: `Schema`
- Toggle: `Schema` / `Data Preview`
- Table preview after loading

## 9. Dashboards

Dashboard cards use white or very light surfaces for charts inside the dark workspace.

Visible metrics:

- `Known users` / total population
- `Phone number` / allergy count
- `Cumulative measurements`

Example metric cards:

```text
62.5%
Average allergy percentage

107
User count

5.6s
Average query latency

6.5%
Recent trend
```

Charts:

- Pink/magenta bar chart
- Green progress/donut chart
- Compact white card surfaces
- Small labels and legend
- No heavy gradients
- Use minimal grid lines

## 10. Schedules Page

Page title:

```text
TELEGRAM TEST - INTEGRATION STORE
Every Monday at 9 AM
```

Top actions:

- `Pause`
- `Delete`
- Back arrow

Two-column content:

### Left: Schedule Details

- Database
- CRON
- Action
- Status
- Created
- Last run
- `Run History`

Fields use small uppercase labels and blue/gray values.

Example:

```text
DATABASE
DERMACARE

CRON
0 9 * * 1

ACTION
Telegram

STATUS
Active

CREATED
5/25/2026
```

### Right: Query and Output

- Heading: `Query`
- Copy action
- Query code in a bordered code block
- Heading: `Live Output`
- Status: `running`
- Monospaced terminal-style log
- `Run History 3`
- `Refresh`

## 11. Trace and Monitoring Screens

Monitoring pages show timestamped conversation or execution cards.

Each trace row includes:

- Prompt/query text
- Timestamp
- SQL generation metrics
- Duration
- Execution count
- Output or response metadata

Trace card details:

- `SENTENCE`
- `SQL GENERATION`
- `QUERY`
- `DB EXECUTION`
- `RESPONSE GENERATION`
- `CLIENT VERIFIER`
- `DB EXECUTION`
- `QUERY VERB`
- `RESULT`

Use small values, compact padding, and a subtle bordered card.

## 12. User Feedback

When a response is generated, show a compact feedback toast near the conversation:

```text
Show the row counts for each table
Jun 1 09:53 PM
```

Feedback controls:

- Copy
- Thumbs up
- Thumbs down
- Speaker
- Circular user avatar

## 13. Interaction and Motion

- Page transitions are immediate or use very short fades
- Hover states add a subtle background change
- Selected sidebar and table rows use clear but restrained highlighting
- Loading states use a small circular spinner
- Modals fade/scale minimally
- Tooltips are compact and dark
- Dropdowns open directly below controls
- No large page animations
- Preserve layout dimensions during loading

## 14. Responsive Behavior

Target desktop at `1306 x 720` and larger.

- Preserve the fixed sidebar until narrower than approximately `900px`
- Collapse or hide descriptive text before hiding navigation icons
- Database cards remain in a grid until the available width requires one column
- Chat composer stays bottom-fixed in the workspace
- DB Explorer becomes stacked or horizontally scrollable on narrower screens
- Metrics and charts use a wrapping grid

## 15. Implementation Checklist

- [ ] Set the application shell to near-black navy
- [ ] Add a fixed 205px sidebar
- [ ] Recreate all sidebar section labels and icon spacing
- [ ] Build database-card selection with two-column desktop grid
- [ ] Add connection/loading state
- [ ] Build AI chat workspace with SQL, response, and prompt tabs
- [ ] Add bottom-fixed prompt composer
- [ ] Implement saved-query modal
- [ ] Build DB Explorer split panel
- [ ] Build dashboard cards and compact charts
- [ ] Build schedule detail and live-output screen
- [ ] Build compact trace/monitoring cards
- [ ] Match small text, thin borders, and 8px radii
- [ ] Keep motion restrained and productivity-focused
