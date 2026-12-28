"""Response headers shared by every page."""
from django.conf import settings


class ReleaseHeaderMiddleware:
    """Adds X-Kiboko-Release: the token this process read from RELEASE when it
    started. The release script writes a new token, reloads, and waits until the
    header shows it, so its first checks never reach a process running old code."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        token = getattr(settings, 'KIBOKO_RELEASE', '')
        if token:
            response['X-Kiboko-Release'] = token
        return response
