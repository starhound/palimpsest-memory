"""Read-only local recovery comparison; never authorizes restoration/promotion."""
from palimpsest.recovery_current_state import main

if __name__ == "__main__":
    raise SystemExit(main())
