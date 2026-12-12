from django.http import HttpResponsePermanentRedirect

# Host names that are only for the game client (they point straight at the server, not
# through Cloudflare): a browser that opens one is sent on to the website.
GAME_ONLY_HOSTS = {"play.bestserverots.com"}
WEBSITE = "https://bestserverots.com"


class GameHostRedirectMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # (the raw header: Django's own host check would turn the name away first)
        host = request.META.get("HTTP_HOST", "").split(":")[0].lower()
        if host in GAME_ONLY_HOSTS:
            return HttpResponsePermanentRedirect(WEBSITE + request.get_full_path())
        return self.get_response(request)
