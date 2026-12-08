"""Minimal Tkinter registration/login gate for BeachWatch UC0."""
from __future__ import annotations
import tkinter as tk
from tkinter import ttk, messagebox
from auth_service import SupabaseAccount, BeachWatchAuthError


class AccountWindow:
    def __init__(self, on_authenticated):
        self.on_authenticated = on_authenticated
        self.auth = SupabaseAccount()
        self.root = tk.Tk()
        self.root.title("BeachWatch · Account")
        self.root.geometry("440x540")
        self.root.resizable(False, False)
        self.root.configure(bg="#f6f3ec")
        self.style = ttk.Style(self.root)
        self.style.theme_use("clam")
        self.style.configure("TButton", padding=(12, 8))
        self.style.configure("TEntry", padding=8)
        self.panel = ttk.Frame(self.root, padding=28)
        self.panel.pack(fill="both", expand=True)
        self.root._beachwatch_show_login = self.show_login
        self.show_login()
        self.root.after(250, self.try_restore)

    def clear(self):
        for child in self.panel.winfo_children():
            child.destroy()

    def heading(self, title, subtitle):
        ttk.Label(self.panel, text="BeachWatch", font=("Arial", 24, "bold")).pack(anchor="w")
        ttk.Label(self.panel, text=title, font=("Arial", 17, "bold")).pack(anchor="w", pady=(22, 4))
        ttk.Label(self.panel, text=subtitle, wraplength=360).pack(anchor="w", pady=(0, 18))

    def field(self, label, show=None):
        ttk.Label(self.panel, text=label).pack(anchor="w", pady=(8, 4))
        entry = ttk.Entry(self.panel, width=42, show=show)
        entry.pack(fill="x")
        return entry

    def show_login(self):
        self.clear()
        self.heading("Welcome back", "Sign in to your BeachWatch account.")
        self.email = self.field("Email")
        self.password = self.field("Password", show="•")
        ttk.Button(self.panel, text="Sign in", command=self.login).pack(fill="x", pady=(20, 8))
        ttk.Button(self.panel, text="Create an account", command=self.show_register).pack(fill="x")
        ttk.Button(self.panel, text="Forgot password?", command=self.forgot_password).pack(anchor="center", pady=10)
        self.status = ttk.Label(self.panel, text="Sign in with your BeachWatch account.")
        self.status.pack(anchor="w", pady=(14, 0))

    def show_register(self):
        self.clear()
        self.heading("Create account", "Create your BeachWatch account. Email verification is currently disabled for development.")
        self.name = self.field("Display name")
        self.email = self.field("Email")
        self.password = self.field("Password (at least 8 characters)", show="•")
        self.confirm = self.field("Confirm password", show="•")
        ttk.Button(self.panel, text="Create account", command=self.register).pack(fill="x", pady=(20, 8))
        ttk.Button(self.panel, text="Back to sign in", command=self.show_login).pack(fill="x")

    def register(self):
        name, email = self.name.get().strip(), self.email.get().strip()
        password, confirm = self.password.get(), self.confirm.get()
        if not name or not email or not password:
            messagebox.showerror("Missing information", "Complete all fields.", parent=self.root); return
        if len(password) < 8:
            messagebox.showerror("Password", "Use at least 8 characters.", parent=self.root); return
        if password != confirm:
            messagebox.showerror("Password", "The passwords do not match.", parent=self.root); return
        try:
            message = self.auth.register(name, email, password)
            messagebox.showinfo("Account created", message, parent=self.root)
            self.show_login()
            self.email.insert(0, email)
        except Exception as exc:
            messagebox.showerror("Registration failed", str(exc), parent=self.root)

    def login(self):
        try:
            profile = self.auth.login(self.email.get().strip(), self.password.get())
            self.open_account(profile)
        except Exception as exc:
            messagebox.showerror("Sign-in failed", str(exc), parent=self.root)

    def try_restore(self):
        try:
            profile = self.auth.restore_session()
            if profile:
                self.open_account(profile)
        except Exception:
            pass

    def open_account(self, profile):
        email = (self.auth.user or {}).get("email", "")
        self.clear()
        self.heading("You're signed in", "Your BeachWatch account is connected.")
        ttk.Label(self.panel, text=f"Email: {email}").pack(anchor="w", pady=5)
        ttk.Label(self.panel, text=f"Display name: {profile.get('display_name') or 'Not set'}").pack(anchor="w", pady=5)
        ttk.Label(self.panel, text=f"User ID: {profile.get('id')}").pack(anchor="w", pady=5)
        ttk.Label(self.panel, text="Account session is stored in your Windows credential vault.").pack(anchor="w", pady=10)
        ttk.Button(self.panel, text="Continue to BeachWatch", command=self.continue_app).pack(fill="x", pady=(20, 8))
        ttk.Button(self.panel, text="Sign out", command=self.sign_out).pack(fill="x")

    def continue_app(self):
        self.root.withdraw()
        self.on_authenticated(self.root, self.auth)

    def sign_out(self):
        self.auth.sign_out()
        self.show_login()

    def forgot_password(self):
        email = self.email.get().strip()
        if not email:
            messagebox.showinfo("Password reset", "Enter your email address first.", parent=self.root)
            return
        try:
            self.auth._request("POST", "/auth/v1/recover", payload={"email": email})
            messagebox.showinfo("Password reset", "If the account exists, a reset email has been sent.", parent=self.root)
        except Exception as exc:
            messagebox.showerror("Password reset", str(exc), parent=self.root)

    def run(self):
        self.root.mainloop()


if __name__ == "__main__":
    AccountWindow(lambda root, auth: None).run()
