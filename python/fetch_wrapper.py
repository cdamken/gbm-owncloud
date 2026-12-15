#!/usr/bin/env python3
"""Per-user GBM fetch wrapper, invoked by OCA\\Gbm\\Service\\GbmService.

Thin host adapter around ``gbm_mx_api.sync`` — the shared data núcleo. The
fetch+write pipeline lives in the library (gbm-mx-api/src/gbm_mx_api/sync.py);
this script only does what's specific to the *multi-user ownCloud* host:

  * Session path via --session-path (one file per ownCloud user) instead of
    the global ``~/.gbm-mx/session.json``.
  * Output dir via --data-dir (per-user dir under ownCloud's datadirectory).
  * Credentials from env (GBM_EMAIL / GBM_PASSWORD) injected by the PHP layer
    after decrypting the per-user prefs — there's no .env file.
  * Always non-interactive (PHP can't talk to stdin).
  * A --revoke short-circuit that calls Cognito GlobalSignOut.

See ADR ``2026-06-16 — ALL — Núcleo compartido`` in
Portfolio-Master/DECISIONS.md.

Exit codes (kept identical to the dashboard so the PHP layer's mapping stays
the same as in server.py):

  0   success
  10  session expired AND no TOTP provided  → browser must show MFA modal
  11  TOTP code invalid / any challenge-step (MFA-stage) failure → re-prompt
  12  credentials invalid (wrong email / password) — login-stage failure only
  20  network / API error
  21  rate limited (HTTP 429 / attempt-limit) — tell the user to wait
  30  configuration error (lib missing, args missing, etc.)
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

try:
    from gbm_mx_api import (
        ApiError,
        AuthError,
        GbmClient,
        MfaRequired,
        RateLimited,
        sync,
        try_refresh_saved,
    )
except ImportError:
    sys.stderr.write(
        "gbm-mx-api is not installed in this Python. "
        "Point gbm.python_bin at the venv where it lives.\n"
    )
    sys.exit(30)


# ---------------------------------------------------------------------------
# Login (host-specific: fixed TOTP, per-user session path)
# ---------------------------------------------------------------------------
def make_fixed_totp_provider(code: str):
    if not (code.isdigit() and len(code) == 6):
        sys.stderr.write("ERROR: --totp must be exactly 6 digits.\n")
        sys.exit(11)

    def _provider() -> str:
        return code

    return _provider


def _error_detail(e: ApiError) -> str:
    """The clean, user-facing message from a gbm-mx-api error.

    Uses the error's ``detail`` (message WITHOUT the ``(HTTP nnn)`` suffix) when
    available, falling back to ``str(e)``. This is what the UI shows, so it must
    never contain the TOTP code or credentials (gbm-mx-api never puts them in a
    message).
    """
    detail = getattr(e, "detail", None)
    if isinstance(detail, str) and detail.strip():
        return detail.strip()
    return str(e).strip()


def _log_diag(stage: str, e: ApiError) -> None:
    """Write ONE structured diagnostic line to stderr for fetch.log.

    It goes BEFORE the final ``ERROR: ...`` line (which the PHP layer reads as
    the UI detail), so the real cause is debuggable from fetch.log without
    exposing anything sensitive — no credentials, no TOTP code, only the stage,
    HTTP status, GBM error id and request id.
    """
    body = getattr(e, "body", None)
    err_id = body.get("id") if isinstance(body, dict) else None
    sys.stderr.write(
        "[diag] stage={} status={} id={} request_id={}\n".format(
            stage,
            getattr(e, "status_code", "?"),
            err_id,
            getattr(e, "request_id", None),
        )
    )


def get_client(session_path: Path, totp_code: str | None) -> GbmClient:
    """Reuse the saved session if usable, otherwise log in fresh.

    If the session is missing/expired AND no TOTP was supplied, wipe it and
    exit 10 so the browser opens its TOTP modal and retries with --totp <code>.
    """
    if totp_code is None:
        client = try_refresh_saved(session_path)
        if client is not None:
            return client
        try:
            session_path.unlink(missing_ok=True)
        except OSError:
            pass
        sys.stderr.write("MFA_REQUIRED: session expired, TOTP needed.\n")
        sys.exit(10)

    email = os.environ.get("GBM_EMAIL", "").strip()
    password = os.environ.get("GBM_PASSWORD", "")
    if not email or not password:
        sys.stderr.write("ERROR: GBM_EMAIL / GBM_PASSWORD missing in environment.\n")
        sys.exit(30)

    try:
        return GbmClient.login(
            email=email,
            password=password,
            totp_provider=make_fixed_totp_provider(totp_code),
            persist_to=session_path,
        )
    except RateLimited as e:
        # GBM throttled the attempt (HTTP 429). Not a wrong code — tell the
        # user to wait. Use a FIXED message: the error's own text is a transport
        # string that embeds the request URL, which must not reach the user (it
        # is kept in the [diag] line). 21 == EXIT_RATE_LIMITED (shares its value
        # with the wrapper-timeout code; the PHP layer currently maps both to
        # 'timeout', so this message is what the user actually reads).
        _log_diag("rate_limit", e)
        sys.stderr.write("ERROR: Demasiados intentos en GBM; espera unos minutos y reintenta.\n")
        sys.exit(21)
    except AuthError as e:
        # Classify by the STAGE the library recorded, NOT by guessing from the
        # error id or message. gbm-mx-api tags credentials-step failures
        # (start_login) with stage="credentials", login-step blocks with
        # stage="blocked", and challenge-step failures with stage="mfa". A
        # challenge-step failure must NEVER be reported as "bad credentials"
        # (exit 12): that told Carlos to re-save a password that was correct.
        # The last stderr line becomes the UI's error detail. Show GBM's own
        # message ONLY for the 422 wrong/expired-code case (it is clean there);
        # for blocks/transport errors use a fixed message so the raw URL never
        # leaks (the raw text stays in the [diag] line).
        _log_diag(e.stage or "auth", e)
        if e.stage == "credentials":
            sys.stderr.write(f"ERROR: {_error_detail(e) or 'Credenciales inválidas.'}\n")
            sys.exit(12)
        if e.stage == "blocked":
            # A 401/403 block at the login (password) step — not a code problem.
            sys.stderr.write("ERROR: GBM bloqueó la petición; reintenta en un momento.\n")
            sys.exit(20)
        # stage == "mfa" (or unknown): a challenge-step failure. Never exit 12.
        err_id = e.body.get("id") if isinstance(e.body, dict) else None
        if err_id in ("LimitExceededException", "TooManyRequestsException"):
            sys.stderr.write("ERROR: Demasiados intentos; espera unos minutos y reintenta.\n")
            sys.exit(21)
        if e.status_code in (401, 403):
            # A block/WAF response during the challenge, not a wrong code — fixed
            # message, no raw URL. Still exit 11 so the modal reopens for retry.
            sys.stderr.write("ERROR: GBM bloqueó la petición; reintenta en un momento.\n")
            sys.exit(11)
        # 422: GBM's own clean message ("El código que ingresaste es incorrecto.").
        sys.stderr.write(f"ERROR: {_error_detail(e) or 'Código inválido o expirado.'}\n")
        sys.exit(11)
    except ApiError as e:
        # A non-auth API error on the login/challenge path (5xx, 400, …). The
        # old code let this escape get_client and crash the wrapper to exit 1;
        # report it as a generic API error. Fixed message — the error text
        # carries the request URL, kept only in the [diag] line.
        _log_diag("api", e)
        sys.stderr.write("ERROR: Error de API de GBM; reintenta en un momento.\n")
        sys.exit(20)
    except MfaRequired as e:
        sys.stderr.write(f"ERROR: MFA challenge unresolved ({e}).\n")
        sys.exit(11)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------
def main() -> None:
    parser = argparse.ArgumentParser(description="Fetch GBM data into a per-user dir.")
    parser.add_argument("--session-path", required=True, help="Where to read/write session.json.")
    parser.add_argument("--data-dir", help="Where to write *.json output files (required unless --revoke).")
    parser.add_argument("--totp", help="6-digit TOTP code; supplied by the browser modal. "
                                        "Prefer the GBM_TOTP env var (argv is logged / visible in ps).")
    parser.add_argument("--revoke", action="store_true",
                        help="Call Cognito GlobalSignOut on the saved session and exit. "
                             "Best-effort: exits 0 if revoked, non-zero with stderr otherwise.")
    parser.add_argument("--full", action="store_true",
                        help="Force full-window fetch (skip incremental merge). "
                             "Used after /reset, on first run, or when a user "
                             "explicitly checks 'Recargar todo desde cero'.")
    args = parser.parse_args()

    # TOTP comes from env (GBM_TOTP) by preference; --totp stays as a fallback
    # for manual CLI runs. argv is logged to fetch.log and shows up in `ps`, so
    # the ownCloud service passes it via env.
    totp_code = (args.totp or os.environ.get("GBM_TOTP") or "").strip() or None

    session_path = Path(args.session_path).expanduser().resolve()

    # --revoke short-circuit: don't authenticate, don't write data — just
    # invalidate the existing refresh_token server-side via Cognito.
    if args.revoke:
        try:
            from gbm_mx_api.auth import global_signout
            from gbm_mx_api.auth.session import Session
        except ImportError as e:
            sys.stderr.write(f"global_signout unavailable: {e}\n")
            sys.exit(30)
        if not session_path.is_file():
            sys.stderr.write("no saved session to revoke\n")
            sys.exit(0)  # nothing to do, treat as success
        try:
            sess = Session.try_load(session_path)
            if sess is None:
                sys.stderr.write("session file unreadable\n")
                sys.exit(20)
            global_signout(sess)
            print("Cognito GlobalSignOut OK")
            sys.exit(0)
        except Exception as e:
            sys.stderr.write(f"GlobalSignOut failed: {e}\n")
            sys.exit(20)

    if not args.data_dir:
        sys.stderr.write("--data-dir is required (unless --revoke)\n")
        sys.exit(30)
    data_dir = Path(args.data_dir).expanduser().resolve()

    print("Connecting to GBM+...")
    try:
        with get_client(session_path, totp_code) as client:
            sync(
                client,
                data_dir,
                full=args.full,
                email=os.environ.get("GBM_EMAIL"),
                secure=True,
            )
    except AuthError as e:
        # Saved session was rejected (revoked mid-flight). Wipe it and tell the
        # caller MFA is required so the browser reopens its TOTP modal.
        try:
            session_path.unlink(missing_ok=True)
        except OSError:
            pass
        sys.stderr.write(f"Saved session rejected by GBM ({e}). Removed.\n")
        sys.exit(10)
    except ApiError as e:
        sys.stderr.write(f"API error: {e}\n")
        sys.exit(20)

    print("OK Fetch complete.")


if __name__ == "__main__":
    main()
