# Changelog

All notable changes to agent-wire (`agent-wire-cli` on PyPI, the `agent-wire` Claude plugin).

## Unreleased

- **`wire selftest`** gives its two test servers 90 seconds to answer. If one hangs, the check fails and says where it stopped.

## 0.2.6 (January 2027)

A full audit of the code, and the fixes for what it found. Several affect security, so please upgrade.

### Check after upgrading
- **Remote mode behind a tunnel or proxy needs `--allowed-host <public host name>`.** Without it, requests get a 421.
- **Some saved logins need saving again.** Sites under two-part endings that 0.2.5 didn't know (such as `.com.mx`) were stored under the ending itself. Run `wire auth login <site>` again for those.
- **`wire_cite` is stricter.** Quotes must match word for word, so a paraphrase in quotation marks is now `QUOTE_MISSING`. A true quote from a page with footnote marks inside the sentence can be reported missing too.
- **`wire_search` can now return an error** where it used to say "no results": when nothing was found and a search engine refused to answer.
- **`lobsters` is no longer a platform name.** It returned Hacker News. Lobsters links still read.
- **The `browser-profile/` folder in `WIRE_HOME` is no longer used.** You can delete it.

### Added
- **Remote mode.** `wire serve --remote` for hosted clients: anonymous only (no `wire_me`, empty vault, private addresses refused, none of the operator's keys, no headless browser), a bearer token or OAuth required off loopback, `Host` and `Origin` checks, and nothing shared between callers, site cookies included.
- **Clients.** `--client kiro`, `--client copilot` (VS Code), `--client copilot-cli`, and connector values for `--client chatgpt`, `gemini-enterprise` and `copilot-enterprise`.
- **Enterprise controls** (see ENTERPRISE.md): `policy.toml` (domain allow and deny on every request and redirect hop, disabled tools, call and byte budgets, loop stop, kill switch), a signed hash-chained audit log with `wire audit verify|export`, OAuth JWT validation with scopes, and `--autonomous` for unattended agents. Denials carry stable codes. Policy, scopes and budgets also hold inside `wire_run` scripts.
- **Post-quantum protection** (see POST_QUANTUM.md): every connection offers hybrid key exchange (X25519MLKEM768), `WIRE_PQ_ONLY=1` refuses sites without it, audit log lines are signed with Ed25519 and ML-DSA-65, and OAuth tokens signed with ML-DSA are accepted. `wire selftest --live --only tls` shows what a server sees.
- **PredictAsiaX channel**, for prediction markets about Asia. Research uses it only when you name it.

### Security
- **GitHub token:** a crafted GitHub link could send the token to an API path outside the repository it named, or over plain http. Repository names and logins are checked.
- **Cookies and keys go over https only,** on every hop.
- **Message and preference pages** of Reddit, LinkedIn and Instagram are refused when a saved login is in use. LinkedIn guest job pages are read without your login.
- **Local HTTP mode** checks `Host` and `Origin`, which stops a web page from reaching it through DNS rebinding.
- **Private addresses:** connections go to the address that was checked. A name that can't be resolved is refused (the archive copy is still tried; behind a proxy the proxy does the lookup), non-ASCII and percent-encoded spellings are covered, and the headless browser refuses redirects to private addresses.
- **Hidden text:** more hiding styles are caught, and invisible characters are removed from plain text, JSON and captions as well. Comment authors and end markers can't be forged, and nothing a server sends, such as a redirect address or a content type, appears outside the quoted block.
- **Archives** are never sent an address with a password, a signature or a token in it, nor an internal name.
- **Private addresses** are also redacted right before a full stop or colon.
- **Alert records** redact secrets before cutting the text, so half a token is not stored.
- **Windows:** PowerShell, used for notifications, runs by its full path, and a `gh` in the current folder is ignored.
- **Dependencies:** `orjson` is gone (four advisories, no fixed release). `filelock`, `lxml-html-clean` and `av` moved to fixed versions. `starlette` is now declared.

### Fixed
- **Citations.** A quote with a changed number, sign or "not" no longer passes. Quotes of four words or more beside a link are checked, also when they run over a line break, and quotes with no link are counted. Only a missing page or a name that doesn't exist is called dead; a refused or broken connection is unreachable. A page behind a login is `BLOCKED`. One bad page no longer loses the report.
- **Search.** A DuckDuckGo or Brave refusal is reported as one. Brave now hides the real addresses of its results; that is reported too, and a title is no longer paired with another page's link.
- **Archived copies.** After one fallback to the Wayback Machine, 0.2.5 kept reading that site from the archive for a day. The live page is now always tried first.
- **Hostile or odd pages.** One page that fails no longer fails the other pages in the call. Deep nesting, blank pages, Chinese punctuation after a link, and absurd numbers or dates are handled.
- **Lost text.** Print stylesheets no longer hide the page, an oversized block is cut to fit instead of dropped, and comment budgets count the author line.
- **Research.** Topic words match whole words ("ai" no longer matches "Email"), the window starts at midnight, and the same post counts once. Watches report what is new since the last report that was delivered. Links in the HTML export work. A locked library no longer loses the brief.
- **Channels.** An extra that fails (comments, subtitles, ratios, archive copies) no longer fails the page, and missing comments or answers are named in the result. Yahoo and Screener articles, Reddit wikis and media links, and StockTwits messages open as pages. Reddit sort tabs, Yahoo symbols such as `^GSPC`, and Xiaohongshu short links work. X errors are shown as errors, and site pages such as `/search` are not read as people. A missing arXiv paper, Wikipedia title or Instagram profile is an error, not an empty page.
- **Installers.** Variables and settings you added to our entry survive a re-install, and the first `.bak` of a file is never overwritten. Linked config files stay links, files saved with a byte-order mark are read, other servers in Hermes keep their place, Codex's own config layout is understood, and one locked file doesn't stop the other clients.
- **Long-lived files.** `cache.db` keeps 500 sites and `alerts.db` 180 days.
- **Podcasts.** Audio up to 200 MB is accepted, and the show notes survive a failed transcription.
- **Captions.** Rolling captions no longer lose letters.
- **First start.** Two clients starting agent-wire at the same moment on a new install no longer crash one of them (`database is locked`).
- **`wire selftest`** passes on a brand-new install, and `--only live` without `--live` is an error.

### Faster
- Measured against 0.2.5 on 2027-01-01 (16 pages, 5 cold runs each): a read takes 0.88 s on average instead of 1.25 s, with the same number of tokens. Loading the server takes less than half the time (3.3 s instead of 7.3 s, 6 runs). The README has the full tables.
- Connections to a site are reused. During this release's development the new address checks had cost a fresh connection per request; five reads of one host use one connection again.
- Responses that are not needed are dropped instead of downloaded to the end.
- Independent requests go out together: a question and its answers, a video and its comments, a quote and its news, and the deep reads, link checks and library lookup in research.
- Commands that don't start a server no longer load the server library, and the article extractor loads on first use.
- Clustering in research reads the numbers in each title once.
- Web pages without a marked-up date are read seconds faster the first time: the date is no longer guessed by trying about 200 languages.
- Parsing large pages no longer holds up other calls.

## 0.2.5 (2026-11-15)

### Added
- **`wire selftest`.** Checks every subsystem in one offline run, and a guard fails the run on any network attempt. It covers:
  - all 31 channels, on canned responses
  - the inbound and outbound firewalls, and the SSRF guard
  - Shield Alerts and the alert ledger
  - compression, the delta buffer and the route ledger
  - the cookie vault and Code Mode
  - research and `wire_cite`
  - the 11 client installers
  - the MCP server, in-process and over stdio

  `--live` adds one real request per channel (Reddit with no API key) and counts shield false positives on the 16 README benchmark pages. `--only` and `--json` narrow and format the run. CI and the release workflow run the offline check.
- **Shield Alerts.** Stripped hidden prompt injections, forged delimiters and refused outbound requests are reported to you out of band: a desktop notification, a stderr line, and a trusted `[WIRE SHIELD | ...]` line ahead of the quoted content. Alerts are kept in a hash-chained `alerts.db`. New commands: `wire alerts`, `show`, `tail`, `verify`, `demo`.
- **Root policy documents:** `PRIVACY.md`, `TERMS.md`, `DOCUMENTATION.md`, `SUPPORT.md`.

### Changed
- **The Claude plugin now lives in `plugin/`.** It launches the published package with `uvx agent-wire-cli==0.2.5 serve`.
  - Optional credentials come from the plugin's `userConfig`, marked sensitive. Each one is sent only to its own service.
  - The plugin never shells out to `gh`.
- **`WIRE_HOME` prefers `CLAUDE_PLUGIN_DATA`,** so plugin updates keep your data.
- **`rookiepy` is now the `[browser-cookies]` extra,** and `wire_status` no longer looks at browser profiles.
- **Server tool descriptions describe the tools only.** When-to-use guidance stays in the skill, whose description no longer tells the model to act "automatically".
- **Setting a transcription API key turns transcription on.** This is what the plugin's `transcribe_api_key` option implied all along. `WIRE_TRANSCRIBE=0` still turns it off.
- **Token counting falls back to an approximation** when the tokenizer file can't be downloaded on first run, so reads keep working offline.
- **The lock moves dnspython to 2.9.2 and opentelemetry-api to 1.45.2** (CVE-2026-128089, CVE-2026-126360; both are transitive dependencies through fastmcp).
- **`joserfc>=1.8.0` is required** (GHSA-jpxq-7h8p-2q76, GHSA-9pg5-8c7x-5hfx). agent-wire itself never parses JWS or JWE.
- **The HTTP/SSE transport binds `127.0.0.1` explicitly.**

### Fixed
- **Hidden-text stripping now catches:**
  - text hidden by the page's own stylesheet (`.x{display:none}`, `#id{visibility:hidden}`)
  - text hidden by the `sr-only`, `visually-hidden`, `hidden` and `d-none` classes
  - text hidden with `clip`, `clip-path`, a transparent color, or off-screen `top`/`right`/`margin`
- **Invisible characters written as HTML entities** (`&#xE0041;`, `&#8203;`) are now removed after parsing.

### Measured
- **Attack corpus:** 12 of 12 hiding techniques detected and stripped.
- **Benign corpus:** 0 alerts across 9 cases.
- **`wire selftest --live`, 2026-11-15:**
  - **Benchmark pages:** none raised an alert, over two runs (16 of 16 read on the first; on the second, the Cloudflare challenge page needed the stealth browser, so 15 were read).
  - **Channels:** 26 of 31 answered with no keys or logins, including Reddit.
  - **Skipped (5):**
    - Zhihu and Boss Zhipin need a login or the stealth browser.
    - TikTok's oEmbed refused the probe.
    - Xiaohongshu and Xiaoyuzhou have no stable public URL to probe.

## Earlier releases

See the [GitHub releases page](https://github.com/uncoalesced/agent-wire/releases).
