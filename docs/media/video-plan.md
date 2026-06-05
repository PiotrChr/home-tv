# Home TV Overview Video Plan

This plan uses an audio-first workflow. Each narration section is generated as
its own clip, measured with `ffprobe`, and then the browser automation waits for
the matching amount of time while showing the relevant UI.

## Runtime Target

Target runtime: about 5 minutes 30 seconds.

The player, subtitles, add-to-list, and music queue sections intentionally get
extra time because those interactions read poorly when rushed.

## Sections

1. Dashboard and purpose
   - Show stats, storage, lists, resume, new movies, recent activity.
   - Explain the self-hosted Plex-like purpose.

2. Global search and discovery
   - Search local library and public discovery in the same dropdown.
   - Show the divider between owned and remote results.

3. Movie library and recap
   - Show poster grid and a movie recap screen.
   - Point out synopsis, ratings, metadata, play, add-to-list, recommend.

4. Playback, resume, and subtitles
   - Start playback and show the custom control bar.
   - Search subtitles with `en,pl`.
   - Show provider result metadata and download/select behavior.
   - Collapse or close playback so resume/mini-player behavior is visible.

5. Series and episodes
   - Show series grouped by show.
   - Open a series detail and show seasons, episode labels, episode actions.

6. Music, playlists, and queue
   - Show albums and playlists.
   - Open an album and play a track.
   - Show queue controls, shuffle/next, and queue search.

7. Catalog and lists
   - Show catalog sections and chips.
   - Apply a filter.
   - Show dedicated lists page and manage-list modal.

8. People, notifications, and settings
   - Show users, friend activity, recommendations, and a profile.
   - Show notification dropdown and full page.
   - Show the activity-sharing setting.

9. Admin operations
   - Show scan in the header, imports, and metrics.
   - Emphasize admin-only access.

10. Close
    - Return to dashboard.
    - Summarize the core loop: catalog, search, watch, listen, resume, organize,
      recommend, and operate.

## Capture Notes

- Record at 1920 by 1080 or higher.
- Use the live deployment at `https://hometv.home`.
- Use the existing `codex-capture` demo account.
- Save refreshed screenshots under `docs/media/screenshots/`.
- Save the final movie to `~/Downloads/home-tv-overview-2026-06-05-final.mp4`.
- Keep narration clips under `docs/media/narration/generated/`.
