# Simple AI Chat — UI Design & Structure Guide

Complete reference for the visual design system, page layouts, reusable components, interaction states, animations, and responsive behavior implemented in [`frontend/`](frontend/). Use this document to customize the UI or recreate the same design in another RAD-SDB chat client.

---

## 1. Visual Design System

The interface uses a warm, quiet, light editorial palette built around paper neutrals and muted sage green (`frontend/styles.css`).

### Color Tokens

| Role | Token / Value | Usage |
|---|---|---|
| Page background | `--paper: #fbfbfa` | Main chat canvas |
| Sidebar surface | `--sidebar: #f3f3f0` | Left conversation navigation rail |
| Settings page backdrop | `#f7f7f5` | Outer canvas behind settings card |
| Card / composer surface | `#ffffff` | Input composer, tables, settings card, expanded details |
| Subtle tinted surface | `#f5f7f2` / `#f8f9f6` | Notices, table toolbars, collapsed details, thinking bubble |
| Primary text | `--ink: #262722` | Headings, active text, composer input |
| Secondary text | `#363832` / `#495545` | Message content, table cells, strong labels |
| Muted text | `--muted: #898b84` | Section labels, captions, helper text |
| Hairline border | `--line: #e7e8e3` | Dividers, cards, table borders |
| Primary accent | `--accent: #6b7965` | Brand mark, send button, save button, active indicators |
| Primary accent hover | `--accent-dark: #4e5e49` | Hover/focus states, links |
| Soft accent tint | `--soft-green: #eef2ea` | Code chips, subtle highlights |
| Status: ready / success | `#355832` on `#edf5ea` | Connected pill, API ready dot (`#6b9c68`) |
| Status: error / missing | `#8c4536` on `#fbf0ed` | Error banner, missing API key pill, failed connection test |
| Code block (dark) | `#1f241f` (header `#282e28`) | SQL & JSON syntax containers with `#e8ede6` text |

### Typography

- **UI body font:** `"DM Sans", "Segoe UI", sans-serif`
- **Display / headings:** `Manrope, sans-serif` (brand mark title, welcome `h1`, settings `h1`)
- **Monospace (SQL, JSON, trace meta, inline code, timers):** `ui-monospace, SFMono-Regular, Consolas, monospace`
- **Numeric alignment:** `font-variant-numeric: tabular-nums` on KPI values, row numbers, and elapsed thinking timer.

---

## 2. Page Map & Overall Layout

There are **two pages**, both sharing [`frontend/styles.css`](frontend/styles.css):

1. **Chat Page** — [`frontend/index.html`](frontend/index.html) + [`frontend/app.js`](frontend/app.js) (`/`)
2. **Settings Page** — [`frontend/settings.html`](frontend/settings.html) + [`frontend/settings.js`](frontend/settings.js) (`/settings.html`)

### Chat Page Wireframe (Desktop)

```text
┌───────────────────┬─────────────────────────────────────────────────────────┐
│  [✳] Simple Chat  │                                 Settings   ● API ready  │ ← topbar (58px)
│                   ├─────────────────────────────────────────────────────────┤
│  [ + New chat ]   │                                                         │
│                   │      (Welcome state when conversation is empty)         │
│  YOUR CONVERSATIONS        ✳  A quiet place to think                        │
│  ┌──────────────┐ │           What's on your mind?                          │
│  │ how many...  │ │           [Setup notice — hidden once API is ready]     │
│  │ show tables  │ │                                                         │
│  └──────────────┘ │      (Active messages: max-width 960px, centered)       │
│                   │      [Y] You                                            │
│                   │          how many tables                                │
│                   │      [✳] Assistant                                      │
│                   │          Total Tables: 467.                             │
│                   │          ┌───────────────┐                              │
│                   │          │ TOTAL TABLES  │  ← KPI metric card           │
│                   │          │ 467           │                              │
│                   │          └───────────────┘                              │
│                   │          ┌──────────────────────────────────────────┐   │
│                   │          │ Table (count / filter / CSV copy)        │   │
│                   │          └──────────────────────────────────────────┘   │
│                   │          ▸ SQL Query                       read-only    │
│                   │          ▸ Structured Output         metric · 1 row     │
│                   │          ▸ Execution Trace      ollama / qwen3:4b · 6s  │
│                   │                                                         │
│                   ├─────────────────────────────────────────────────────────┤
│                   │   [ Service error banner (hidden unless error) ]        │
│                   │   ┌───────────────────────────────────────────────┬───┐ │
│  ● Private        │   │ Message Simple Chat…                          │ ↑ │ │ ← composer (680px)
│    workspace      │   └───────────────────────────────────────────────┴───┘ │
└───────────────────┴─────────────────────────────────────────────────────────┘
     sidebar (260px)                         main-panel (flex: 1)
```

### Component Hierarchy

```mermaid
flowchart TD
    Shell[".app-shell"]
    Shell --> Sidebar[".sidebar (260px)"]
    Shell --> Main[".main-panel (flex: 1)"]
    Shell --> Scrim[".sidebar-scrim (mobile)"]

    Sidebar --> STop[".sidebar-top (.brand, #new-chat)"]
    Sidebar --> ConvSec[".conversation-section (#conversation-list)"]
    Sidebar --> SFoot[".sidebar-footer"]

    Main --> Topbar[".topbar (Settings link, #assistant-status)"]
    Main --> ChatArea[".chat-area (max 960px)"]
    Main --> ComposerWrap[".composer-wrap (max 680px)"]

    ChatArea --> Welcome["#welcome (#setup-notice)"]
    ChatArea --> MsgList["#message-list"]
    MsgList --> UserMsg[".message.user"]
    MsgList --> AsstMsg[".message.assistant (.assistant-rich-content)"]
    MsgList --> ThinkMsg[".message.assistant.thinking (.thinking-bubble)"]

    ComposerWrap --> Err["#service-error"]
    ComposerWrap --> Form["#composer (#message-input, #send-button)"]
```

---

## 3. Structured Assistant Message Design

`renderAssistantContent()` in [`frontend/app.js`](frontend/app.js) converts RAD-SDB's Markdown response into clean, safe DOM components (**no `innerHTML`**).

| Section from RAD-SDB | Component Class | Default State | Features |
|---|---|---|---|
| Summary paragraph | `.md-paragraph` | Visible | Bold (`**`), italic (`_`/`*`), inline code (`` ` ``) |
| Metric JSON (`kind: "metric"`) | `.metric-card` | Visible (below summary) | KPI label, bold tabular numeral, column subtitle |
| `**Table**` pipe table | `.data-table-card` | Visible | Sticky header, `360px` scroll viewport, row `#` column, **CSV** copy button, live **search/filter** input (shown when > 10 rows) |
| `**SQL**` fenced block | `.structured-details` + `.code-card` | Collapsed | Summary label `SQL Query` + `read-only` meta, dark SQL block, **Copy** button |
| `**Structured Output**` JSON | `.structured-details` + `.code-card` | Collapsed | Summary label `Structured Output` + `kind · N rows` meta, dark JSON block, **Copy** button |
| `**Trace**` bullet list | `.structured-details` + `.md-list` | Collapsed | Summary label `Execution Trace` + `provider / model · latency` meta, nested bullet steps |
| Any other heading/code/list | `.md-heading`, `.code-card`, `.md-list` | Visible | Consistent typography and copy button for code blocks |

### Why Details Are Collapsed by Default
Keeping SQL, raw JSON, and execution traces collapsed inside accessible `<details>` elements keeps normal chat replies crisp and readable, while giving developers one-click access to debug queries, AST checks, and timings.

---

## 4. Thinking Animation & Live Feedback

Implemented via `showThinkingIndicator()` in [`frontend/app.js`](frontend/app.js) and keyframes in [`frontend/styles.css`](frontend/styles.css):

- **Optimistic send:** The user's message appears immediately on submit, the composer clears, and the page scrolls to the bottom.
- **Thinking bubble (`.message.thinking`):**
  - Avatar (`✳`) pulses softly using `@keyframes avatarPulse` (`1.6s ease-in-out infinite`).
  - Three dots bounce in sequence using `@keyframes dotBounce` (`1.25s`, staggered `0s / 0.18s / 0.36s`).
  - Live elapsed timer (`.thinking-timer`) ticks every `100ms` (`0.0s`, `1.2s`, `4.8s`…) so slow local models clearly show progress.
- **Transition to reply:**
  - **Streaming (`stream: true`):** Thinking stays visible until the first SSE `delta` chunk arrives, then transitions smoothly into live streamed text, and renders the full structured cards/table when `done` arrives.
  - **Non-streaming (`stream: false`):** Thinking stays visible until JSON returns, then swaps directly to the structured message.
- **Error rollback:** Removes the thinking bubble and unsaved optimistic user message, restores the user's draft text back into the composer, and displays `#service-error`.
- **Reduced motion:** `@media (prefers-reduced-motion: reduce)` disables pulsing and bouncing animations cleanly.

---

## 5. Settings Page Structure (`/settings.html`)

Single centered card (`max-width: 680px`) with header navigation (`Simple Chat` brand link + `Back to chat`), grouped `<fieldset>` sections, action bar, and credential guide:

1. **API Configuration**
   - `RAD-SDB API Base URL` (`#api-base-url`)
   - `Chat Completions Endpoint` (`#chat-completions-endpoint`) + live effective URL preview (`#request-url-preview`)
   - `Model Name` (`#model`)
   - `RAD Project API Key` (`#api-key`, `type="password"`) + status pill (`#api-key-status`: `Configured (saved)` / `Configured (.env)` / `Not configured`) + masked indicator
   - Checkbox to clear saved database key (`#clear-api-key`)
2. **Conversation Configuration**
   - `Session ID Mode` (`#session-id-mode`: `Automatic` vs `Custom`)
   - `Model Session ID` (`#session-id`, disabled in `Automatic` mode; supports `{conversation_id}` template in `Custom` mode)
   - `User ID` (`#user-id`)
3. **Request Configuration**
   - `Enable streaming responses` checkbox (`#stream`)
   - `Request Timeout` (`#request-timeout`, `5–300` seconds)
   - `Additional Request Parameters` JSON textarea (`#extra-params`)
4. **Action Bar & Feedback**
   - `Save settings` (primary green button)
   - `Test connection` (outlined secondary button)
   - `Cancel` (ghost button — discards unsaved edits and restores last saved snapshot)
   - `#settings-feedback` (inline validation/save status)
   - `#connection-result` (success/error banner with HTTP status and latency in ms)
5. **Credential Notice (`.key-notice`)**
   - Explains External RAD Project API Key vs RAD-SDB admin credentials vs AI provider keys.

---

## 6. UI States Reference

| State | Where | Behavior |
|---|---|---|
| API ready | Topbar `#assistant-status` | Green dot + `API ready (<model>[ · stream])`; `#setup-notice` hidden |
| API setup needed | Topbar + `#welcome` | Neutral dot + `API setup needed`; `#setup-notice` visible linking to `/settings.html` |
| API unavailable | Topbar | Neutral dot + `API unavailable`; `#setup-notice` visible |
| No conversation selected | Composer | Textarea and send button disabled until user clicks `+ New chat` |
| Request in flight | Composer + Message list | Inputs disabled, `+ New chat` disabled, thinking bubble + timer active |
| Hidden banners | `.setup-notice`, `.connection-result`, `.service-error` | Explicit `[hidden] { display: none; }` overrides prevent flex display leaks |

---

## 7. Responsive Breakpoints

- **Desktop (`> 700px`):** Fixed `260px` left sidebar + fluid main panel (`chat-area` up to `960px`, `composer-wrap` up to `680px`).
- **Tablet / Mobile (`≤ 700px`):**
  - Sidebar turns into a slide-in drawer (`transform: translateX(-105%)` → `translateX(0)` when `.open`).
  - Backdrop overlay (`.sidebar-scrim.visible`) closes the drawer on tap.
  - Topbar reveals hamburger button (`#open-sidebar`) and compact `.mobile-brand`.
  - Composer respects iOS safe area (`env(safe-area-inset-bottom)`).
- **Small Mobile (`≤ 400px`):** Tighter status text, welcome copy, and notice padding.

---

## 8. Accessibility & Safety Patterns

- **XSS-safe rendering:** All user messages, assistant prose, table cells, SQL, JSON, and trace steps are inserted with `textContent` / DOM nodes (zero `innerHTML`).
- **ARIA & semantics:** `aria-live="polite"` on message list, thinking indicator, settings feedback, and connection test result; `role="alert"` on `#service-error`; `role="list"` / `listitem` on conversations; `.sr-only` label for composer textarea; proper `<fieldset>` / `<legend>` grouping in Settings.
- **Keyboard support:** `Enter` sends message, `Shift+Enter` inserts newline, `<details>`/`<summary>` toggle cleanly via keyboard.
- **Motion sensitivity:** Animations respect `prefers-reduced-motion: reduce`.
- **Secret hygiene:** Password input (`autocomplete="new-password"`) clears immediately after save and is never written to browser storage.

---

## 9. Reusing This Design in Another Chat Client

To match this UI cleanly in React, Vue, Svelte, or plain HTML/JS:
1. Copy the CSS custom properties and component styles from [`frontend/styles.css`](frontend/styles.css).
2. Port the block parser (`parseBlocks`) and renderer (`renderAssistantContent`) from [`frontend/app.js`](frontend/app.js) — keeping safe text rendering (`textContent` or framework escaping, never raw HTML injection).
3. Keep `SQL`, `Structured Output`, and `Trace` collapsed by default while keeping the summary, KPI metric card, and filterable data table visible.
4. Keep the optimistic user bubble + animated thinking indicator with elapsed timer for local LLM latency.
5. Keep secret API keys strictly in backend forms/storage—never in browser `localStorage`.
