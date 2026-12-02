# Hardening list

Items found by the adversarial review of `dev` on 2026-12-01 that were
deliberately left for a later round. Every item here was already true in
v0.5.2 unless marked otherwise. None is a regression of the unreleased work.
The defects that review found in new code were fixed in the same round and are
in the changelog, not here.

Each item names where the behavior lives, what a reviewer observed, and the
smallest fix proposed. "Observed" means a reviewer ran a probe; line numbers
are as of `a1fd805` and will drift.

## OAuth: `micromcp.contrib.oauth`

1. **Introspection mode answers 503 under a flood of junk tokens.**
   Invalid and inactive answers are never cached, each junk token costs one
   request to the introspection endpoint, and all fetches share one 64-entry
   backlog. Observed: with a slow endpoint, 80 junk tokens made a fresh valid
   token answer 503. JWT mode is not affected.
   `contrib/oauth.py` `_introspect` and the backlog check.
   Fix: cache negative answers per token hash for 30 to 60 s; give lookups of
   unknown opaque tokens their own small concurrency cap and answer 401, not
   503, when it is full.
2. **`typ` is not checked.** With `audience=` set to a client id, an ID token
   is accepted. With the default audience (the resource) it is refused by
   `aud`. RFC 9068 section 4 requires `at+jwt`, but some providers send `JWT`.
   Fix: an opt-in `require_typ=True`, or a warning when `audience=` is set.
3. **A token with no `sub` is accepted**, in both modes. Handlers get
   `sub=None`, and task creation and `ctx.ask` then answer a logged 500.
   Fix: require `sub` in the decode options and in `_introspected`.
4. **Introspection ignores `token_type`.** A response describing a refresh
   token as active is accepted. Fix: refuse when `token_type` is present and
   is not `access_token` or `Bearer`.
5. **Key-set hygiene.** A key with `use=enc` or `key_ops` lacking `verify` is
   used to verify signatures, and a 1024-bit RSA key is accepted. Fix: drop
   such keys in `_load_keys`; pass `enforce_minimum_key_length` where the
   installed PyJWT supports it.
6. **Odd `exp` forms.** A numeric string, a float, and `1e30` are accepted
   when the issuer signed them. Fix: require a JSON number after decoding.
7. **The RFC 9728 document has no `Cache-Control` header.** Informational.

### OAuth test coverage

A revert test disabled 23 checks one at a time; the suites missed five:

- `HS256` and `none` added to the decode allow-list (PyJWT 2.15 still refuses
  the forgery, so the suite would not notice if PyJWT stopped);
- the https requirement on `jwks_uri`;
- the refusal to follow redirects;
- the 1 MiB response cap;
- the introspection `active` check, and introspection cache expiry.

Negative cases with no check: `typ` and ID-token replay; a missing `sub`; a
token carrying its own key (`jwk`, `jku`, `x5u`); an unknown `crit`; a header
`alg` that differs from the key's; JWE tokens; `active: false` with full
claims; `token_type`; a token in the query string or a cookie; JWT negatives
over ASGI (they run over WSGI only); and an assertion that tokens never reach
the logs.

### OAuth documentation

- The hand-rolled `authenticate` example in the README and in `errors.py`
  uses `removeprefix("Bearer ")`, which matches the scheme case-sensitively
  and passes a `Basic` header whole to the lookup. Not exploitable; teaches a
  wrong pattern. Use `partition(" ")` and compare the scheme in lower case.
- The README does not say that invalid opaque tokens are never cached.

## OAuth with Django and django-oauth-toolkit

The recipe in `docs/django.md` now checks the token's scope and resource and
replaces the toolkit's middleware and backend. What it does not cover:

1. **Scope is not a client boundary.** `DEFAULT_SCOPES: ["mcp"]` with open
   dynamic registration gives the `mcp` scope to any client that asks for
   none, and the toolkit has no per-client scope restriction. Consider
   `DEFAULT_SCOPES: []` so such a client gets a 403 step-up; untested with
   Claude.ai.
2. **Behind a TLS-terminating proxy.** Without `SECURE_PROXY_SSL_HEADER`,
   tokens bound to the https resource are refused and the issuer becomes an
   http URL. With `ALLOWED_HOSTS = ["*"]` the authorization server metadata
   echoes any Host. Fix (docs): set `SECURE_PROXY_SSL_HEADER`, and pin
   `OAUTH2_PROVIDER["OIDC_ISS_ENDPOINT"]`.
3. **Open dynamic registration.** It accepts http redirect URIs that are not
   loopback, and the consent page shows only the name the registrant chose,
   not the redirect host. Fix (docs): a consent template that shows the
   redirect host and marks dynamically registered clients; a registration
   permission class that limits http redirects to loopback.
4. **Token lifetimes.** Access tokens last 10 hours and refresh tokens never
   expire by default; the docs set neither. A replayed code is refused, but
   the token already issued from it stays valid.
5. **No per-tool scope guard.** `UserPrincipal` carries the user, not the
   token's scopes, so every holder of an `mcp` token can call every tool the
   user can. The docs should say so, or a supported pattern should exist.
6. **Upstream:** `OAuth2Backend` has no `aget_user`, so a session recorded
   with that backend answers 500 on Django 6.1. The recipe no longer installs
   the backend. Worth reporting to django-oauth-toolkit.
7. **Second metadata document.** `include("oauth2_provider.urls")` also serves
   a conflicting protected-resource document under `/o/`. Clients do not
   fetch it. Cosmetic.
8. **Remote introspection (suspected, by reading only).** With the toolkit as
   a pure resource server, a remote `username` is mapped onto the local user
   of that name. This deployment is not described in the docs.

9. **The live test site predates the recipe.**
   `tests/live/django_app_site` still installs the toolkit's middleware and
   backend and sets no `AUTHENTICATE`, so the opt-in live suite exercises
   the old setup. Bring it in line, then redo the Claude.ai hand check.

## Django app

1. **`SERVER` values that pass the checks and then break requests.**
   `max_body` or `offload_bytes` of the wrong type gives a 500 on every
   request; `keepalive` of the wrong type gives a 500 on every streamed call;
   `keepalive=0` gives an endless stream of keepalive frames; `max_body=-1`
   makes every request a 413. The core constructor does not validate these,
   so `micromcp.E002` cannot report them. Fix: type and range checks in the
   server constructor.
2. **`timeout` above `threading.TIMEOUT_MAX`** (about 9.2e9) passes
   validation and then every WSGI request raises `OverflowError`. Same gap in
   the Django settings check. Fix: require `timeout <= threading.TIMEOUT_MAX`.
3. **`SystemExit` while a check imports a module (the `AUTHENTICATE` path,
   a middleware) escapes `manage.py check`.** Decided not to fix: Django's
   own import of the same module lets it escape too.
4. **Composite primary keys.** The principal's `sub` is the tuple's repr, and
   a queued job's `get_user` fails for such users. Fix: serialize with the
   field's `value_to_string`, or document that composite keys are
   unsupported.
5. **`micromcp.E003` accepted a `memoryview` secret** that the runtime
   refuses. Fixed after 0.5.2: E003 asks the signer's own rule.
6. **A streamed handler that nobody reads is never cancelled.** If the
   response body is never iterated, the handler parks on its queue forever.
   Since the caller's identity now always ends with the view, this is a
   resource leak only.
7. **Pool exhaustion is documented without who and how.** Anyone who can call
   a slow sync tool can exhaust the worker pool with 32 stuck calls per
   process. The docs should name the mitigations: guard slow tools, bound
   them in the handler, size `workers`.
8. **Design questions, not defects:** a `SECRET_KEY` wrapped in a lazy proxy
   or a secret class is reported E003 although Django accepts it;
   `SECRET_KEY_FALLBACKS` given as one string is skipped silently; the
   unsaved-user warning is logged once per process across all servers.

## Core argument checker

1. **Regex and pydantic work block the event loop.** Both hold the
   interpreter lock, so neither the inline budget nor the worker pool helps.
   An unanchored pattern is quadratic on a long string that does not match,
   and counts as one unit of work. Observed: `\d+-\d+` against 60,000 zeros
   stalled the loop for 3 s. Pydantic's own union validation is exponential
   for some recursive unions. Fix: count the string's length toward the work
   budget for a pattern check; recommend `maxLength` beside every pattern.
   The pydantic case has no fix inside this library.
2. **Uncounted work.** Building keys for `uniqueItems` and comparing `enum`
   or `const` arrays are not counted as visits. Observed: 1.5 s for 52
   visits.
3. **The memo cap.** Above about 37,500 kept verdicts the memo stops, and
   recursive unions multiply again. Observed: a valid 557 KB body refused as
   too complex after 14 s of CPU. Fix: scale the cap with the size of the
   value, or evict.
4. **A callable object whose `__call__` wraps a partial** publishes the bound
   keyword with its value and lets the client override it. Fix: have
   `_bound_keywords` also walk `type(fn).__call__` and its `__wrapped__`
   chain.
5. **`input_schema=` with `patternProperties` and a schema-valued
   `additionalProperties`:** keys matching no pattern are not checked against
   that schema.
6. **Small disagreements with pydantic:** repeated constraints of one kind
   are all applied where pydantic keeps the last; a subclass of an
   annotated-types constraint (`class MyGt(Gt)`) is enforced where pydantic
   ignores it; `StrictInt` accepts `5.0`;
   `MultipleOf(2.5)` on an `int` accepts 5; a refused `Optional[Annotated[...]]`
   reports "matches none of the allowed types" rather than the constraint.

7. **Output shaping can run twice.** A handler's result is turned into
   content and checked against its output schema under the same inline
   budget; when the check overflows, the whole step is rerun on the pool, so
   a model's serializers run again. New since v0.5.2. Fix: build the content
   once and restart only the check.
8. **Refusing unexpected names runs on the event loop**, even for a body
   large enough that its parse and check are offloaded. Observed: about
   40 ms for 285,000 unexpected keys (a 4 MB body), on top of a stall of
   about 120 ms the same body already causes. Decided not to fix: it is the
   refusal path only, and `max_body` bounds it.

## Not run by any review so far

- The opt-in and live suites against the current `dev`.
- macOS CI on `a1fd805`.
- Claude.ai, or any hosted client, against the Django OAuth recipe with the
  resource requirement.
- gunicorn or uvicorn in front of the Django app; OIDC and ID tokens with the
  toolkit; timing analysis.
