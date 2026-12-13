---
paths:
  - "src/webcam_aggregator/**/*.py"
  - "tests/regex_linearity_test.py"
---

# Regexes over fetched bodies stay linear

`re` holds the GIL for the whole match, so one page that sends a pattern into quadratic
backtracking stalls the entire process, `/stream` playback included. The shapes that
bite, and their fixes:

- **A span that can run past the next start before a required suffix**
  (`https?://[^"\s]+\.m3u8`): match the whole run, then test it for the suffix
  (`base._URL_RUN`).
- **A tag's attribute class**: exclude `<` as well as `>`. A match keyed on an
  attribute (`rel="bookmark"`) finds it with a lazy lookahead inside the tag, then
  skips the tag possessively (`<(?=[^<>]*?rel="bookmark")[^<>]*+>`), since with
  `[^<>]*KEY[^<>]*` every repeat of the key in one unclosed tag rescans the rest.
- **An element body** (`<title>(.*?)</title>`): stop it at the next opening or closing
  tag of that element (`(?:[^<]|<(?!/?script))*+`).
- **Any repeat of more than one character at a time** (a group, an alternation): make
  it possessive (`*+`), since a plain one keeps backtracking state per iteration and a
  big page runs out of memory, however fast the scan.
- **`.*$` without `re.M`**: a trailing newline fails `$` from every start, so each
  rescans its line (`re.M`, or `re.S` on a URL).
- **A leading `\s*` before a suffix**: `(?<!\s)`, so only a run's first space starts a
  match.
- **Two adjacent quantifiers over the same characters** (`\s*\.?\s*`, a lazy capture
  before `\s*`, a span either side of a keyword): keep one, test the keyword in a
  lookahead, `.strip()` the capture.
- **An alternation where one character fits two branches** (`\\.|.`): exponential, so
  make the branches disjoint.

Compile every regex at module level. `tests/regex_linearity_test.py` collects every
regex in the package and times it on generated hostile inputs (and measures memory for
a repeat that keeps state per iteration), so a new pattern is checked without anyone
writing a test for it; it fails on a regex built inside a function, where the collector
can't see it. It is a heuristic, not a proof: a shape its inputs don't produce gets
through.
