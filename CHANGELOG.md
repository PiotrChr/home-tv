# Changelog

## Unreleased

- Added an opt-in Live TV section with M3U channel catalogs, search and
  source/category/country/language filters, live-player semantics, and HLS
  playback through the existing full-size and mini player.
- Added administrator settings for IPTV availability, guide caching, stream
  proxying, private-network access, source validation, 100+ public iptv-org
  presets, and custom HTTP(S) M3U sources.
- Added authenticated recursive HLS proxying, opaque nested-resource URLs,
  playlist size/channel limits, redirect validation, and private-host SSRF
  protection.
- Added IPTV parser, permission, configuration, filtering, privacy, and HLS
  manifest-rewrite tests.
- Enriched the worldwide IPTV preset with the companion country and language
  indexes so both filters remain available, and added a cached Live TV channel
  count to the sidebar.

## 1.0.0 - 2026-06-21

This release rolls the current `staging` branch into the first 1.0 release. It
is compared against `main` at `b0bcc28`.

### Highlights

- Added AI recommendations for movies, series, and music using user taste notes,
  history, lists, and section-specific library candidates.
- Added AI list creation and temporary music playlists with refinement before
  committing the generated list.
- Added admin metadata cleanup for noisy movie, series, and music labels,
  including per-title actions, batch endpoints, queued cleanup work, verbose
  logs, and post-cleanup metadata/artwork refresh.
- Added API tokens, Swagger/OpenAPI access, and MCP tools for list management,
  media preferences, AI recommendation, and admin movie-request review.
- Added a localized UI layer with English, Polish, German, French, Italian,
  Spanish, Chinese, and Japanese.

### Library And Catalog

- Scans now run in the background, expose progress, reject concurrent scan
  requests, and keep the existing catalog browsable until the new catalog is
  ready.
- Scan progress toasts now include progress bars and title counts during AI
  cleanup.
- Added stable album identities and album reconciliation so cleaned album labels
  do not split one album into duplicate cards.
- Added paginated media/series/album browsing with sorting controls and
  infinite-scroll loading.
- Added masonry-style catalog layout to reduce large gaps in filter sections.
- Added generated-art tracking so `Fix meta` can replace generated thumbnails
  with proper remote artwork when metadata is available.
- Added admin catalog JSON, paginated catalog, and catalog search endpoints for
  remote inspection and debugging.

### Playback

- Reworked playback controls to be smaller and more polished.
- Added keyboard playback controls with safer focus handling.
- Limited keyboard shortcuts to fullscreen playback or hover-over-player
  contexts.
- Added click-to-pause/resume and double-click fullscreen toggle behavior.
- Added next/previous controls for series, queues, albums, and lists.
- Added selectable audio tracks when media exposes multiple audio streams, with
  English preferred by default when available.
- Added direct media download actions from card and detail dropdown menus.

### Subtitles

- Moved subtitle search/download into a dedicated subtitle manager overlay.
- Shows downloaded and searchable subtitles with clearer metadata and selected
  state.
- Downloads activate immediately without needing to reopen or refresh the media.
- Added best-match scoring and provider/result ordering using media metadata,
  release hints, language, download counts, and trusted flags.
- Improved OpenSubtitles and SubDL handling, including better display for sparse
  provider metadata.

### Social, Requests, And Feedback

- Added avatars, profile settings, shared activity/taste privacy toggles, and
  profile-page taste display.
- Added friend activity, recommendations, notifications, and seen/handled
  notifications.
- Added public-search movie requests and an admin request queue where requests
  can be marked pending, added, handled, or reopened.
- Added user feedback submission from the top menu and an admin feedback page
  with unresolved/resolved views, preview dialogs, and handled notifications.

### Admin And API

- Added API token management in settings and bearer-token support for API,
  Swagger, and MCP clients.
- Added admin metrics, feedback, movie-request, import, catalog, and metadata
  cleanup pages.
- Added AI cleanup testing endpoints for single media items and batches.
- Added paginated catalog export/search endpoints for remote debugging.
- Added media IDs in detail views to make API/debug workflows easier.
- Updated Nomad rendering and Gitea deploy workflow to pass `AI_API_URL`,
  `AI_API_KEY`, and `AI_API_MODEL`; incomplete AI config now fails deployment
  early with a clear message.

### UI And Mobile

- Reworked settings into a denser two-column layout.
- Fixed modal scrollbar flicker by preserving scrollbar spacing while overlays
  are open.
- Polished media action dropdowns, made only one menu stay open at a time, and
  moved list/download/fix-meta actions into the dropdown.
- Fixed mobile card action menu stacking so open menus do not cover the sticky
  mobile header.
- Kept the mobile header avatar and account block stable when the sidebar is
  collapsed to icons.

### Fixed

- Fixed duplicate genre/tag rows in media detail.
- Fixed request-button sizing and missing request buttons in public search.
- Fixed login-screen flashes during auth refresh.
- Fixed subtitle dialog z-index and height issues.
- Fixed blank/oversized poster cards and image error handling.
- Fixed music album title cleanup for release noise such as catalog numbers,
  disc counts, codecs, release groups, and bracketed tags.
- Fixed album disappearance/splitting after individual metadata cleanup by using
  stable album IDs and album reconciliation.
- Fixed metadata cleanup detail panels refreshing shut while polling.
- Fixed AI API config naming to use `AI_API_KEY` only.

### Tests

- Added coverage for API tokens and MCP access.
- Added AI recommendation, AI list, AI metadata cleanup, generated-art
  replacement, album reconciliation, subtitle ranking, playback audio tracks,
  and social/profile/request workflows.
- Current suite: `91 passed`.
