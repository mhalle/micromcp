"""LOOPBACK TEST ONLY: settings.py uses this only when the site's base URL is
plain http on a loopback address. Never in production.

django-oauth-toolkit's CIMD fetcher (`SafeMetadataFetcher`) fetches a
client's metadata document over https and refuses a host that resolves to a
non-public address, a guard against server-side request forgery. The live
suite serves its client's document on 127.0.0.1 with a certificate of its
own, so this fetcher leaves out that address check and trusts the
certificate in $SITE_TEST_CA_FILE. The rest is django-oauth-toolkit's own
code: the client_id URL checks (https, a host, a path, no userinfo or
fragment) and the document checks (status 200, a JSON content type, the size
limit, a JSON object, the cache lifetime); like it, it follows no redirect."""
import os
import ssl

import urllib3
from oauth2_provider import cimd
from oauth2_provider.settings import oauth2_settings

from .cimd import offered_grants


class LoopbackMetadataFetcher(cimd.SafeMetadataFetcher):
    def fetch(self, client_id):
        parsed = cimd._validate_client_id_url(client_id)
        timeout = oauth2_settings.CIMD_FETCH_TIMEOUT_SECONDS
        context = ssl.create_default_context(cafile=os.environ.get("SITE_TEST_CA_FILE"))
        pool = urllib3.HTTPSConnectionPool(
            host=parsed.hostname, port=parsed.port or 443, retries=False, maxsize=1,
            timeout=urllib3.Timeout(connect=timeout, read=timeout, total=timeout),
            ssl_context=context)
        try:
            response = pool.urlopen(
                "GET", parsed.path + (f"?{parsed.query}" if parsed.query else ""),
                headers={"Accept": "application/json, application/*+json"},
                redirect=False, preload_content=False)
            try:
                metadata, max_age = self._read_document(response)
                return offered_grants(metadata), max_age    # as the site's own fetcher does
            finally:
                response.release_conn()
        except urllib3.exceptions.HTTPError as exc:
            raise cimd.CIMDError(f"could not fetch client_id document: {exc}") from exc
        finally:
            pool.close()
