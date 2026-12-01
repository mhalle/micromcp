# How the suites are written

Each file here is a script: it prints `PASS`/`FAIL` lines, ends with
`N passed, M failed`, and exits 1 on any failure. `test_scripts.py` runs each
in its own process under pytest (the main README's "Tests" section has the
commands). `official/`, `clients/`, and `live/` are opt-in and have READMEs of
their own.

## One suite per feature

- A feature has one suite. It drives the server through its public surface
  (an HTTP request to the WSGI `Server` and to the `ASGIServer`, in process),
  and runs every check on both transports.
- A behavior is checked once. A second check of the same behavior through the
  same surface is removed, not kept "to be safe": it doubles what must be
  read and maintained and finds nothing the first does not.
- A check on something the wire cannot show (an argument refused at
  registration, a store method's contract, a log line) calls the public
  Python API directly, in the same suite.
- A check that exists because of a bug says so in a comment, with the release
  or the cause. Those are never removed as duplicates.
- Suites import from the root `micromcp` name only: CI also runs them against
  the one-file bundle, where submodules do not exist.

## Time

A check must give the same answer on a fast machine and on a starved one.

- **No upper bound on elapsed time.** "Answered within a second" is not a
  property of the library. Say what happened in what order instead: the
  handle came back with no poll made and the job still queued.
- **A lower bound only when the code implies it.** "Not before the wait ran
  out" is sound; "about half a second" is not.
- **Never sleep to synchronize.** Wait for the very thing the next line
  reads, with a deadline that only guards against hanging (60 seconds).
- **Control the order; do not hope for it.** A handler that must still be
  running waits on an event the test sets. A moment that must stay open is
  held open: a store or helper that pauses at that exact point until the
  test lets it go.
- **Short lifetimes are read at a chosen time,** not "now": a token that
  lives half a second is read at the time it was issued.

## When a check fails only on a slow machine

Decide which side the race is on before changing anything.

- **The library** let a client see two things in an order that makes a
  correct client fail (a task read as `completed` while its slot was still
  taken, in 0.5.1). Fix the library, and add a check that holds the moment
  open so it fails every time without the fix. Do not make the test retry.
- **The test** observed its own handler or helper without waiting for it.
  Fix the test by the rules above.

Running a suite under load can find a race. It cannot show there is none.
