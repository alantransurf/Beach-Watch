"""BeachWatch application entry point: Supabase account gate + original dashboard."""
from auth_ui import AccountWindow
from beachwatch_demo import launch_dashboard


def after_authentication(account_root, auth):
    launch_dashboard(account_root, auth)


if __name__ == "__main__":
    AccountWindow(after_authentication).run()
