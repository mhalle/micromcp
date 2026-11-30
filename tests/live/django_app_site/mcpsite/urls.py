"""The site's URLs: the MCP endpoint and its RFC 9728 document, the
authorization server, and the login page the authorization server sends a
user to."""
from django.urls import include, path
from oauth2_provider.views import OAuthServerMetadataView

urlpatterns = [
    # /mcp, and /.well-known/oauth-protected-resource/mcp (from
    # MICROMCP["SERVER"]["resource_metadata"]).
    path("", include("micromcp.django.urls")),
    # The authorization server; its issuer is <SITE_BASE_URL>/o.
    path("o/", include("oauth2_provider.urls")),
    # RFC 8414: the metadata of an issuer with a path is at the root, with the
    # issuer's path appended. Clients (the mcp SDK among them) look here first.
    path(".well-known/oauth-authorization-server/o", OAuthServerMetadataView.as_view(),
         name="oauth-server-metadata-root"),
    # Django's login page (registration/login.html), where the authorization
    # server sends a user who is not signed in.
    path("accounts/", include("django.contrib.auth.urls")),
]
