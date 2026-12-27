"""Sign in with Google — OAuth login + callback.

Gated by app.integrations.google_oauth.is_enabled(): when no Google credentials
are configured these routes just bounce back to the normal login page, so the
existing username/password login (the superuser/break-glass fallback) keeps
working.
"""
import logging

from django.conf import settings
from django.contrib import messages
from django.contrib.auth import login
from django.contrib.auth.models import User
from django.db import IntegrityError, transaction
from django.http import HttpResponseBadRequest
from django.shortcuts import redirect

from app.integrations import google_oauth
from business_unit.models import GoogleIdentity

logger = logging.getLogger(__name__)

_LOGIN = 'users:login'


def google_login(request):
    """Kick off the OAuth flow -> redirect to Google's consent screen."""
    if not google_oauth.is_enabled():
        return redirect(_LOGIN)
    url, state, code_verifier = google_oauth.authorization_url()
    request.session['google_oauth_state'] = state
    request.session['google_oauth_code_verifier'] = code_verifier
    return redirect(url)


def google_callback(request):
    """Handle Google's redirect: exchange the code, link/find the user, log in."""
    if not google_oauth.is_enabled():
        return redirect(_LOGIN)

    if request.GET.get('error'):
        messages.error(request, f"Google sign-in was cancelled ({request.GET['error']}).")
        return redirect(_LOGIN)

    state = request.session.pop('google_oauth_state', None)
    code_verifier = request.session.pop('google_oauth_code_verifier', None)
    if not state or request.GET.get('state') != state:
        return HttpResponseBadRequest('Invalid OAuth state.')

    code = request.GET.get('code')
    if not code:
        messages.error(request, 'Google sign-in failed: no authorization code.')
        return redirect(_LOGIN)

    try:
        creds, claims = google_oauth.exchange_code(code, state=state, code_verifier=code_verifier)
    except Exception as e:
        logger.exception('Google OAuth token exchange failed')
        # Verbose during pilot so the cause is visible in the UI; tighten later.
        messages.error(request, f'Google sign-in failed: {type(e).__name__}: {e}')
        return redirect(_LOGIN)

    sub = claims.get('sub')
    email = (claims.get('email') or '').strip()
    if not sub:
        messages.error(request, 'Google sign-in failed: no account id.')
        return redirect(_LOGIN)

    identity = GoogleIdentity.objects.filter(google_sub=sub).select_related('user').first()
    if identity:
        # Already linked: the stable Google id is the proof of identity.
        user = identity.user
        if request.user.is_authenticated and request.user != user:
            messages.error(request, 'That Google account is linked to a different Kiboko account.')
            return redirect('app:data_connection')
    elif request.user.is_authenticated:
        # Explicit linking: a person signed in some other way (e.g. password)
        # connects their Google account. Works for every account, staff included.
        user = request.user
        if GoogleIdentity.objects.filter(user=user).exists():
            messages.error(request, 'Your Kiboko account is linked to a different Google account.')
            return redirect('app:data_connection')
    else:
        user = _user_for_unlinked_google_account(request, claims, email)
        if user is None:
            return redirect(_LOGIN)
    if not user.is_active:
        messages.error(request, 'This Kiboko account is inactive.')
        return redirect(_LOGIN)

    try:
        with transaction.atomic():
            google_oauth.upsert_identity(user, creds, claims)
    except IntegrityError:                      # linked concurrently elsewhere
        messages.error(request, 'That Google account could not be linked. Try again or ask your Kiboko administrator.')
        return redirect(_LOGIN)
    login(request, user, backend='django.contrib.auth.backends.ModelBackend')

    # New users with no company yet -> onboarding (connect GA4). Superusers see
    # everything, so they skip straight to the dashboards.
    if not user.is_superuser and not user.company_memberships.exists():
        return redirect('app:data_connection')
    return redirect(settings.LOGIN_REDIRECT_URL)


def _google_is_email_authority(claims, email):
    """True when Google itself controls `email`: a Gmail address, or a Google
    Workspace account whose hosted domain (the `hd` claim) is the address's
    domain. For any other address on a Google account, email_verified does not
    prove current ownership, so it never links an existing account by email."""
    if claims.get('email_verified') is not True or '@' not in email:
        return False
    domain = email.rsplit('@', 1)[1].lower()
    if domain in ('gmail.com', 'googlemail.com'):
        return True
    hd = (claims.get('hd') or '').lower()
    return bool(hd) and hd == domain


def _user_for_unlinked_google_account(request, claims, email):
    """Signed-out sign-in with a Google account not yet linked: link an existing
    account only by an address Google controls (never staff or superusers, and
    only one active match); create an account only when GOOGLE_SIGNUP_ENABLED.
    Otherwise None, with a message: the person signs in with their password and
    connects Google from Data Connection."""
    if not _google_is_email_authority(claims, email):
        messages.error(request, 'Sign in with your Kiboko password first, then connect Google from Data Connection.')
        return None
    matches = list(User.objects.filter(email__iexact=email)[:2])
    if len(matches) > 1:
        messages.error(request, 'More than one Kiboko account uses this email. Ask your Kiboko administrator.')
        return None
    user = matches[0] if matches else None
    if user is not None:
        if user.is_superuser or user.is_staff:
            messages.error(request, 'Sign in with your password, then connect Google from Data Connection.')
            return None
        if GoogleIdentity.objects.filter(user=user).exists():
            messages.error(request, 'This Kiboko account is linked to a different Google account.')
            return None
        return user
    if not getattr(settings, 'GOOGLE_SIGNUP_ENABLED', False):
        messages.error(request, 'There is no Kiboko account for this Google account. '
                                'Ask your Kiboko administrator for an invitation.')
        return None
    return User.objects.create_user(username=email[:150], email=email)
