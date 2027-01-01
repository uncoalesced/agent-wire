# Run of 2027-01-01

`python benchmarks/report.py benchmarks/results/2027-01-01` prints the tables.

- Windows 11, Python 3.13.14, from India, 22:23 to about 23:15 IST. 16 pages, 5 runs, 450 reads.
- agent-wire 0.2.5 came from PyPI. 0.2.6 was a wheel built from the `dev` branch at `6c89063`.
- No GitHub token, no search keys and no stealth browser, for either version.
- After the run, the five plain fetches of Reddit were changed from read to failed. Reddit had answered
  HTTP 200 with a page that holds only a script and no posts. `run.py` now spots such pages itself, and
  the same rule was applied to every saved plain fetch. Nothing else in the file was changed.
- From run 4 on, Jina Reader answered 401 ("blocked from performing anonymous queries") and GitHub's
  API answered 403 (60 anonymous requests an hour). The report leaves those reads out and counts them.
