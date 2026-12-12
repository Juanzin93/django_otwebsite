from django import forms
from django.contrib.auth import get_user_model
from .db import DB, OT_DB_ALIAS

User = get_user_model()

class EmailUpdateForm(forms.ModelForm):
    class Meta:
        model = User
        fields = ["email"]
        widgets = {
            "email": forms.EmailInput(attrs={"required": True}),
        }


class SignUpForm(forms.Form):
    # The website login username IS the OT account number: sign-in is always
    # authenticated live against the OT account's real password (see
    # pages.auth_backends.OTAccountBackend), so this form never collects a
    # separate website password.
    username = forms.CharField(label="Account Number", max_length=30)
    email    = forms.EmailField()

    def clean_username(self):
        u = self.cleaned_data["username"].strip()
        if not u.isdigit():
            raise forms.ValidationError("Enter your numeric account number.")
        if User.objects.filter(username__iexact=u).exists():
            raise forms.ValidationError("A website login already exists for this account.")
        db = DB(alias=OT_DB_ALIAS)
        if not db.run("scalar", "SELECT 1 FROM accounts WHERE id=%s", [u]):
            raise forms.ValidationError("No account found with that number.")
        return u

    def clean_email(self):
        e = self.cleaned_data["email"].strip().lower()
        if User.objects.filter(email__iexact=e).exists():
            raise forms.ValidationError("This email is already in use.")
        return e