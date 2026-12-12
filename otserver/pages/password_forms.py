"""Password reset / change that work on the GAME password.

Website sign-in checks the game account's password (auth_backends.OTAccountBackend), so the
website users have no password of their own. Django's stock forms would skip those users
when sending reset emails, and would only ever change a website password the game never
reads; these change accounts.password instead.
"""
import hashlib

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm, PasswordResetForm, SetPasswordForm

from .auth_backends import OT_PASSWORD_TYPE, _check_password
from .db import DB, OT_DB_ALIAS

db = DB(alias=OT_DB_ALIAS)


def set_game_password(user, password):
    db.run("execute", "UPDATE accounts SET password=%s WHERE id=%s",
           [hashlib.sha1(password.encode("utf-8")).hexdigest(), user.username])
    # a fresh unusable website password: the reset link that was just used stops working
    user.set_unusable_password()
    user.save(update_fields=["password"])


class GamePasswordResetForm(PasswordResetForm):
    def get_users(self, email):
        # every active user with this email, whether or not it has a website password
        return get_user_model()._default_manager.filter(email__iexact=email, is_active=True)


class GameSetPasswordForm(SetPasswordForm):
    def save(self, commit=True):
        set_game_password(self.user, self.cleaned_data["new_password1"])
        return self.user


class GamePasswordChangeForm(PasswordChangeForm):
    def clean_old_password(self):
        old = self.cleaned_data["old_password"]
        stored = db.run("scalar", "SELECT password FROM accounts WHERE id=%s", [self.user.username]) or ""
        if not _check_password(old, str(stored), OT_PASSWORD_TYPE):
            raise forms.ValidationError(self.error_messages["password_incorrect"], code="password_incorrect")
        return old

    def save(self, commit=True):
        set_game_password(self.user, self.cleaned_data["new_password1"])
        return self.user
