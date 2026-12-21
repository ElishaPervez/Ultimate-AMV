# Changelog

All notable changes to Ultimate AMV are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

## [0.18.0] : 2026-12-22

### Added
- Added Character Search. Pick a character from a batch of episodes and it finds every scene they appear in. It runs on your own PC, and nothing is uploaded unless you choose the Gemini option below.
- Character Search can also search with Google's Gemini, if you switch it on and add your own Gemini API key in Settings. It takes characters and typed words, such as "close-up of eyes", up to 6 in one search (at most 4 of them characters). It sends video from the episodes you tick to Google, along with your character pictures and words. On a free key, Google may use what you send to improve its products, and people may review it. You see which part it is at, and you can cancel at any time and keep the answers so far.
- Character Search shows a gallery of the faces it found so you can pick the right character, scene cards with previews, and filters to narrow the results.
- Scenes you find in Character Search export through the same export as Scene Splitter.
- Character Search has its own card on the Home page.
- Added a "Repair graphics card engine" button in Settings > AI Engine. The engine check at startup offers the same repair. It downloads about 333 MB, and you don't need to restart.

### Changed
- The graphics card engine is now locked to one version that is known to work. On some PCs the wrong version had been installed, and vocal separation and BG Remover were quietly running on the processor instead of the graphics card. The app now spots this and offers the repair.
- If the graphics card engine fails to load, the rest of that session uses the processor right away instead of trying again on every job. BG Remover checks the graphics card again after a repair.
- First launch now downloads about 271 MB of tools instead of about 372 MB.
- Setup screens show clearer download sizes: about 270 MB of tools on first launch, about 3.3 GB for the graphics card engine and about 330 MB for the processor engine, counted only for what is still missing.
- Scene Splitter's scene player and export settings are now shared with Character Search. Export settings are remembered separately for each page, and opening a Scene Splitter project makes its export settings the remembered ones.
- When a graphics card export format can't be used, Scene Splitter picks the matching processor format or ProRes LT instead, never Lossless cut.
- Added credits for the character recognition and detection models, and the installed app now includes the Practical-RIFE license used by Frame Interpolation.

### Fixed
- Fixed vocal separation failing to start.
- Fixed Kim Vocal 2 naming both of its output files as vocals, so the instrumental overwrote the vocals. You now get a vocal file and an instrumental file.
- The progress line now says correctly whether vocal separation runs on the graphics card or the processor.

### Removed
- Removed NeLux, a graphics card video decoder the app no longer needs. Existing installs keep their files.

## [0.17.0] : 2026-10-30

### Changed
- Scene Splitter gets from loading a new episode to a playing preview grid much sooner. With an NVIDIA GPU it now takes under a minute (about 45 to 50 seconds) instead of 1 to 1.5 minutes; on BD rips (10-bit HEVC) about 48 seconds instead of about 1.5 minutes. CPU-only PCs save about 15 seconds. The preview files keep their sound.
- GPU scene detection now finds the same scenes every time you scan the same episode. Some cuts may land one frame differently than in 0.16.0, toward the correct frame, and 10-bit HEVC episodes can show a few extra cuts that 0.16.0 missed.
- GPU scene detection of 10-bit HEVC episodes (most BD rips) is much faster: about 30 seconds per episode instead of about 45. 720p H.264 episodes take a few seconds longer on GPU than before.
- CPU scene detection is slightly faster and uses far less memory.
- Scrolling the Scene Splitter grid is smoother on slower PCs.
- Merged exports are now named with the next free number, like single exports (for example 5.mp4), instead of joining the source clip numbers into names like "905+906+907+908".
- Lossless merges are about twice as fast, because each clip is now cut from the source once instead of twice.
- Smart cut is much faster on clips where it used to quietly re-encode the whole clip. It now re-encodes only the first and last few frames and copies the rest untouched.
- The export menu and README now describe smart cut as re-encoding only the first and last few frames and copying the rest untouched.

### Fixed
- Fixed scene detection hanging forever on damaged episode files.
- Fixed GPU scene detection hanging forever when the GPU video decoder froze. The frozen decoder is now stopped after 60 seconds and the episode is finished in software. Pressing Cancel also stops it, where before it kept running in the background until the app was closed.
- Fixed every remaining episode in a GPU scan failing after one GPU error. The episode that hit the error still fails, but the next ones (and a retry) now scan normally.
- Fixed short silent gaps and sound slowly drifting out of sync at the joins of merged exports, in re-encode, lossless and smart cut modes.
- Fixed smart cut exports not ending on the last frame you picked. They now end on exactly that frame.
- Fixed smart cut of MKV sources exporting the wrong footage or running very slowly.
- Fixed smart cut producing corrupted frames on H.264 sources whose keyframes depend on earlier frames (open GOP). When the copied part cannot start cleanly, the whole clip is re-encoded instead.
- Fixed smart cut dropping a frame from phone recordings and other sources with a coarse 1/600 s clock. Every frame is now kept.
- Fixed smart cut MP4 merges coming out the wrong length.
- Fixed a frame flashing for 1 ms or showing twice where the re-encoded opening of a smart cut meets the copied part.
- Fixed re-encoded exports, merges and the merged preview stopping a frame early or late. They now stop on the exact last frame of the clip, the same frame smart cut ends on.
- Fixed merges of variable frame rate sources dropping frames when exported as MKV. MP4 exports of variable frame rate sources are still converted to a constant frame rate and can still drop frames.
- Fixed a cancelled or failed export leaving a half-written numbered file behind.

## [0.16.0] : 2026-10-17

### Added
- Added optional Scene Splitter project files (.umv). Turn on "Project file sync (.umv)" in Settings to save your cuts, merges, and export settings to a small project file and reopen them later or on another PC, without moving the video files.
- Opening a .umv project by double-clicking it or dropping it on the Scene Splitter loads it straight into the panel.
- When a project's videos are not where they were saved, a relink window lets you point the project at their new location.
- Added the Edit Audios category to Tsukyio Vault.

### Changed
- Merged exports and merged previews now jump straight to each clip instead of reading the source from the start. Merging scenes from late in a long movie takes seconds instead of minutes, with the same frames as before.
- The export progress bar no longer freezes during a merge, and shows when the export is seeking to the next clip.
- Tsukyio Vault home tiles now name what each category holds, for example "1,234 Raw Clips" or "56 Vocals".
- Removed the Credits category from Tsukyio Vault.

### Fixed
- Fixed the Video Conversion density box cutting off the last digit of four-digit values, so 1040 no longer reads as 104.
- Fixed the up and down arrows covering the number in the Video Conversion density box and the Scene Splitter bitrate box.
- Fixed the Video Conversion preset description being cut off; it now wraps so you can read all of it.
- Fixed the BG Remover comparison controls and timecode running off the panel in narrow windows, and the layout toggle labels breaking across lines.
- Fixed the BG Remover original preview staying black with no message for files the preview cannot show, such as ProRes MOV files with audio. It now says the format has no preview.
- Scene Splitter tiles show a loading spinner instead of a black box while their preview is loading.
- Fixed the same episode being listed twice in a project exported from a mapped network drive.
- Fixed a double-clicked project reloading over your work when a scan or export started or stopped.
- Fixed a stopped scan showing an error or a convert prompt over a project you just imported.

## [0.15.2] : 2026-09-05

### Added
- Added browser-based Tsukyio account sign-in. Settings shows the device code, opens Tsukyio for approval, lets you copy or cancel the code, and displays the connected username and plan.
- Added Tsukyio account controls for disconnecting, showing session status, and renewing access automatically.

### Changed
- Tsukyio Vault uses the signed-in account when available, while the manual API key field remains available for legacy and custom setups.
- Vault searches, category counts, thumbnails, and downloads now follow the active account and clear when the account changes.

### Fixed
- Fixed cancelled, expired, declined, or interrupted sign-ins leaving stale account state or allowing an older login to overwrite a newer one.
- Fixed saved Tsukyio sessions across app restarts and concurrent requests so a refresh token is rotated only once.
- Fixed OAuth and profile failures being shown as readable messages, including a placeholder when the account photo cannot load.
- Fixed the statistics permission being dropped during device authorization and unsaved sign-ins being reported as connected.

## [0.15.1] : 2026-08-27

### Changed
- Scene Splitter preview playback now follows the measured visible grid, so changing columns, resizing the window, and switching preview modes keeps the tiles aligned and responsive.
- Preview work is now limited to the clips that need it, while fast scrolling avoids starting new decoders until the grid settles.
- Scene detection, proxy previews, and conversion now report progress separately, so a later run is not overwritten by stale progress from an earlier run.

### Fixed
- Exported clips no longer retain source chapter and timed-text timelines that made the player scrubber show the full episode after the media had ended.
- Replacing a source or starting a new extraction no longer lets late results from the previous run change the current clip grid.

## [0.15.0] : 2026-08-04

### Added
- Added Frame Interpolation: generate the in-between frames of a clip to raise its frame rate, with 2x/3x/4x multipliers or a target frame rate you type in. A separate slow-motion mode goes up to 64x and stretches the clip out instead of speeding the playback, so the action plays back slowed down rather than smoother at the same length. You choose the output format, and you can queue several clips and leave them to run.
- Added a one-click hand-off from the clip grid: send everything you just exported straight into interpolation as a single batch instead of adding clips one at a time.
- Added Dead Frame Remover: finds frames that are duplicates of the one before them, which anime is full of, and drops them. A sensitivity dial controls how aggressively it judges two frames to be the same, a filmstrip under the dial shows you which frames are about to be cut so you can see the effect before committing, and clips can be queued and exported as a batch.
- Dead Frame Remover can re-time what survives to a frame rate you pick, so removing duplicates leaves you with a clip that plays at a normal speed instead of a shorter, faster one.
- Added a Smart cut export preset: cuts clips without re-encoding them, so the export is close to instant and the picture is bit-for-bit identical to your source. Cuts still land on the exact frame you chose.
- Added Quality, VBR and CBR rate control to every clip export preset that supports it, so you can trade file size against quality per export. The setting is kept when an NVIDIA export falls back to the processor.
- Added a playback speed control for the clip grid previews, adjustable from 0.25x to 4x and applied live without restarting the previews you are watching.

### Changed
- The Home tab is now laid out as the four stages of an edit (get footage, find your cuts, clean up, prep for your editor) instead of a flat menu. All nine tools appear, including Frame Interpolation and Dead Frame Remover, which were missing before, and cards are sized to their contents rather than stretched to fill the row.
- Home gained a status rail that tells you what will do the work before you start it, whether fast export encoding is available, and whether a required tool is missing. It also reopens the last tool you used and lists your recent downloads, which you can click to reveal on disk.
- Setting up or switching between processor and graphics-card mode is dramatically faster. Swapping the graphics-card build of PyTorch for the processor one takes roughly 6 seconds instead of 82. Switching back no longer reinstalls the entire audio engine to recover one file, and the checks the setup screen runs now happen at the same time instead of one after another.
- Smart cut now keeps your source's format instead of always saving as MKV: an MP4 episode gives you MP4 clips, which import straight into Premiere, After Effects and DaVinci with no conversion step. MKV and other sources are unchanged, because they can hold audio an MP4 cannot.
- HEVC clips saved as MP4 are now labelled so QuickTime and Final Cut will open them.
- The minimum window size is now 1080x675, so no panel can be squeezed into an unusable layout.

### Fixed
- Fixed the app opening on the first-run setup wizard even though setup had been finished long ago. An interrupted switch between processor and graphics-card mode could leave a package on disk with the file describing it deleted, which crashed the check the app runs at startup; the app then assumed setup had never happened. Those damaged leftovers are now cleaned up and reinstalled instead of being skipped forever as though the package were fine.
- Fixed a failed setup showing a wall of raw machine output instead of a readable sentence explaining what went wrong.
- Fixed the setup log vanishing the moment an install failed, which took away the only record of what broke. It now stays on screen beneath the error, and a long message scrolls in place and can be selected and copied.
- Fixed vocal and instrumental separation breaking after switching between processor and graphics-card mode, and fixed the switch replacing the tested PyTorch build with the wrong one.
- Fixed setup dying outright when the faster installer misbehaved; it now falls back to the slower one and finishes.
- Fixed Dead Frame Remover previews staying black on source formats the preview could not play.
- Fixed background removal and the clip tools failing to start on some installs by launching them through the same verified Python the rest of the app uses.
- Fixed the built-in streaming browser drifting out of alignment with its frame when the interface zoom was not 100%.
- Fixed a set of Smart cut correctness problems found in review, covering clip timing, merging clips that were not compatible, cancelling an export part-way, and leftover temporary files.

## [0.14.0] : 2026-07-17

### Changed
- Audio setup and extraction now verify the numerical processing code Python actually loads, repair the tested NumPy 2.4.4 and Numba 0.65.1 pair automatically, and remove stale package records left by earlier updates.
- Release builds now stop before publishing if the bundled numerical processing code is not the verified version.

### Fixed
- Fixed vocal and instrumental extraction failing immediately after an app update because the installer could replace a compatible NumPy version with one that Numba refused to load.
- When separation fails before producing stems, the app now reports the underlying processing error instead of replacing it with the generic message "Separation produced no output files."

## [0.13.3] : 2026-07-17

### Added
- Added direct H.264 10-bit export with three rate modes: Quality keeps visual quality consistent, VBR targets an average bitrate, and CBR keeps output at the selected bitrate. VBR and CBR accept any positive Mbps value without an artificial upper limit.
- Added a visible, draggable scrollbar at the outer edge of the clip grid so long scene lists can be navigated precisely.

### Changed
- Dragging the clip grid now carries momentum after release and slows smoothly, while a new drag or mouse-wheel input stops it immediately.

### Fixed
- Fixed scene previews staying black after resizing the window until the user hovered them, switched columns, or restored the old window size. Newly visible scenes now load as soon as the layout settles.
- Fixed the installed app repeatedly reporting missing GPU AI files after Repair. The check now validates the actual bundled runtime in the correct load order and shared-library location.

## [0.13.2] : 2026-06-17

### Fixed
- Fixed clip detection and previews failing with a "can't read this file" error on 10-bit footage in GPU mode. 10-bit sources now decode correctly on the GPU from detection through preview.
- Fixed the Scene Splitter snapping back to the top of your clips whenever you changed the column count. Your place is now kept, so the clip you were looking at stays in view.

### Changed
- Clip tiles now show just the scene number (for example "Scene 127") instead of the full, often very long, source filename. If you load more than one episode at once, a short episode tag (for example "S01E01") is shown so you can still tell which episode each clip belongs to.

## [0.13.1] : 2026-06-15

### Fixed
- Fixed a Scene Splitter layout glitch where setting the column count to 1 and then back to a wider grid left a large empty "deadzone" below your clips. The grid now re-measures on every column change, so the gap no longer appears and you no longer have to minimize and reopen the app to clear it.

## [0.13.0] : 2026-06-15

### Added
- Integrated the Tsukyio asset vault. Browse, preview, and pull editing assets straight into your project.
- Background remover. Automatically cut characters out of videos and images with a clean transparent background.
- Featherlight previews for lighter, faster scene previews.

### Changed
- Significantly improved GUI, with a new home screen, grouped sidebar, custom color picker, and better readability over wallpapers.
- Faster, more reliable clip extraction, merging, and previews.
- Smarter downloads, with real quality labels and a steady speed readout.

### Fixed
- Fixed first-time setup so the app installs and launches reliably for everyone.

## [0.12.0] : 2026-05-22

### Added
- **AnimeSuge replaces AniKai as the default downloader provider.**
  AniKai's servers shut down so the provider was retired. AnimeSuge
  (`https://animesuge.cz`) takes its place with full identity
  detection: the URL extractor reads `/anime/<slug>/ep-N` and the
  HTML `<title>` parser splits on the LAST occurrence of "episode"
  so titles that themselves contain the word still parse correctly.
- **Per-site Referer detection for the Custom URL downloader.** The
  in-app browser now sniffs the player iframe's origin (paths with
  `/stream/`, `/embed/`, `/player/`, `/play/`, `/watch/` on a non-page,
  non-telemetry host) and attaches it to the captured stream so yt-dlp
  passes the CDN's hot-link check. Fixes the 403 Forbidden wall that
  was hitting mewstream, megaplay, and other CDNs.
- **yt-dlp impersonation on the anime path.** Anime-flow yt-dlp calls
  (stream inspection + download) now pass `--impersonate
  Chrome-116:Windows-10` so they clear Cloudflare's anti-bot wall.
  The YouTube path is unchanged.
- **Confirm-download modal opens on every Download click.** Detected
  anime title, episode number, and save directory are pre-filled and
  editable. Previously the modal only opened when detection missed;
  now you get to review or correct the values for every download. The
  default save path is always shown so it's clear where the file will
  land if you don't pick a custom folder.
- **Pre-flight legibility warning in the background customizer.** When
  you open the Customize background modal, a red banner appears at the
  top reading "Bright wallpapers can wash out fine text and buttons.
  If the UI gets hard to read, raise the Dim slider, add some Blur,
  or pick a darker image." The text types in over ~5 seconds; on the
  right, a lock pill counts down 10s → 1s and then morphs into an
  enabled checkmark you click to dismiss. Controls under the warning
  are dimmed and locked until you acknowledge it.
- **Clip select controls.** PR #6 from moongetsu landed real
  keyboard/mouse selection: ctrl+click toggles a clip's selection.
  The earlier double-click-to-select trigger and 250 ms click delay
  were removed, so the grid feels immediate. Selected clips off
  screen get a Jump pill that scrolls them into view, and hover
  autoplayers stop running when the tile leaves the viewport so a
  long episode no longer spins the CPU on previews you can't see.
- **Content-fingerprint scene cache.** The clip extractor's scene
  cache is now keyed by a content fingerprint instead of the file
  path, so renaming or moving a video keeps the cached scene cuts
  intact instead of forcing a re-scan.
- **Discord invite button** in Settings → Theme & Social.
- **Themed FPS Dropdown** in the background customizer's Live
  wallpaper tab, replacing the native `<select>` so the picker
  matches the rest of the app's UI instead of looking like a debug
  element.
- **Diagnostic firehose log** (`browser.media.request.full`) records
  every WebView2 request seen by the sniffer. The log is written on
  a background thread with a 5000-URL dedup set so the WebView2
  callback never blocks on disk I/O. Used for site-specific debugging
  on Custom URL downloads.

### Changed
- **Background customizer zoom/pan rewritten to use CSS translate.**
  Big images pan smoothly instead of jittering as the browser
  reflowed `background-position`. Action-bar buttons (Replace,
  Remove, Reset, Cancel, Apply) were also made uniform in size and
  style.
- **Conversion panel layout tightened.** The action info (kicker +
  description) was merged into the source card, and the run card on
  the right shrunk to just its title block and the Start/Cancel
  button so the layout doesn't feel front-heavy.
- **Sniffer media-kind detection tightened.** A telemetry-host
  blocklist (`jwpltx.com`, `googletagmanager.com`, etc.) plus a
  static-asset extension filter (`.gif`, `.css`, `.js`, with
  `.html`/`.htm` exempted as embed documents) means JWPlayer
  `ping.gif` pings whose URLs embed `.m3u8` in a query parameter no
  longer leak through as fake "Captured playback stream" candidates.
  This was the bug that started the whole investigation.
- **Default wallpaper Blur is now 5px.** Out of the box a freshly
  applied wallpaper looks softer and is easier to read text on,
  without dimming.
- **Muted labels get a text-shadow halo under `has-app-bg`.** Section
  kickers, breadcrumbs, helper copy, and other low-contrast text get
  a subtle dark drop-shadow when a wallpaper is active. Invisible on
  dark wallpapers; rescues legibility on bright ones with no impact
  on layout.

### Fixed
- **Clip extractor click feedback feels snappy** instead of laggy
  thanks to the removed 250 ms click delay (see Added above).
- **AnimeSuge URLs detect the anime title** instead of returning
  the literal word "Anime". `inferAnikaiTitle` now recognises both
  `/watch/` (AniKai/AniWaves) and `/anime/` (AnimeSuge) URL
  segments and rejects generic keyword fallbacks like "anime",
  "watch", "browse", "search", "home".
- **AnimeSuge identity requests scoped correctly.**
  `is_anikai_identity_request` now requires BOTH `/anime/` and
  (`/ep-` or `/ep/`) for AnimeSuge URLs, so unrelated requests with
  `/ep-` in the path don't get misclassified as identity probes.

### Removed
- **AniKai default preset.** Servers shut down; replaced by
  AnimeSuge (see Added above).
- **Per-widget scrim layers** behind downloader mode tabs, queue
  panel, clip extractor rail, settings cards, and conversion cards
  (the three commits 694e1e2, 5ff8fe7, 7901397). They solved
  legibility on bright wallpapers at the cost of covering the
  wallpaper itself. Replaced by the pre-flight legibility warning
  (see Added) plus the existing text-shadow halo, which keep the
  wallpaper visible and let the user decide how much Dim/Blur to
  apply.
- **Forced Dim=10 / Blur=5 slider floors** and the mid-cycle
  auto-luminance recommendation. Both were experimented with and
  reverted; the only floor left is the new Blur default of 5px,
  which the user can still drag to 0.

## [0.11.0] : 2026-05-20

### Added
- **Live wallpaper.** Background customizer in Settings can now
  take a video file (mp4 / webm / mkv) instead of just an image,
  and the app will loop it as the desktop wallpaper layer behind
  every panel. The video is muted, plays at low priority, and
  pauses when the app window is minimized so it does not chew
  battery in the background.
- **Hover-to-play clip previews.** Hovering a clip tile in the
  Clip Hunting grid now plays the scene's audio-less preview
  inline without opening the modal, so you can scan a long
  episode without clicking each tile. Off by default : opt in
  from Settings → Clip Hunting. Setting persists across restarts.
- **Settings tabs.** The Settings panel got reorganized into
  per-feature tabs (Appearance, Background, Clip Hunting, Vocal
  Extraction, Downloader, Discord, Updates) so it stops being a
  single scrolling page. A single Save button at the bottom
  commits every change at once : no per-section saves, no
  immediate-save toggles.
- **Confirmation modals for destructive actions.** Clearing the
  clip preview cache, wiping the download history, and the new
  "wipe everything" full-cache reset all prompt for confirmation
  before running, with a one-line summary of what is about to be
  deleted.
- **Logs tab rebuild.** The Logs page now has a stats bar at the
  top with counts for Info / Warn / Error (click any of them to
  filter), a search bar, a category dropdown (clip, audio,
  downloader, etc.), and an Export button that opens a native
  Save As dialog and writes the currently-filtered lines to a
  .txt file with an auto-generated filename like
  `[Ultimate AMV] Error Logs (2026-05-20 19-20-15).txt`.
  Individual log lines with details are collapsible.
- **Floating pill for export progress.** The clip export modal
  can now minimize to a small floating pill in the corner of the
  window so the app stays usable while a long export runs.
  Clicking the pill restores the full modal.
- **AniWaves provider + Custom URL option.** The anime browser
  provider selector got reworked into a styled dropdown with
  AniWaves as an additional source and a "Custom URL" entry that
  unlocks the address bar so you can point it at an arbitrary
  site.
- **Custom dropdown component** used by the new anime provider
  selector, the Settings selectors, and the new Logs category
  filter. Keyboard navigation, search inside the menu, and
  accessibility roles match the rest of the app.

### Changed
- **Scene preview modal opens in ~500ms instead of 5 to 10
  seconds.** Three stacked changes : ffmpeg now seeks with a
  coarse pre-input `-ss` (keyframe jump) plus a precise
  post-input `-ss` (frame-accurate cut), instead of walking the
  whole file from t=0; ffmpeg gets warmed up on app launch so
  the first click of every session no longer pays a 1 to 2
  second cold-start tax; and the animated WebP thumbnail is
  shown as a darkened poster behind the spinner while the mp4
  renders, so the click feels instant even on slow paths.
- **Custom app-wide scrollbar.** Replaces the default Windows
  scrollbar that used to bleed through the dark theme. Matches
  the accent color and tucks out of the way when not hovered.
- **Mode-switcher auto-collapses with a single tab.** Tools that
  only have one mode (no CPU/GPU switcher, no second tab) no
  longer render an empty tab strip above the panel.
- **CSS split into per-feature files.** The 6800-line
  `styles.css` was broken up into eight files (base, shell,
  components, modals, audio, clips, downloader, anime) which
  cuts dev-tool load time and stops large diffs from touching
  unrelated styling.
- **Rust backend split into per-feature modules.** `lib.rs` was
  decomposed into `clips.rs`, `downloads.rs`, `preview.rs`,
  `video_cmds.rs`, `tools.rs`, etc. No user-visible behavior
  change : same commands, same logs, just easier to navigate
  and fewer merge conflicts when multiple changes land at once.

### Fixed
- **Non-ASCII filenames no longer crash the Python backend.**
  Files with Japanese characters, full-width brackets `【】`,
  curly quotes, em-dashes in titles, and similar would crash
  clip extraction and audio extraction with `UnicodeDecodeError`
  on Windows. The Rust shell now sets `PYTHONUTF8=1` and
  `PYTHONIOENCODING=utf-8` on every Python sidecar it spawns,
  and `audio_cli.py` / `clip_cli.py` reconfigure stdin/stdout/
  stderr to UTF-8 at startup as a belt-and-suspenders.
- **Hover-to-play preview defaults to off.** The first build
  that shipped hover-to-play had it on by default and the
  scrubbing motion across a grid of clips was distracting on
  long episodes. New default is off; existing users with it
  explicitly enabled keep their setting.
- **Cancel flow shows a clearer message.** Cancelling a clip
  extraction mid-run used to leave the panel sitting on
  "Working..." with no acknowledgement that anything happened.
  It now shows "Cancelled : N clips kept" so you know the
  partial results are preserved.
- **Static clip thumbnails as an alternative.** The animated
  WebP grid is great for skimming but expensive to render on
  long episodes; a Settings toggle now switches the grid to
  static first-frame thumbnails for lower CPU on weak machines.
- **Full cache wipe.** A new "Clear all caches" button in
  Settings → Updates wipes scene clip cache, WebP previews, and
  yt-dlp download fragments in one shot, for when partial
  clears do not get a system back to a clean state.
- **Thumbnail layering during transitions.** Clip thumbnails
  briefly stacked on top of each other while the grid
  re-rendered after a filter change; they now cross-fade
  cleanly.

[0.18.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.18.0
[0.17.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.17.0
[0.16.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.16.0
[0.15.2]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.15.2
[0.15.1]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.15.1
[0.15.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.15.0
[0.14.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.14.0
[0.13.3]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.13.3
[0.13.2]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.13.2
[0.13.1]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.13.1
[0.13.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.13.0
[0.12.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.12.0
[0.11.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.11.0

## [0.10.0] : 2026-05-19

### Added
- **Scene preview viewer.** Click any clip tile in Clip Hunting to
  open a full-size player for that scene with audio. The viewer
  uses a custom playback bar that matches the app theme : play /
  pause from the on-screen button or with the spacebar, draggable
  scrub bar with a hover-grow effect, mute toggle, and fullscreen.
  Playback loops automatically so you can watch a clip on repeat
  while deciding to keep it. Mute preference persists across clips
  and across app restarts : if you mute one scene the next opens
  muted, and unmuting one opens the next unmuted.

### Changed
- **Scene viewer renders previews at 720p with the fastest available
  encoder.** First-view latency on CPU mode dropped from ~3 s to
  ~1-1.5 s for a 3-second clip. NVENC users get the same speed boost
  via `h264_nvenc -preset p1`; libx264 `-preset ultrafast` is the
  software fallback. Subsequent views of the same scene are instant
  (cached).
- **Universal hardware-accelerated decode for the scene viewer.**
  Uses `-hwaccel auto` so any GPU vendor (NVIDIA, Intel, AMD) gets
  hardware decode without being explicitly selected, with a clean
  software fallback on machines without a usable decoder. Cuts
  500-1000 ms off HEVC source render times without being
  NVIDIA-gated.

### Fixed
- **Scene viewer no longer shows the previous scene's last frames
  at the start of a clip.** Two stacked causes : the scene
  detector's boundary timestamp lands on the *last* frame of the
  previous scene rather than the first frame of the new one (the
  viewer now uses the same inward-padded range the WebP grid
  already uses), and ffmpeg's input-side seek was including
  B-frames between the nearest keyframe and the cut point (the
  slice render now uses output-side `-ss` plus
  `-avoid_negative_ts make_zero` to drop them at both the decoder
  and the muxer).
- **WebP grid previews and progress bars no longer drift apart
  after you close the scene viewer.** They used to run
  independently in the background the whole time the modal was
  open and would show desynced on close. Now they pause while the
  modal is up and re-key together on close, matching the existing
  tab-switch reset behavior.

[0.10.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.10.0

## [0.9.0] : 2026-05-18

### Added
- **Stem mixer preview.** After vocal extraction, the giant
  "Extraction complete" placeholder is replaced with a live stem
  player. Two stacked waveforms (Music in green, Vocal in purple)
  share a single transport with play/pause, click-to-seek, and
  drag-to-scrub. Two horizontal volume sliders let you blend the
  stems in real time : both at 100 recreates the original mix,
  Vocal at 0 gives the pure instrumental, Music at 0 gives the
  pure vocals. Spacebar toggles play/pause anywhere on the panel.
  The per-file success line still lives at the bottom as the
  status indicator.
- **Selectable WAV / MP3 output for vocal extraction.** Settings
  → Vocal Extraction has a new "Stem output format" selector.
  WAV (the default) is lossless; MP3 is roughly one-tenth the
  size for casual previews.

### Fixed
- **Vocal stems use the correct audio extension.** Extracting
  from a video file (e.g. `.mp4`, `.mkv`) used to write stems
  with the input's container extension even though the bytes
  inside were WAV : `song [vocals].mp4` containing WAV data,
  which broke some players and confused anything that trusted
  the extension. Stems now carry the actual audio format
  (`.wav` or `.mp3` depending on the new output-format setting).
  The "(original)" backup of the source file keeps the source's
  own extension as before.

[0.9.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.9.0

## [0.8.0] : 2026-05-16

### Added
- **Discord Rich Presence.** Optional integration that displays
  "Playing Ultimate AMV" on your Discord profile, along with the
  current panel (Clip Hunting, Downloader, Vocal Extraction, etc.)
  and any running job (Extracting clips, Converting clips, Vocal
  separation, Downloading). Toggle it on/off from
  Settings → Discord Rich Presence. Requires the Discord desktop
  app to be running; the integration is silent when Discord is
  closed.
- **Settings toggle switch.** The Discord toggle is a real
  iOS-style switch with a sliding knob, an accent gradient track,
  and a smooth spring animation : not a bare button labeled
  "Disabled / Click to enable".

### Changed
- **Polished Settings action buttons.** "Choose background" and
  "Clear cache" are now proper pill-shaped controls with subtle
  hover lift, accent glow, and (for "Clear cache") a rose-tinted
  danger state to signal the destructive action. The flat
  underline style they had previously made them look like floating
  text rather than buttons. When a background image is set, the
  pill shows a wider thumbnail of the current image in place of
  the icon.

### Fixed
- **Theme color state survives panel unmount.** Picking a new
  gradient color no longer reverts to the on-disk value when you
  navigate away from Settings and back. Theme state is now owned
  by the shell so a still-in-flight `set_config` write can't race
  the Settings panel's refresh.
- **Installed-mode drift auto-heals on read.** If the stored
  config's `setup_type` / `force_cpu` / `clip_extraction_mode`
  drift from the actually-installed torch wheel (e.g. a crashed
  install left "CPU configured" on top of a +cu wheel), the
  backend silently rewrites the config to match on next
  `show_config()`. The Settings UI no longer shows
  "GPU installed : CPU configured" and the downloader's
  post-download clip-server warmup uses the right mode.

[0.8.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.8.0

## [0.7.4] : 2026-05-16

### Changed
- Throwaway version to validate the 0.7.3 startup toast in action.

[0.7.4]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.7.4

## [0.7.3] : 2026-05-16

### Added
- **Startup update check + top-right toast.** The app now silently pings
  the release feed on every launch. If a newer version is available, a
  small toast appears in the top-right corner with the new version and
  a single "Download and install" button. Dismiss the toast or click
  the button to download, install, and auto-restart in one go. Nothing
  appears if the app is already on the latest version.

### Changed
- **Update card collapses to a single button.** "Download" and "Restart
  to apply update" merged into one "Download and install update"
  action. Click it once and the app downloads the new installer,
  silently applies it, and restarts on its own : no second prompt.

[0.7.3]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.7.3
[0.7.2]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.7.2

## [0.7.0] : 2026-05-16

### Added
- **Silent in-app auto-updater.** Settings now has an "App Updates" card
  at the top showing the current version and a "Check for updates"
  button that polls the GitHub release feed. When a newer version is
  found, the release notes are previewed inline and a single click
  downloads the new installer in the background : keep the app open and
  use it normally while it downloads. When ready, the button changes to
  "Restart to apply update": clicking it quits the app, runs the new
  installer silently (no wizard, no prompts), and relaunches the new
  version. The whole sequence takes 3–6 seconds of visible downtime
  with no user-installed packages disturbed (your GPU/CPU torch wheel,
  audio-separator, nelux, etc. all survive the additive overlay
  install). Releases are cryptographically signed with a minisign
  keypair; the updater verifies the signature before installing, so a
  tampered or substituted installer is rejected. The CI workflow is
  the only thing with the private key.
- **First-launch tools-download gate.** Replaces the old approach of
  bundling FFmpeg / ffprobe / yt-dlp / the shared FFmpeg DLLs nelux
  needs inside the installer. On first launch a "Setting up media
  tools" gate downloads them (about 200 MB total) into a per-user
  cache at `%LOCALAPPDATA%\com.elishapervez.ultimateamv\tools\` and
  verifies every binary against a pinned SHA256 from `tools.json`.
  This is a one-time cost : subsequent auto-updates only ship the app
  code and apply in seconds. The cache lives outside the install
  directory, so reinstalls and uninstalls don't disturb it.
- **`tools_status`, `tools_install`, `tools_cancel` Tauri commands**
  for the new gate. `tools-progress` events stream per-binary
  download + verify + install state with byte-level granularity.
- **`ULTIMATE_AMV_TOOLS_DIR` environment variable** is set on every
  Python sidecar spawn (audio bridge, clip bridge, clip server, and
  the nelux importability probe in `_nelux_importable()`).
  `clip_cli.py` and `audio_cli.py` consult it to locate
  ffmpeg/ffprobe/yt-dlp and to register the ffmpeg-shared DLL
  directory with `os.add_dll_directory` for nelux's C extension.
- **`prepare_for_update` Tauri command** runs before the updater's
  `install()` to kill Python sidecars synchronously (so they don't
  hold `_bz2.pyd` / `python.exe` open during the file replace) and
  to clear `KILL_ON_JOB_CLOSE` from the Windows Job Object (so the
  installer survives our exit instead of being killed alongside the
  main process).

### Changed
- **Installer is now ~30 MB instead of ~185 MB.** FFmpeg, ffprobe,
  yt-dlp, and the shared FFmpeg DLLs no longer ship inside the NSIS
  installer : see the tools-download gate above.
- **Tool versions are pinned in `tools.json` at the repo root.**
  Bumping a binary is a manifest change + matching SHA256 update.
  Current pins: yt-dlp 2026.03.17, FFmpeg static
  `autobuild-2026-05-15-13-34` (master, GPL), FFmpeg shared DLLs
  `autobuild-2026-05-15-13-34` (n8.1 branch : the avcodec-62 ABI
  nelux is built against).
- **CI no longer downloads FFmpeg / yt-dlp** during the release
  build. `.github/workflows/release.yml` drops three binary-fetch
  steps and ships `tools.json` as a Tauri resource, so the installer
  artifact is purely app code + Python runtime.
- **`core:app:default` capability granted** so the frontend can read
  the bundled app version at runtime.

[0.7.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.7.0

## [0.6.0] : 2026-05-16

### Added
- **Custom URL provider for anime downloads.** The provider dropdown in
  the Anime Download panel now has a third option, "Custom URL", that
  unlocks the address bar so you can point the built-in browser at any
  anime site : not just AniKai or AniWaves. Enter a URL and press Enter
  (or click Go) to load it. Host-restricted navigation is disabled in
  custom mode, so the page can navigate freely within whatever site
  you pointed it at. The stream sniffer still works the same : open an
  episode, hit play, and the captured stream lands in the queue.
- **Provider selection persists across sessions.** The selected
  provider (preset or custom URL) is saved to config and restored on
  next launch, so you don't have to reselect every time you open the
  app.

### Fixed
- **"Confirm episode" modal no longer hides behind the video player.**
  When the sniffer couldn't auto-detect the anime title or episode
  number (which is the default case on custom URLs and miruro-style
  sites), clicking Download would open a labeling modal that was
  completely invisible because the native child WebView rendered on
  top of the HTML overlay. The WebView now temporarily moves off-screen
  while the modal is open and snaps back in place when it closes.
- **Browser page no longer disappears after confirming the modal.** A
  follow-on regression where the WebView would stay parked off-screen
  after the modal dismissed : Tauri's child WebView needs a multi-attempt
  position/size sync plus a one-pixel resize nudge to reliably redraw
  after being moved. The lifecycle effect now fires that exact sequence
  on modal close, so the page restores the moment you confirm the
  episode.

## [0.5.0] : 2026-05-14

### Added
- **Unsupported-codec auto-convert for the GPU clip extractor.** Dropping a
  video that uses a codec the GPU path can't decode (most commonly
  ProRes / DNxHR / DNxHD inside `.mov`, or VP9 in unusual containers) now
  surfaces a friendly modal instead of silently freezing. One click on
  "Convert to compatible format" transcodes the source to H.264 mp4
  (CRF 20, AAC audio) into a per-app cache directory, then re-runs the
  extraction on the converted copy automatically. The original file is
  never touched. A small "Using converted copy of <name>" badge appears
  on the source card so the substitution is visible, and the cached copy
  is keyed by source path + size + mtime so re-extracting the same file
  is instant on subsequent runs.
- **"Stuck? Convert to compatible format" escape hatch** under the
  Cancel button during extraction, for the rare case a hang slips past
  the preflight check. Kills the running job and opens the convert
  modal pre-loaded with the active file.

### Fixed
- **GPU clip extraction no longer hangs forever on unsupported codecs.**
  The clip extractor's GPU path calls `nelux.VideoReader(...,
  decode_accelerator="nvdec")`, which only supports H.264 / HEVC / AV1
  in hardware. On anything else (ProRes, DNxHR, VP9, exotic MKV
  builds), nelux would hang inside native C++ code without ever raising
  a Python exception or emitting an error event : leaving the UI stuck
  at "Decoding at 8000+ FPS with Nelux Ultimate..." at 1% with no way
  to recover short of killing the app. The frontend now runs a
  ~50 ms ffprobe codec check before dispatching to the GPU path; if
  the codec isn't in the supported whitelist (sourced from
  `cuvid_decoder()` in `backend/clip_cli.py`), the convert modal opens
  immediately with the codec named in plain language. CPU mode skips
  this check entirely : PySceneDetect pipes through ffmpeg directly
  and handles every codec ffmpeg knows.
- **Cancel actually cancels GPU clip extractions now.** The previous
  `cancel_clip` only killed the one-shot child process; the persistent
  clip server (which runs nelux's native code) was a separate
  AsyncChild that the cancel never touched, so a hung server would
  stay hung and the next extraction would dispatch to the same wedged
  stdin. Cancel now stops both : the one-shot PID and the persistent
  `CLIP_SERVER` AsyncChild : and emits a synthetic `stopped` event so
  the warmup automatically respawns a fresh server for the next run.
  The Cancel button on the frontend also breaks out of the awaited
  `clip-server-event` listener via an abort ref, which previously
  waited indefinitely for a `done`/`error` event that never came after
  a cancel.

## [0.4.1] : 2026-05-14

### Fixed
- **Updates no longer fail with "Error opening file for writing" when
  the app is running.** Installing an update on top of a running copy
  used to leave orphaned Python sidecars (clip server, audio worker)
  holding `_bz2.pyd` / FFmpeg DLLs open, blocking the file copy. The
  main process now pins itself to a Windows Job Object with
  `KILL_ON_JOB_CLOSE` so sidecars die automatically the moment the
  main exe exits : for any reason, including the installer's hard
  terminate. A new NSIS pre-install hook also runs
  `taskkill /F /T` on the whole tree as a belt-and-suspenders pass.
  Result: closing the app first is no longer required to update.
- **"GPU Engine Needs Setup" modal no longer fires on every launch of
  a healthy install.** Three bugs combined to trip the repair gate
  even on working installs: the bundler was flattening
  `tools/ffmpeg-shared/` (where nelux's FFmpeg DLLs live) into
  `tools/`; the planner's nelux-importability probe spawned a fresh
  subprocess that did not re-add the FFmpeg directory to Windows' DLL
  search path; and the same probe did not `import torch` before
  `import nelux` (nelux 0.10+ raises `ImportError: PyTorch must be
  imported before Nelux.` otherwise). Reverted the bundler form to
  preserve directory structure, and the probe now mirrors the
  runtime's `os.add_dll_directory` + torch pre-import before the
  nelux import. The modal previously claimed "Missing DLLs
  (reinstall)" even though the DLLs were correct and Repair could
  never fix the underlying issue.
- **Clip extractor warmup no longer fails with the nelux FFmpeg DLL
  load error.** Same root cause as above : with the bundler fix in
  place, `tools/ffmpeg-shared/*.dll` end up at the path nelux expects.
- **Engine Repair never leaves the install worse than it found it on
  network failure.** Torch is now swapped via a single
  `pip install --upgrade --force-reinstall` which downloads the
  replacement wheel before removing the existing one. Previously a
  failed download mid-Repair would leave the user with no torch at
  all and Settings reporting packages as "missing".
- **Clip extractor no longer breaks audio extraction on first launch in
  CPU mode.** The clip server's warmup used to run its own dependency
  reinstall in the background; if it raced with another tool's pip
  call (or got killed mid-uninstall by a setup flow), the install
  ended up with mismatched torch/torchvision wheels and a cryptic
  `operator torchvision::nms does not exist` error from the next
  separation. The auto-repair on warmup is gone : dependencies are
  installed once during the setup wizard / Repair, and the clip
  server now trusts that they're correct.
- **Clip preview progress bar no longer drifts out of sync with the
  looping clip.** The bar's CSS animation duration is now sourced from
  the actual sum of per-frame delays encoded into the WebP (parsed
  from its ANMF chunks), rather than the requested clip duration.
  ffmpeg truncates per-frame delays to integer milliseconds (e.g.
  83 ms instead of 83.33 ms at fps=12), which caused the bar to drift
  ~5–10 ms per loop and visibly lap the WebP after a minute.
- **Clip preview bar and WebP no longer desync after switching tabs and
  coming back.** Returning to the Clip Hunting tab re-mounts every
  visible tile so both the progress bar and the WebP restart from frame
  0 in lockstep. The bar (a fresh DOM element) already restarted
  cleanly, but Chromium was serving the WebP from its decoded image
  cache and the animation continued mid-cycle : bar at 0%, WebP at
  frame ~50. The img src now cache-busts on each activation so the
  browser re-decodes from scratch.

### Changed
- **PyTorch CPU/GPU mode is detected from the wheel's local tag
  (`+cu128` / `+cpu`) rather than a subprocess `torch.cuda.is_available()`
  probe at startup.** The probe was flaky on cold boots : driver not
  fully resident yet, first-import past the 10s timeout : and would
  silently demote a working `+cu` install to "cpu", which itself
  tripped the repair gate. `nvidia-smi` still gates whether GPU setup
  is offered, so a `+cu` wheel on a CPU-only host is caught by the
  right signal.

## [0.4.0] : 2026-05-11

### Added
- **Drag-and-drop files anywhere they're accepted.** Drop video or
  audio onto Vocal Extraction, Any To Audio, Clip Hunting, or Video To
  Video and they'll load just like the picker. Drop an image onto the
  background cropper in Settings to set or replace it. Hovering with
  files shows a clear drop target so you know it'll catch.
- **Custom save folder per AniKai download.** When the sniffer catches
  a stream we couldn't auto-name, a labeling prompt asks for the anime
  title and episode number : with autocomplete over folders you've
  already used : and lets you optionally save into any folder on disk
  instead of the default `<downloads>/<anime>` layout.

### Changed
- **Frontend refactored from a 6,616-line `main.tsx` to a 30-line
  entry mount.** Every panel, card, helper, and type now lives in a
  feature folder (`src/shell/`, `src/features/{audio,clips,downloader,
  logs,settings,video}/`, `src/lib/`, `src/types/`). One component per
  file, no barrel files, shared helpers consolidated into `src/lib/`.
  Behavior is identical : this is purely a maintainability upgrade
  that makes future features cheaper to add and easier to review.
- **Background cropper can be opened by clicking it.** The empty frame
  is now a click-or-Enter target in addition to the "Pick an image"
  button : matches the new drop behavior.

### Removed
- **Dead `AnimeBrowser` panel** and the 5 unused helpers + 2 unused
  types + 6 stale lucide imports that came with it. Nothing was
  rendering it; confirmed dead before deleting.

## [0.3.0] : 2026-05-10

### Added
- **Setup wizard now picks a download folder.** A new "Folder" step sits
  between Engine and Install (Hardware → Engine → **Folder** → Install →
  Done). The choice is persisted via `set_config(download_path)` so future
  downloads land where you told them to instead of the default
  `Videos\Ultimate AMV\anime downloads`. You can change it later from
  Settings.
- **Animated logo banner** at the top of the README (10 fps, palette-
  optimized GIF).

### Removed
- **"Use player" buttons in the YouTube trim editor.** The timecode inputs
  plus seek buttons already cover the same flow, so the extra buttons were
  just noise.

## [0.2.0] : 2026-05-09

### Added
- **Custom background image** with a built-in cropper : drag to position,
  scroll to zoom, dim and blur sliders. The image bleeds through every
  workspace area without hurting text legibility.
- **Custom theme colors.** Two-color accent gradient with five presets
  (cyan, mint, violet, rose, amber) plus full hex pickers for both stops.
- **YouTube trim editor.** Pick a start/end range before downloading
  instead of grabbing the full video; format inspection and source preview
  included.
- **Discord community button** in the README.

### Fixed
- **Engine setup integrity.** `setup_type` is now only persisted after
  `audio_setup` actually succeeds, so a crash mid-install no longer leaves
  config claiming GPU while CPU PyTorch is on disk.
- **Engine status reflects reality.** Settings derives the Active mode and
  READY badge from the installed PyTorch build (`+cu` / `+cpu`) rather
  than config alone, surfacing any mismatch with a one-click Switch to
  reconcile.

## [0.1.0] : 2026-05-09

### Added
- Initial release.
- Built-in browser with automatic episode and series detection on anime
  streaming sites.
- Audio separation (vocals / instrumentals) using ML models, with CPU and
  NVIDIA GPU (CUDA) support.
- Frame-accurate clip extraction and export via ffmpeg, with GPU-
  accelerated decoding where available.
- Download manager backed by a bundled yt-dlp.
- Self-contained first-run setup wizard that installs PyTorch, audio-
  separator, and ONNX Runtime into a bundled Python environment.

[0.6.2]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.6.2
[0.6.1]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.6.1
[0.6.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.6.0
[0.5.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.5.0
[0.4.1]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.4.1
[0.4.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.4.0
[0.3.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.3.0
[0.2.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.2.0
[0.1.0]: https://github.com/ElishaPervez/Ultimate-AMV/releases/tag/v0.1.0
