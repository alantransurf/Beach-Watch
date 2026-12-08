"""Manual UC1 test. Browser remains open until you explicitly press Enter."""
from auth_manager import AuthenticationError, MyCSULBAuth


def main() -> None:
    auth = MyCSULBAuth()
    print("BeachWatch UC1 Student Center verification test")
    print("Student Center:", auth.start_url)
    print("Persistent profile:", auth.profile_dir)
    print("\nThis test verifies BOTH:")
    print("  1. URL hostname is cmsweb.cms.csulb.edu")
    print('  2. body[data-gh-page] is "SSS_STUDENT_CENTER"')
    print("\nChoose option 1 to run the visible sign-in test.")
    choice = input("Enter 1 to continue, or Q to quit: ").strip().lower()
    if choice != "1":
        print("Test cancelled.")
        return

    try:
        auth.connect_interactive(redirect_timeout_seconds=10, minimize_after_login=False)
        print("\nSUCCESS: Playwright verified the Student Center page.")
    except AuthenticationError as exc:
        print("\nVERIFICATION DID NOT PASS:", exc)
        print("Chromium should remain open while this prompt is waiting.")
    except Exception as exc:
        print(f"\nTEST ERROR: {type(exc).__name__}: {exc}")
        print("Chromium should remain open while this prompt is waiting.")

    input("\nInspect the browser if needed. Press Enter here when you are ready to close Chromium...")
    auth.close()
    print("Browser closed by your request. Test finished.")


if __name__ == "__main__":
    main()
