from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password


NEW_PW = forms.PasswordInput(attrs={"autocomplete": "new-password"})


def _email(value: str) -> str:
    return (value or "").strip().lower()


class RegisterForm(forms.Form):
    name = forms.CharField(max_length=60, required=False, label="Your name (optional)",
                           widget=forms.TextInput(attrs={"autocomplete": "name"}))
    email = forms.EmailField(max_length=150, label="Email", widget=forms.EmailInput(attrs={"autocomplete": "email"}))
    password = forms.CharField(widget=NEW_PW, label="Password", strip=False)
    password2 = forms.CharField(widget=NEW_PW, label="Repeat password", strip=False)

    def clean_email(self):
        return _email(self.cleaned_data["email"])

    def clean(self):
        data = super().clean()
        pw, pw2 = data.get("password"), data.get("password2")
        if pw and pw2 and pw != pw2:
            self.add_error("password2", "The passwords don't match.")
        elif pw and data.get("email"):
            probe = get_user_model()(username=data["email"], email=data["email"], first_name=data.get("name", ""))
            try:
                validate_password(pw, probe)
            except forms.ValidationError as exc:
                self.add_error("password", exc)
        return data


class CodeForm(forms.Form):
    code = forms.CharField(max_length=12, label="6-digit code", widget=forms.TextInput(attrs={
        "autocomplete": "one-time-code", "inputmode": "numeric", "pattern": "[0-9 ]*", "maxlength": "12"}))

    def clean_code(self):
        code = "".join(ch for ch in self.cleaned_data["code"] if ch.isdigit())
        if len(code) != 6:
            raise forms.ValidationError("Enter the 6 digits from the email.")
        return code


class LoginForm(forms.Form):
    email = forms.EmailField(max_length=150, label="Email",
                             widget=forms.EmailInput(attrs={"autocomplete": "username webauthn"}))
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
                               label="Password", strip=False)

    def clean_email(self):
        return _email(self.cleaned_data["email"])


class ForgotForm(forms.Form):
    email = forms.EmailField(max_length=150, label="Email", widget=forms.EmailInput(attrs={"autocomplete": "email"}))

    def clean_email(self):
        return _email(self.cleaned_data["email"])


class ResetForm(CodeForm):
    password = forms.CharField(widget=NEW_PW, label="New password", strip=False)
    password2 = forms.CharField(widget=NEW_PW, label="Repeat new password", strip=False)

    def __init__(self, *args, user=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.user = user

    def clean(self):
        data = super().clean()
        pw, pw2 = data.get("password"), data.get("password2")
        if pw and pw2 and pw != pw2:
            self.add_error("password2", "The passwords don't match.")
        elif pw:
            try:
                validate_password(pw, self.user)
            except forms.ValidationError as exc:
                self.add_error("password", exc)
        return data


class DeleteAccountForm(forms.Form):
    password = forms.CharField(widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
                               label="Your password", strip=False)
