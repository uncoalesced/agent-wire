# Security Policy

## Supported versions

Only the latest release on PyPI (`agent-wire-cli`) gets security fixes. Please upgrade before you report.

| Version | Supported |
| ------- | --------- |
| 0.2.x (latest) | Yes |
| < 0.2 | No |

## Reporting a vulnerability

Please don't open a public issue. Report it privately through [GitHub's vulnerability reporting](https://github.com/uncoalesced/agent-wire/security/advisories/new) instead.

Include the version (`wire version`), your OS and Python version, the tool or command you used, and the smallest input that reproduces the problem. That could be a URL, a page, or a Code Mode script. For prompt-injection reports, attach or describe the page content that got through.

You'll get an answer within 7 days. Confirmed issues are fixed in a patch release and credited in the advisory, unless you'd rather stay anonymous. Please hold off on public disclosure until the fix ships, or until 90 days have passed, whichever comes first.

## What's in scope

agent-wire sits between an AI agent and the open web, so it treats two things as hostile: the pages it fetches, and the agent's own requests, which a page may have steered. These are vulnerabilities:

- **Leaks of your identity.** A saved cookie or login sent to a different site, sent on a non-read request, or carried across a redirect. Vault contents, tokens or private IPs that reach the model's output.
- **Prompt injection getting through.** Hidden page text (CSS-hidden, zero-size, `aria-hidden`, HTML comments, Unicode tag, zero-width or bidi characters) surviving extraction. Text that closes the `UNTRUSTED_EXTERNAL_DATA` block early, or escapes it.
- **Account actions.** A cookie-bearing request reaching account paths such as `/messages`, `/settings`, `/billing` or `/password`, or using any method other than GET or HEAD.
- **Code Mode sandbox escapes.** A `wire_run` script that reaches the filesystem, network, timers, modules or Python. A script that gets past the memory, CPU, wall-clock or call limits, crashes or hangs the server, or forges results or citation provenance.
- **Vault weaknesses.** Problems with the AES-GCM vault or how its key is protected (Windows DPAPI, or a 0600 key file on macOS and Linux).

## What's out of scope

- Content a site really published. agent-wire quotes pages; it doesn't vouch for them. Results are untrusted by design.
- A model that follows instructions found inside an `UNTRUSTED_EXTERNAL_DATA` block. The block is a signal to the model, not a guarantee. A bypass of the shield itself is in scope.
- Getting blocked, rate-limited or challenged by a site.
- Problems that need someone who can already edit your `WIRE_HOME`, your agent client config or your environment variables.

## Supply chain

Dependency problems are in scope too: a vulnerable or malicious package in `uv.lock`, a release file that doesn't match this repository, or a workflow that could leak a secret or publish something we didn't build.

- **Releases.** A pushed `v*` tag runs `.github/workflows/release.yml`, which builds the wheel and sdist, runs the tests and uploads to PyPI through Trusted Publishing. No PyPI token is stored anywhere. Each file gets a PEP 740 attestation naming this repository and workflow. Check one with `uvx --from pypi-attestations pypi-attestations verify pypi --repository https://github.com/uncoalesced/agent-wire pypi:<file name>`.
- **Dependencies.** `uv.lock` pins every package with sha256 hashes, and CI installs with `uv sync --locked`. Every locked package ships wheels, so installing runs no package code. There is no npm or Node dependency. Routine upgrades come through Dependabot, which waits 7 days after a release; security updates come straight away.
- **Checks on every push and pull request.** `pip-audit` over the full locked set including extras, bandit, zizmor on the workflows, CodeQL, and dependency review on pull requests. Actions are pinned to commit SHAs.
- **Scan, 2027-01-01.** `pip-audit` over the locked set found no known vulnerabilities. Getting there meant removing `orjson`, which has four advisories (PYSEC-2026-4403 to 4406) and no fixed release, and moving `filelock`, `lxml-html-clean` and `av` to fixed versions. The Claude plugin installs the previous PyPI release, so its lockfile carries `orjson` until it is re-pinned to 0.2.6.
- **Scan, 2026-11-15.** `pip-audit` over the locked set found two advisories published since the 2026-11-11 scan, both in transitive dependencies of `fastmcp`: dnspython 2.9.0 (CVE-2026-128089, fixed in 2.9.2; reached through pydantic's email extra) and opentelemetry-api 1.45.1 (CVE-2026-126360, fixed in 1.45.2). The lock moved to the fixed versions and a re-scan found no known vulnerabilities. `uvx agent-wire-cli` resolves fresh from PyPI and already picks up the fixed releases.
- **joserfc advisories.** `joserfc` arrives through `fastmcp` and `authlib`. Two advisories affect older versions: GHSA-jpxq-7h8p-2q76 (CVE-2026-119283, high, CPU exhaustion through an unbounded JWE `recipients` array, fixed in 1.7.5) and GHSA-9pg5-8c7x-5hfx (CVE-2026-119284, moderate, the compact JWS size guard allocates before it rejects, fixed in 1.7.6). Before remote mode, agent-wire never parsed a JWS or JWE. `wire serve --remote --oauth-*` now validates compact JWS access tokens with joserfc (never JWE: tokens that are not exactly three parts, or over 16 KB, are refused before parsing), so the floor on joserfc matters directly; `src/` does not use authlib. The lock moved to 1.8.0 on 2026-11-04. Since 0.2.5, `pyproject.toml` also requires `joserfc>=1.8.0`, because `uvx` and `pip` resolve from package metadata, not from `uv.lock`.
- **2026-11-04 scan.** CodeQL's substring host-check alerts in the channel routers were fixed; the ones left in tests are assertions on test data.
- **HTTP transport.** `wire serve --transport http|sse` has no authentication and binds to `127.0.0.1` only. Since 0.2.6 it also refuses requests whose `Host` or `Origin` is not this machine, so a web page open in your browser can't reach it. Don't put it behind a proxy that exposes it to other machines.
- **Remote mode.** `wire serve --remote` is for hosted clients (ChatGPT, Gemini Enterprise, Microsoft 365 Copilot). It is anonymous only: no `wire_me`, an empty vault that cannot be written, private addresses refused even if `WIRE_ALLOW_PRIVATE` is set, the operator's keys (GitHub, Exa, Reddit, transcription) removed, no headless browser, and nothing one caller read shown to another. It refuses to listen on anything but loopback unless a bearer token (`--token` or `WIRE_TOKEN`, 16 characters or more, compared in constant time) or OAuth (`--oauth-issuer`, `--oauth-audience`, `--jwks-uri` or `--jwks-file`) is configured, and rejects other `Host` and `Origin` headers. See [ENTERPRISE.md](ENTERPRISE.md) for policy, budgets and the audit log.

## Fixed in 0.2.6

These affected 0.2.5 and earlier. Please upgrade.

- **GitHub token.** A crafted GitHub link could send your token to an API path outside the repository it named, and a raw file link could send it over plain http. Names are now checked and credentials travel over https only.
- **Saved logins over http.** A saved cookie could go out on an `http://` address. Every hop that carries a cookie or key is now https.
- **Message pages.** With a saved login, the message pages of Reddit, LinkedIn and Instagram were readable. They are now refused like `/settings`.
- **Local HTTP mode.** `--transport http|sse` didn't check who a request was addressed to, so a web page could reach it through DNS rebinding.
- **Citations.** `wire_cite` could pass a quote whose number or "not" had been changed, and called some live pages dead. Quotes must now match word for word.
- **Hidden text.** More hiding styles are caught, invisible characters are removed from plain text, captions and JSON too, and a server header can no longer put its own words outside the quoted block.
- **Hostile pages.** Pages built to hang or crash the reader (deep nesting, endless brackets, odd numbers and dates) now fail on their own without taking the other pages in the call with them.


- **Text hidden by a class or stylesheet.** Earlier versions checked only an element's inline `style`. Text hidden through the page's own `<style>` rules (`.x{display:none}`, `#id{visibility:hidden}`) or the standard `sr-only` / `visually-hidden` / `hidden` / `d-none` classes reached the model. Clipped (`clip`, `clip-path`), transparent and `top`/`right`/`margin` off-screen text was also missed.
- **Invisible characters written as HTML entities.** Unicode tag, zero-width and bidi characters were stripped before parsing, so `&#xE0041;` or `&#8203;` survived as real characters after the parser decoded them. `clean_html` now strips them again after parsing.
- **Shield Alerts.** Stripped injections, forged delimiters and refused outbound requests are now reported to the user out of band (see README, "Shield Alerts").
- **Measured, 2026-11-15.** The offline attack corpus (12 hiding techniques) is all detected and stripped, and the benign corpus raises nothing. `wire selftest --live` read the 16 public pages from the README benchmark with a cold `WIRE_HOME` and none of them raised an alert (0/16 false positives; a second run read 15, the Cloudflare challenge page needing the stealth browser, again with 0 alerts).
- **Self-test.** `wire selftest` checks every subsystem offline, with a guard that fails the run on any network attempt; CI and the release workflow run it before anything is published.

## Known limitations

- **Visible text is flagged, not removed.** Instructions written in plain view stay in the quoted content; when they name agent-wire's tools or tell the model to hide something from the user, an alert says so. A model that follows them anyway is out of scope, as above.
- **Stylesheet coverage.** Only `<style>` blocks in the page, and only simple `.class`, `#id` and `tag.class` selectors outside `@media`/`@supports` blocks, are applied. External stylesheets and complex selectors are not evaluated; the common hiding classes are recognised by name instead.
- **Headless browser.** The optional stage 4 browser checks every address before and after loading, and drops a page that redirected to a private one. Such a redirect may still have been requested once, although nothing it returned reaches the model.
- **Inactive tabs and near-invisible text.** Text in a tab that isn't selected is kept, since documentation pages use tabs for real content, and so is text made unreadable by `background-clip`. Either can carry text a person didn't see; it stays inside the quoted, untrusted block.
- **Installer and symlinks.** `wire install` follows a symlinked config file and writes to the file it points to. Don't run a project-level install inside a repository you don't trust.
- **Cookie sites.** Saved logins are grouped by site using a short built-in list of two-part endings (`co.uk` and the like), not the full public list. Separate sites under a shared host such as `github.io` count as one.
- **Alert ledger.** `alerts.db` is chained by hash, so edits are detectable (`wire alerts verify`), but someone who can write to `WIRE_HOME` can rebuild the chain. That is out of scope, as above. Alerts older than 180 days are dropped and the chain is checked from the oldest one left, so removing old rows is not detected.
- **Secret redaction.** Output scrubbing removes bearer tokens, session cookies, private IPs, your saved vault values and well-known prefixed API keys (GitHub, OpenAI, Anthropic, AWS, Slack, Google, GitLab, Stripe, Hugging Face, npm). Keys with no recognizable prefix that appear in public page text are not caught.
