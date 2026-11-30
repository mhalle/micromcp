"""The fetcher for Client ID Metadata Documents: django-oauth-toolkit's own,
with one adjustment to what it hands on.

A client's document lists every grant type the client can use; a server uses
the ones it offers. django-oauth-toolkit 3.4 instead refuses a document that
lists more than one grant type besides `refresh_token`, and Claude.ai's
(https://claude.ai/oauth/mcp-oauth-client-metadata) lists three:
`authorization_code`, `refresh_token`, and the JWT bearer grant. Its sign-in
then fails with "Invalid client_id parameter value". This fetcher narrows the
list to the grants this server offers before the document is validated, so
the client is registered for those alone. Fetching is unchanged: https only,
public addresses only, no redirects.

django-oauth-toolkit has fixed this itself (issue 1855, pull request 1856,
merged 2026-10-02), but 3.4.1, the newest release as of 2026-11-30, does not
have the fix. Drop this fetcher once the site requires a release that does."""
from oauth2_provider import cimd

OFFERED = ("authorization_code", "refresh_token")


def offered_grants(metadata):
    """`metadata` with `grant_types` narrowed to the grants this server
    offers; unchanged when that would leave no way to get a token, so the
    document is refused for what it says."""
    grants = metadata.get("grant_types")
    if isinstance(grants, list):
        kept = [g for g in grants if g in OFFERED]
        if "authorization_code" in kept:
            return {**metadata, "grant_types": kept}
    return metadata


class OfferedGrantsFetcher(cimd.SafeMetadataFetcher):
    def fetch(self, client_id):
        metadata, max_age = super().fetch(client_id)
        return offered_grants(metadata), max_age
