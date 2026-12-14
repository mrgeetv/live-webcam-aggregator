---
paths:
  - "src/webcam_aggregator/extractors/ytdlp.py"
  - "src/webcam_aggregator/sources/youtube_api.py"
  - "src/webcam_aggregator/catalogue.py"
  - "tests/sources_youtube_test.py"
  - "tests/extractors_platform_test.py"
  - "Dockerfile"
---

# YouTube: the Data API and yt-dlp

## Data API search

YouTube's `eventType=live` search is capped at ~100 results via `pageToken`: it reports
a huge `totalResults` but returns an empty page 3. `discover()` paginates by
`publishedBefore` time windows instead (walking back from the last item's
`publishedAt`) to reach the deeper hundreds.

`videos.list` (1 unit) can succeed while `search.list` (100 units) fails, so "one
YouTube call works" doesn't rule out quota.

## Search hits are vetted before they are candidates

A live search matches any word of a video's text, so beside the cams it returns talk
shows ("Space X", "Cam Ward"), games, music and ambience loops, kids' channels and
walking tours. `discover()` asks `videos.list` about each page of hits (1 unit a page)
and drops the ones `_not_a_cam` names, logging the count by layer:

- **`topic`**: a game, Entertainment, Film, Television_program or Politics topic in
  `topicDetails`. No real cam carried one. YouTube's `categoryId` is no use here: real
  cams sit in Gaming, Sports and News too.
- **`new`**: a broadcast under 3 days old with no cam word in its title, description,
  tags or channel name, or a new sports broadcast whose title names no cam. Cams keep
  one broadcast going for weeks; shows start afresh each time.
- **`title`**: a programme word in the title (sleep, relaxing, music, walking tour,
  nursery…) unless the title also names a cam (`Bird Feeder Cam | Relaxing Nature
  Sounds` stays).

Only search hits are vetted, never the YouTube cams of curated sources: on those the
same rule drops real cams (a town-hall or ballot-box cam under Politics, a city cam
with a lofi soundtrack, an aquarium cam filed under Entertainment). Channel fields add nothing over the
video's own, so no `channels.list` call. A failed lookup vets nothing and the hits go
on to the live check.

Tuned on a labelled set of live hits plus a fresh search, on which it caught most of
the junk and dropped no real cam. The `title` list is the part that needs upkeep: a new
kind of loop gets in until its word is added, and any word added must be checked
against real cam titles first.

## A wedged googleapiclient connection survives retries

httplib2's `Http.request` evicts a pooled connection **only** on `socket.timeout`. A
`BrokenPipeError` leaves the dead socket in `self.connections`, so every later call
reuses it and fails instantly with no round trip, for the life of the client.
`num_retries` on `.execute()` does NOT fix this: googleapiclient retries via
`http.request()`, which pulls the same wedged connection back out of that dict. The
Http object has to be **replaced**: hence `YoutubeApiSource` taking a client
**factory** and calling `_drop_client()` on any failure (`build()` with
`static_discovery=True` costs ~5 ms and no network).

An idle pooled connection also dies whenever the egress changes (a VPN connecting) or a
NAT forgets it, so the first call after one fails even on a client rebuilt since the
last failure. A call that fails on the connection (an `OSError`) is retried once on the
fresh client (`YoutubeApiSource._execute`); an API error never is, since it reached
YouTube and a retry only spends quota.

## A failed live check is "unknown", never "offline"

A live check that still fails (or a day's quota gone) maps each video to None, never
reads it as off air. A `yt-offline` verdict would make every such page record due
within a day (all of tomarigi's) and drop the YouTube cams of a mixed source silently,
below its empty-guard.

- The scheduler then serves the source's own last copies of those cams for one refresh
  (`catalogue._carry_unasked`; a cam it didn't hold before drops as `unreachable`), the
  risk of a broadcast ending meanwhile being the one every interval carries.
- Like the guard's, the carry is served but not counted: the log line, `status` and
  /health count what the refresh verified, so a failed check shows at once.
- A second failed check in a row drops them from the kept set too, so the guard can't
  serve them a third interval, and a crash between two failed checks doesn't reset the
  count. The count lives in memory, so a restart allows one more carry.
- A memory of answers across sources can't do this job: a source's checks are always
  more than its interval apart, since the next refresh starts an interval after the
  last one finished.
- Without a client no video is asked about.

## yt-dlp

- **The n-challenge needs the deno/yt-dlp-ejs stack.** The Dockerfile patches deno's
  ELF interpreter so it runs on the hardened Alpine runtime; leave it. When the solver
  can't handle a new YouTube player, yt-dlp drops every format whose n it couldn't
  solve, and **every** YouTube resolve fails `No video formats found!`: a 502 on play
  for every YouTube cam. The build barely shows it, since YouTube liveness is the Data
  API, so those cams all ship; only airportwebcams, whose channel `/live` candidates
  are resolved at liveness, collapses. `yt-dlp -v` names the cause
  (`n challenge solving failed`), and the fix is a yt-dlp / yt-dlp-ejs bump
  (`.github/dependabot.yml` proposes those outside its cooldown). A client that skips
  the challenge (Android ones such as `android_vr`) still resolves, but that is no fix
  until it has passed the leash check below.
- **Forced to an HLS format** (`-f b[protocol*=m3u8]`): some live streams default to
  DASH (`.mpd`), which the HLS proxy can't serve.
- **`YOUTUBE_BITRATE_CAP`** (on by default): the player gets ONE format with no ladder
  to step down, so the resolve first tries the best HLS at or under ~4.7 Mbps
  (`[tbr<=?4700]`). It is a bitrate cap, not an fps one: YouTube declares two ladders,
  and the lighter one's 1080p30 (~4.6 Mbps) passes while a 1080p60 (~5.5 Mbps and up,
  which stuttered on a slower line) and the heavier ladder's 1080p30 (~5.4 Mbps) step
  down a level. A cam with nothing under the cap takes its best as before, and the cap
  covers every cam this extractor serves (twitch and dailymotion too).
- **Logging.** Each serve-time YouTube resolve logs `resolved <id> -> <trimmed url>` at
  INFO, whose `itag/<n>` says which format a player got; other resolves log it at
  DEBUG, since skyline's and others' short TTLs re-resolve every minute while a cam is
  watched.
- **Pinned to muxed-capable player clients**
  (`--extractor-args youtube:player_client=mweb,web_embedded`). We hand the player ONE
  url, so the resolve needs YouTube's muxed live ladder (itags 91-96); a client serving
  video-only and audio-only formats fails every resolve with "Requested format is not
  available". The arg is namespaced to `youtube:` (`_configuration_arg` keys by
  extractor), so the twitch resolves sharing this extractor are untouched. A resolve
  returning **two** urls means a split format slipped through: raise, rather than pick
  a line, or the cam ships audio-only looking perfectly healthy. The pin exists to buy
  a muxed format, not because those clients are special: revisit it whenever yt-dlp
  changes its default clients.

## A player client YouTube has leashed is invisible to us

googlevideo keeps answering the manifest 200 while every segment 403s a short way into
playback (measured ~40s in), so the Data API liveness, the manifest gate and the
resolve all pass and the cam ships looking healthy. The 403 is a player-to-CDN exchange
we are never party to, with `PROXY_YOUTUBE` either way. A serve-time segment probe
would not catch it either: the segments are fine at t=0. Staying current with yt-dlp is
the only defence, since upstream drops a leashed client from its defaults.

- "Plays for under a minute, then stops" across MANY YouTube cams at once is this, and
  the fix is a version bump, not a code change.
- ONE cam whose fresh resolve plays fine is the dud-cached-resolve case instead (see
  `.claude/rules/serving.md`), which a player retry heals; under a leash a retry's
  fresh resolve only buys another short play, at a backed-off rate.
